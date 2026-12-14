# FILE: AgentBridge.py
# WHAT: Runs one OMP child in RPC mode and turns its JSON-lines stdio into requests, an event buffer and pending dialogs.
# ROLE: services
# TALKS TO: AgentProtocol.py (the manager passes in log and process-kill callbacks)
# EDIT HERE: _route for incoming frames; AgentProtocol.py for the outgoing command schema
"""Run OMP over JSON-lines stdio and drain its output even when the browser is hidden.

Expose a whitelisted command channel, a bounded event buffer and pending approval dialogs.
Tests pass a fake executable command to `start`.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import base64
import collections
import json
import subprocess
import threading
from typing import Any, Callable

from AgentProtocol import build_frame, strip_image_bytes

READY_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 30
EVENT_BUFFER_FRAMES = 3000
EVENTS_PER_POLL = 600
STDERR_TAIL_LINES = 40
STOP_WAIT_SECONDS = 6
MAX_REASSEMBLED_BYTES = 64 * 1024 * 1024
SESSION_CHANGES = {"new_session", "clear_context", "switch_session", "navigate_tree"}
# Dialogs the GUI can draw and answer. Any other dialog is cancelled for the agent, so it never waits for a form we cannot show.
ANSWERABLE_DIALOGS = {"select", "confirm"}
NO_REPLY_DIALOGS = {"notify", "setStatus", "setWidget", "setTitle", "set_editor_text", "open_url", "cancel"}


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

class AgentBridge:
    def __init__(self, log: Callable[..., None], kill_tree: Callable[[int], None]):
        self._log = log
        self._kill_tree = kill_tree
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._reset()

    def _reset(self) -> None:
        self._ready: dict[str, Any] | None = None
        self._ready_event = threading.Event()
        self._events: collections.deque = collections.deque(maxlen=EVENT_BUFFER_FRAMES)
        self._seq = 0
        self._session_start_seq = 0
        self._next_id = 0
        self._pending: dict[str, list[Any]] = {}  # request id -> [Event, response frame, command type]
        self._dialogs: dict[str, dict[str, Any]] = {}  # dialog id -> its request frame, waiting for the user
        self._chunks: dict[str, Any] | None = None
        self._stderr: collections.deque = collections.deque(maxlen=STDERR_TAIL_LINES)
        self._busy = False
        self._protocol = 1
        self._delta = False
        self._error = ""

    # --- life cycle ---

    def running(self) -> bool:
        proc = self._proc
        return bool(proc and proc.poll() is None)

    def start(self, command: list[str], cwd: str, env: dict[str, str] | None = None) -> dict[str, Any]:
        """Start the child, wait for its `ready` frame, then ask for protocol 2 and delta updates when it offers them."""
        with self._lock:
            if self.running():
                raise ValueError("The agent is already running")
            self._reset()
            try:
                proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                raise ValueError(f"The agent could not start: {exc}") from exc
            self._proc = proc
        readers = [threading.Thread(target=target, args=(proc,), daemon=True, name=name)
                   for target, name in ((self._read_stdout, "agent-stdout"), (self._read_stderr, "agent-stderr"))]
        for reader in readers:
            reader.start()
        if not self._ready_event.wait(READY_TIMEOUT_SECONDS) or self._ready is None:
            self.stop()
            for reader in readers:
                reader.join(2.0)  # let the last lines of stderr arrive: they say why it failed
            detail = " ".join(part for part in (self._error, " | ".join(list(self._stderr)[-6:])) if part) or "no output"
            raise ValueError(f"The agent did not become ready: {detail[:900]}")
        self._configure()
        return self.status()

    def stop(self) -> None:
        """Ask the turn to stop, close stdin so OMP drains and exits, then end the process tree if it lingers."""
        proc = self._proc
        if not proc or proc.poll() is not None:
            return
        if self._busy:
            try:
                self._call({"type": "abort"}, 3)
            except ValueError:
                pass
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(STOP_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            self._log(f"Agent did not exit in {STOP_WAIT_SECONDS}s; ending its process tree", "WARN")
            self._kill_tree(proc.pid)
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _configure(self) -> None:
        offered = (self._ready or {}).get("supportedProtocolVersions") or []
        try:
            if 2 in offered:
                self._call({"type": "negotiate_protocol", "protocolVersion": 2}, 10)
                self._protocol = 2
            echo = self._call({"type": "set_event_filter", "events": None, "messageUpdates": "delta"}, 10)
            self._delta = (echo.get("data") or {}).get("messageUpdates") == "delta"
        except ValueError as exc:
            self._log(f"Agent protocol options were not applied: {exc}", "WARN")

    # --- talking to the child ---

    def _write(self, frame: dict[str, Any]) -> None:
        line = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        if frame.get("images") and len(line) > ((self._ready or {}).get("maxFrameBytes") or 1_048_576):
            raise ValueError("This message and its images exceed the Agent message limit")
        with self._write_lock:
            try:
                self._proc.stdin.write(line)
                self._proc.stdin.flush()
            except (OSError, ValueError, AttributeError) as exc:
                raise ValueError("The agent is not accepting commands") from exc

    def _call(self, frame: dict[str, Any], timeout: float) -> dict[str, Any]:
        if not self.running():
            raise ValueError("The agent is not running")
        with self._lock:
            self._next_id += 1
            request_id = f"gui-{self._next_id}"
            slot: list[Any] = [threading.Event(), None, frame["type"]]
            self._pending[request_id] = slot
        frame["id"] = request_id
        try:
            self._write(frame)
            if not slot[0].wait(timeout):
                raise ValueError(f"The agent did not answer {frame['type']} in time")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if slot[1] is None:
            raise ValueError("The agent stopped before it answered")
        if not slot[1].get("success"):
            raise ValueError(str(slot[1].get("error") or f"The agent refused {frame['type']}"))
        return {"data": slot[1].get("data")}

    def request(self, command_type: str, payload: dict[str, Any] | None = None, timeout: float = REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
        """Send one whitelisted command and return `{"data": ...}`; ValueError carries the agent's own refusal."""
        return self._call(build_frame(command_type, payload or {}), timeout)

    def answer_dialog(self, dialog_id: str, answer: dict[str, Any]) -> None:
        """Answer a pending select or confirm dialog. A select answer must be one of its exact option labels."""
        with self._lock:
            dialog = self._dialogs.get(dialog_id)
        if dialog is None:
            raise LookupError("That question is no longer waiting for an answer")
        reply: dict[str, Any] = {"type": "extension_ui_response", "id": dialog_id}
        if answer.get("cancelled") is True:
            reply["cancelled"] = True
        elif dialog.get("method") == "confirm":
            reply["confirmed"] = answer.get("confirmed") is True
        else:
            value = answer.get("value")
            if value not in (dialog.get("options") or []):
                raise ValueError("The answer is not one of the offered choices")
            reply["value"] = value
        self._write(reply)
        with self._lock:
            self._dialogs.pop(dialog_id, None)
            self._add_event({"type": "bridge_dialog_closed", "id": dialog_id})

    # --- reading from the child ---

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                self._on_line(proc, raw)
        except (OSError, ValueError):
            pass
        finally:
            self._on_exit(proc)
            proc.stdout.close()

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        try:
            for raw in iter(proc.stderr.readline, b""):
                text = raw.decode("utf-8", "replace").strip()
                if text and self._proc is proc:
                    self._stderr.append(text[:400])
        except (OSError, ValueError):
            pass
        finally:
            proc.stderr.close()

    def _on_line(self, proc: subprocess.Popen, raw: bytes) -> None:
        if self._proc is not proc or not raw.strip():
            return
        try:
            frame = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._add_event({"type": "bridge_notice", "level": "warn", "message": "The agent sent a line the app could not read"})
            return
        if isinstance(frame, dict):
            self._route(frame)

    def _route(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "rpc_chunk":
            return self._on_chunk(frame)
        if kind == "ready":
            self._ready = frame
            self._ready_event.set()
            return
        if kind == "response" and frame.get("id") in self._pending:
            slot = self._pending.get(frame["id"])
            if slot:
                data = frame.get("data")
                refused = isinstance(data, dict) and (data.get("cancelled") or data.get("aborted"))
                if slot[2] in SESSION_CHANGES and frame.get("success") and not refused:
                    with self._lock:
                        self._add_event({"type": "bridge_session_reset"})
                        self._session_start_seq = self._seq
                slot[1] = frame
                slot[0].set()
            return
        if kind == "extension_ui_request":
            return self._on_dialog(frame)
        self._track_busy(frame)
        self._add_event(frame)

    def _on_chunk(self, frame: dict[str, Any]) -> None:
        """Rebuild one oversized frame (protocol 2): ordered base64 pieces that must add up to byteLength."""
        try:
            chunk_id, index, count, total = frame["chunkId"], int(frame["index"]), int(frame["count"]), int(frame["byteLength"])
            if total > MAX_REASSEMBLED_BYTES:
                raise ValueError("too large")
            state = self._chunks if index else {"id": chunk_id, "count": count, "total": total, "parts": []}
            if not state or state["id"] != chunk_id or index != len(state["parts"]) or count != state["count"]:
                raise ValueError("out of order")
            state["parts"].append(base64.b64decode(frame["data"], validate=True))
            self._chunks = state
            if len(state["parts"]) < count:
                return
            self._chunks = None
            payload = b"".join(state["parts"])
            if len(payload) != total:
                raise ValueError("wrong length")
            self._route(json.loads(payload.decode("utf-8")))
        except (KeyError, TypeError, ValueError) as exc:
            self._chunks = None
            self._add_event({"type": "bridge_notice", "level": "warn", "message": f"A large agent message was dropped ({exc})"})

    def _on_dialog(self, frame: dict[str, Any]) -> None:
        method, dialog_id = frame.get("method"), str(frame.get("id") or "")
        if method == "cancel":
            with self._lock:
                self._dialogs.pop(str(frame.get("targetId") or ""), None)
        elif method in ANSWERABLE_DIALOGS:
            with self._lock:
                self._dialogs[dialog_id] = frame
        elif method not in NO_REPLY_DIALOGS:
            self._add_event({"type": "bridge_notice", "level": "info", "message": f"The agent asked a {method} dialog the app cannot show yet; it was cancelled"})
            try:
                self._write({"type": "extension_ui_response", "id": dialog_id, "cancelled": True})
            except ValueError:
                pass
            return
        self._add_event(frame)

    def _track_busy(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "agent_start":
            self._busy = True
        elif kind == "session_settled" or (kind == "agent_end" and frame.get("isTerminal", True) is not False and frame.get("yielded", True) is not False):
            self._busy = False

    def _on_exit(self, proc: subprocess.Popen) -> None:
        code = proc.wait()
        with self._write_lock:
            try:
                proc.stdin.close()
            except OSError:
                pass
        with self._lock:
            if self._proc is not proc:
                return  # The previous child can finish draining after a restart.
            self._busy = False
            self._dialogs.clear()
            if self._ready is None:
                self._error = f"The agent exited with code {code} before it was ready"
            for slot in self._pending.values():
                slot[0].set()  # no response stored: the waiting call reports that the agent stopped
            self._add_event({"type": "bridge_exit", "code": code})
            self._ready_event.set()

    def _add_event(self, frame: dict[str, Any]) -> None:
        frame = strip_image_bytes(frame)
        with self._lock:
            self._seq += 1
            self._events.append((self._seq, frame))

    def publish_history(self, messages: list[dict[str, Any]], unavailable: bool = False) -> None:
        """Replay the snapshot that belongs to the latest session boundary."""
        if messages:
            self._add_event({"type": "bridge_session_history", "messages": messages})
        if unavailable:
            self._add_event({"type": "bridge_notice", "message": "The session changed, but its earlier messages could not be loaded."})

    # --- what the routes read ---

    def events(self, since: int) -> dict[str, Any]:
        """Frames after `since`. `reset` says some were dropped from the bounded buffer, so the page should reload its state."""
        with self._lock:
            first = self._events[0][0] if self._events else self._seq + 1
            items = [(seq, frame) for seq, frame in self._events if seq > since][:EVENTS_PER_POLL]
            return {"events": [{"seq": seq, "frame": frame} for seq, frame in items],
                    "next": items[-1][0] if items else max(0, since), "reset": since < first - 1}

    def is_busy(self) -> bool:
        return self.running() and (self._busy or bool(self._dialogs))

    def status(self) -> dict[str, Any]:
        with self._lock:
            ready = self._ready or {}
            running = self.running()
            return {"running": running, "ready": running and self._ready is not None, "pid": self._proc.pid if running else 0,
                    "protocol": self._protocol, "deltaUpdates": self._delta, "busy": self.is_busy(), "lastSeq": self._seq,
                    "sessionStartSeq": self._session_start_seq,
                    "dialogs": [{"id": key, "method": d.get("method"), "title": d.get("title"), "message": d.get("message"),
                                 "options": d.get("options"), "approval": bool(d.get("approval"))} for key, d in self._dialogs.items()],
                    "limits": {"maxFrameBytes": ready.get("maxFrameBytes"), "maxReassembledFrameBytes": ready.get("maxReassembledFrameBytes")},
                    "error": self._error, "stderrTail": list(self._stderr)[-8:]}


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
