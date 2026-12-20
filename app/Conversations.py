# FILE: Conversations.py
# WHAT: Persistent local conversation workspaces and streaming text chat with the manager's active engine.
# ROLE: services
# TALKS TO: nothing (engine, settings, and state writer are injected)
# ===== 1. SETUP =====
from __future__ import annotations

import http.client
import json
import os
import pathlib
import socket
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

MAX_MESSAGES = 2000
MAX_TEXT = 250000
MAX_RESPONSE = 1000000


# ===== 2. FUNCTIONS =====
class Conversations:
    def __init__(self, settings: Callable[[], dict[str, Any]], save: Callable[[], None], engine: Callable[[], dict[str, Any]]):
        self.settings, self.save, self.engine = settings, save, engine
        self.lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}

    def root(self) -> pathlib.Path | None:
        path = self.settings().get("root")
        return pathlib.Path(path).resolve() if path else None

    def choose_root(self, folder: str) -> dict[str, Any]:
        root = pathlib.Path(folder).resolve()
        if not root.is_dir():
            raise ValueError("Choose an existing conversation storage folder")
        with self.lock:
            if any(job["running"] for job in self.jobs.values()):
                raise ValueError("Stop current chat generation before changing the storage folder")
            store = (root / "lim-conversations").resolve()
            if not store.is_relative_to(root):
                raise ValueError("Conversation folder points outside the selected storage folder")
            store.mkdir(exist_ok=True)
            self.settings()["root"] = str(store)
            self.save()
        return self.list()

    def path(self, identifier: str) -> pathlib.Path:
        root = self.root()
        if not root:
            raise ValueError("Choose where to store conversations first")
        try:
            if str(uuid.UUID(identifier)) != identifier:
                raise ValueError
        except (ValueError, AttributeError):
            raise LookupError("Invalid conversation ID") from None
        path = (root / identifier / "conversation.json").resolve()
        if not path.is_relative_to(root):
            raise ValueError("Conversation directory points outside the storage folder")
        return path

    @staticmethod
    def _write(path: pathlib.Path, data: dict[str, Any]) -> None:
        temporary = path.with_name(".conversation-" + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _read(self, identifier: str) -> dict[str, Any]:
        path = self.path(identifier)
        if not path.is_file():
            raise LookupError("Conversation not found")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("id") != identifier or not isinstance(data.get("messages"), list):
            raise ValueError("Conversation file is invalid")
        return data

    def list(self) -> dict[str, Any]:
        with self.lock:
            root = self.root()
            items = []
            if root and root.is_dir():
                for folder in root.iterdir():
                    try:
                        data = self._read(folder.name)
                        items.append({key: data.get(key) for key in ("id", "title", "updatedAt")})
                    except (OSError, ValueError, LookupError):
                        continue
            return {"root": str(root) if root else "", "items": sorted(items, key=lambda item: item["updatedAt"], reverse=True)}

    def any_running(self) -> bool:
        with self.lock:
            return any(job["running"] for job in self.jobs.values())

    def create(self) -> dict[str, Any]:
        with self.lock:
            identifier = str(uuid.uuid4())
            path = self.path(identifier)
            path.parent.mkdir(parents=False, exist_ok=False)
            for name in ("attachments", "work", "scratch", "harness"):
                (path.parent / name).mkdir()
            data = {"schemaVersion": 1, "id": identifier, "title": "New conversation", "updatedAt": time.time(), "messages": []}
            self._write(path, data)
            return data

    def get(self, identifier: str) -> dict[str, Any]:
        with self.lock:
            data = self._read(identifier)
            job = self.jobs.get(identifier)
            if job:
                data["activity"] = {key: job[key] for key in ("running", "text", "error", "phase")}
            return data

    def send(self, identifier: str, text: str, retry: bool = False) -> dict[str, Any]:
        with self.lock:
            engine = self.engine()
            if not engine.get("ready"):
                raise ValueError("Start a model in Library before chatting")
            if any(job["running"] for job in self.jobs.values()):
                raise ValueError("A chat is already generating; stop it or wait for it to finish")
            data = self._read(identifier)
            messages = data["messages"]
            if retry:
                if messages and messages[-1].get("role") == "assistant":
                    messages.pop()
                if not messages or messages[-1].get("role") != "user":
                    raise ValueError("No user message to regenerate")
            else:
                if not text.strip() or len(text) > MAX_TEXT or len(messages) >= MAX_MESSAGES:
                    raise ValueError("Enter a message within the conversation limits")
                messages.append({"role": "user", "content": text})
                if len(messages) == 1:
                    data["title"] = " ".join(text.split())[:72]
            data["updatedAt"] = time.time()
            self._write(self.path(identifier), data)
            job = {"running": True, "phase": "Prefilling", "text": "", "error": "", "stop": threading.Event(), "connection": None}
            self.jobs[identifier] = job
            threading.Thread(target=self._generate, args=(identifier, data, engine, job), daemon=True).start()
            return self.get(identifier)

    @staticmethod
    def _connection(engine: dict[str, Any]) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlsplit(engine["baseUrl"])
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise ValueError("Chat must use the manager-owned loopback engine")
        return http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=240), parsed.path.rstrip("/") + "/chat/completions"

    # WHY LONG: the request, stream and durable completion share the same generation identity.
    def _generate(self, identifier: str, data: dict[str, Any], engine: dict[str, Any], job: dict[str, Any]) -> None:
        connection = None
        try:
            connection, endpoint = self._connection(engine)
            job["connection"] = connection
            if job["stop"].is_set():
                return
            if self.engine().get("generation") != engine.get("generation"):
                raise RuntimeError("The active engine changed before generation started")
            messages = [{"role": m["role"], "content": m["content"]} for m in data["messages"]]
            request = {"model": engine["modelId"], "messages": messages, "stream": True, "max_tokens": min(4096, int(engine.get("maxTokens") or 4096))}
            connection.request("POST", endpoint, body=json.dumps(request).encode(), headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Engine replied HTTP {response.status}: " + response.read(1024).decode(errors="replace"))
            next_identity_check = 0.0
            while not job["stop"].is_set():
                line = response.readline(1024 * 1024)
                if not line:
                    break
                if time.monotonic() >= next_identity_check:
                    if self.engine().get("generation") != engine.get("generation"):
                        raise RuntimeError("The active engine changed during generation")
                    next_identity_check = time.monotonic() + 1
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                event = json.loads(payload)
                choices = event.get("choices") or []
                if choices:
                    content = choices[0].get("delta", {}).get("content")
                    if isinstance(content, str):
                        with self.lock:
                            job["phase"] = "Generating"
                            job["text"] += content
                            if len(job["text"]) > MAX_RESPONSE:
                                raise ValueError("Response exceeded the local conversation limit")
        except Exception as exc:
            if not job["stop"].is_set():
                job["error"] = str(exc)[:1000]
        finally:
            if connection:
                connection.close()
            with self.lock:
                try:
                    if job["text"]:
                        data["messages"].append({"role": "assistant", "content": job["text"], "model": engine["modelId"], "partial": bool(job["error"] or job["stop"].is_set())})
                        data["updatedAt"] = time.time()
                        self._write(self.path(identifier), data)
                    job["text"] = ""
                except (OSError, ValueError) as exc:
                    job["error"] = "Could not save response: " + str(exc)
                job["running"] = False
                job["phase"] = "Stopped" if job["stop"].is_set() else "Failed" if job["error"] else "Ready"

    def cancel(self, identifier: str) -> dict[str, Any]:
        with self.lock:
            job = self.jobs.get(identifier)
            if job and job["running"]:
                job["stop"].set()
                job["phase"] = "Stopping"
                connection = job.get("connection")
                if connection and connection.sock:
                    try:
                        connection.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            return self.get(identifier)


# ===== 3. RUN =====
# Imported by StrataManager; generation starts only through a chat request.
