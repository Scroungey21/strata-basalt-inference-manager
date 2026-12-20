#!/usr/bin/env python3
# FILE: StrataManager.py
# WHAT: Starts the local GUI server and owns manager state: profiles, runtimes, launch, integrations, Hugging Face.
# ROLE: entrances
# TALKS TO: AgentBridge.py, AgentRuntime.py, ApiRoutes.py, ApiRouter.py, BasaltSetup.py, Conversations.py, CuratedCatalog.py, DiagnosticsReport.py, EngineProbe.py, FileDialogs.py, HardwareCalibration.py, LiveMonitor.py, MagnitudeServer.py, ModelDownloads.py, OptimizationLab.py, PerformanceLab.py, ResourceLimits.py, RuntimeAdapters.py, RuntimeUpdater.py, StrataServer.py
# EDIT HERE: ApiRoutes.py for API routes; Handler for auth and error mapping; StrataManager for behaviour
# WHY LONG: the manager class still owns several things; split one owner at a time (see DECISIONS.md backlog)
"""Local Inference Manager backend. Windows-first, standard library only."""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import fnmatch
import hashlib
import hmac
import http.client
import http.server
import json
import os
import pathlib
import platform
import re
import shutil
import select
import socket
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from typing import Any, Callable

import ApiRoutes
import FileDialogs
from AgentBridge import AgentBridge
from AgentRuntime import AgentRuntime
from EngineProbe import poll as probe_engine, request_detail as engine_request_detail
from LiveMonitor import LiveMonitor
from ResourceLimits import caps_rows, derive as derive_limits, is_elevated
from BasaltSetup import BasaltSetup, is_prepared as basalt_is_prepared, launch_environment as basalt_launch_environment
from RuntimeAdapters import find_python312, probe_runtime, runtime_identity, runtime_for_model, is_nemochonk, version_satisfies, STRATA_KINDS, RUNTIME_NAMES
import StrataServer
import MagnitudeServer
from ApiRouter import LocalApiRouter
from DiagnosticsReport import build_report
from PerformanceLab import PerformanceLab
from RuntimeUpdater import install_release as install_runtime_release, install_single_file
from ModelDownloads import ModelDownloads
from CuratedCatalog import CuratedCatalog, profile_fingerprint
from Conversations import Conversations
from HardwareCalibration import HardwareCalibration
from OptimizationLab import OptimizationLab

APP_NAME = "Local Inference Manager"
APP_VERSION = "0.0.30"
DEFAULT_PORT = 8081
# Basalt's Python environment, requirements and CUDA 13 wheels are prepared without
# user action when a runtime is registered or the manager starts. Default: on.
AUTO_PREPARE_DEPENDENCIES = os.environ.get("LIM_AUTO_PREPARE", "1") != "0"
CHAT_TEST_TIMEOUT_SECONDS = 180
GRACEFUL_STOP_SECONDS = 20
REPLACE_RETRIES = 6
STATE_SERIALIZE_RETRIES = 5
STATE_READ_RETRIES = 4
MIN_STRATA_RAM_KEEP_GIB = 2.0
FAILURE_WORDS = re.compile(r"error|failed|could not|cannot|exited|out of memory|not enough|missing|refus", re.IGNORECASE)
DEFAULT_LAN_PORT = 8082
ENGINE_NAME = "strata-q4-lite.exe"
Q4_STRATA_FAMILY_CEILING = 524288
RELAY_IDLE_SECONDS = 600  # a long prompt prefill sends no bytes for minutes
RELAY_BUFFER_BYTES = 1024 * 1024
LOG_ROTATE_BYTES = 5 * 1024 * 1024
HANDLER_TIMEOUT_SECONDS = 60
MAX_REQUEST_BYTES = 2_000_000
LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")
IDLE_CHECK_SECONDS = 15
IDLE_SHUTDOWN_SECONDS = 180
CLIENT_ERRORS = (ValueError, OSError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException)
# The single-file UI keeps its script and styles inline, so 'unsafe-inline' stays until the UI is split (DECISIONS.md).
PAGE_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://huggingface.co https://*.huggingface.co; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
BACKUP_LIST_LIMIT = 60
LOG_TAIL_BYTES = 256 * 1024
# Requests to this machine must not go through a corporate proxy that has no loopback bypass.
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
CMD_UNSAFE =re.compile(r'[&|<>^%"!\r\n]')  # characters cmd.exe interprets inside a .cmd shim call
FIND_EXECUTABLE_DEPTH = 4
FIND_EXECUTABLE_SKIP = {".venv", "__pycache__", "site-packages", "node_modules"}
TOKEN_IN_TEXT = re.compile(r"token=[0-9A-Fa-f]+")
ACTIVE_RUNTIME_FIELDS = ("id", "kind", "name", "version", "ready", "launchReady", "dependencyStatus", "setupProgress", "setupMessage", "status", "error", "path")
RESOURCE_PRESETS = {
    "balanced": {"name": "Balanced", "description": "Leave room for other work", "cpu": 80, "gpu": 80, "ram": 70, "vramReserve": 15},
    "responsive": {"name": "Responsive", "description": "Keep the desktop usable", "cpu": 90, "gpu": 90, "ram": 80, "vramReserve": 10},
    "performance": {"name": "Performance", "description": "Use nearly all available resources", "cpu": 98, "gpu": 98, "ram": 90, "vramReserve": 2},
}
BELOW_NORMAL_PRIORITY = 0x4000  # process creation flag: the engine yields to the desktop, and its children inherit that


ROOT = pathlib.Path(__file__).resolve().parent
UI_DIR = ROOT / "ui"
APP_ROOT = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home() / ".local/share")) / "Strata-Q4-Lite-Launcher"
SESSION_FILE = APP_ROOT / "gui-session.json"

# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def now_stamp() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def safe_int(value: Any, default: int = 0, low: int | None = None, high: int | None = None) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: JSON 1e999 parses to inf
        return default
    if low is not None:
        n = max(low, n)
    if high is not None:
        n = min(high, n)
    return n


def read_json(path: pathlib.Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def write_json_atomic(path: pathlib.Path, data: Any) -> None:
    """Write via a private temp file, then rename. Each call has its own temp name, and the
    rename is retried briefly because Windows refuses it while a scanner or reader holds the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())  # a power cut must not leave a zero-length state file
        for attempt in range(REPLACE_RETRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == REPLACE_RETRIES - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)  # no-op after a successful replace


def quote_display(args: list[str]) -> str:
    return subprocess.list2cmdline(args)


def kill_process_tree(pid: int) -> None:
    """End a process and every child it started. TerminateProcess alone leaves grandchildren (node.exe, workers) alive."""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass  # the process may already be gone, or taskkill is missing; the caller still checks poll()


def find_executables(folder: pathlib.Path, name: str, max_depth: int = FIND_EXECUTABLE_DEPTH) -> list[pathlib.Path]:
    """Find `name` under `folder` without descending into virtual environments or package trees.
    rglob on a Basalt install walks tens of thousands of site-packages files on every call."""
    found: list[pathlib.Path] = []
    if not folder.is_dir():
        return found
    base_depth = len(folder.parts)
    for current, dirs, files in os.walk(folder):
        here = pathlib.Path(current)
        if len(here.parts) - base_depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if d.lower() not in FIND_EXECUTABLE_SKIP]
        if any(f.lower() == name for f in files):
            found.append(here / name)
    return found


def is_private_ipv4(addr: str) -> bool:
    try:
        b = [int(x) for x in addr.split(".")]
        return len(b) == 4 and (b[0] == 10 or (b[0] == 192 and b[1] == 168) or (b[0] == 172 and 16 <= b[1] <= 31))
    except Exception:
        return False


def jsonc_to_json(text: str) -> str:
    """Strip JSONC comments while preserving strings, then remove trailing commas."""
    out: list[str] = []
    i = 0
    in_string = False
    escaped = False
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            i += 2
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            i += 2
            end = text.find("*/", i)
            if end < 0:
                raise ValueError("Unterminated JSONC block comment")
            i = end + 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    # JSONC permits trailing commas. This regex operates only after comments are removed.
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return cleaned


def find_matching_brace(text: str, start: int) -> int:
    if start >= len(text) or text[start] not in "{[":
        raise ValueError("Expected JSON object/array")
    opening = text[start]
    closing = "}" if opening == "{" else "]"
    depth = 0
    i = start
    in_string = False
    escaped = False
    in_line_comment = False
    in_block_comment = False
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if in_line_comment:
            if ch in "\r\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        elif ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        elif ch == opening:
            depth += 1
        elif ch == closing:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("Unbalanced JSON object/array")


def find_top_level_object_property(text: str, key: str) -> tuple[int, int] | None:
    """Return (opening-brace, closing-brace) for a root object property."""
    root_start = text.find("{")
    if root_start < 0:
        return None
    root_end = find_matching_brace(text, root_start)
    decoder = json.JSONDecoder()
    i = root_start + 1
    in_string = False
    escaped = False
    in_line = False
    in_block = False
    while i < root_end:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < root_end else ""
        if in_line:
            if ch in "\r\n": in_line = False
            i += 1; continue
        if in_block:
            if ch == "*" and nxt == "/": in_block = False; i += 2
            else: i += 1
            continue
        if in_string:
            if escaped: escaped = False
            elif ch == "\\": escaped = True
            elif ch == '"': in_string = False
            i += 1; continue
        if ch == "/" and nxt == "/": in_line = True; i += 2; continue
        if ch == "/" and nxt == "*": in_block = True; i += 2; continue
        if ch == '"':
            try:
                prop, end = decoder.raw_decode(text, i)
            except Exception:
                i += 1; continue
            j = end
            while j < root_end and text[j].isspace(): j += 1
            if j < root_end and text[j] == ":":
                j += 1
                while j < root_end and text[j].isspace(): j += 1
                if prop == key and j < root_end and text[j] == "{":
                    return j, find_matching_brace(text, j)
                if j < root_end and text[j] in "{[":
                    i = find_matching_brace(text, j) + 1
                    continue
                # Skip primitive value to the next comma at root depth.
                while j < root_end and text[j] not in ",": j += 1
                i = j + 1
                continue
            i = end
            continue
        if ch in "{[":
            i = find_matching_brace(text, i) + 1
            continue
        i += 1
    return None


class WindowsJob:
    """Windows Job Object CPU hard cap for one engine process.

    Memory is deliberately not capped: Strata and Basalt pin and lock RAM for their own
    tiers, and a job memory limit makes that pinning fail (see DECISIONS.md)."""
    def __init__(self) -> None:
        self.handle = None
        self.message = "Not applied"

    def assign(self, process: subprocess.Popen, cpu: int) -> str:
        if os.name != "nt":
            self.message = "Windows Job Objects are only available on Windows"
            return self.message
        try:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = ctypes.c_void_p
            self.handle = kernel.CreateJobObjectW(None, None)
            if not self.handle:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
            if not kernel.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(int(process._handle))):
                raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
        except OSError as exc:
            self.close()
            self.message = f"CPU limit unavailable: {exc}"
            return self.message
        return self.update(cpu)

    def update(self, cpu: int) -> str:
        if not self.handle:
            return self.message
        class CPU_RATE(ctypes.Structure):
            _fields_ = [("ControlFlags", ctypes.c_uint32), ("CpuRate", ctypes.c_uint32)]
        rate = CPU_RATE(0x1 | 0x4, safe_int(cpu, 80, 1, 100) * 100)  # enable + hard cap, in 1/100 percent
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if kernel.SetInformationJobObject(ctypes.c_void_p(self.handle), 15, ctypes.byref(rate), ctypes.sizeof(rate)):
            self.message = f"CPU hard cap {cpu}% · RAM managed by the engine's own budget"
        else:
            self.message = f"CPU limit failed: {ctypes.WinError(ctypes.get_last_error())}"
        return self.message

    def close(self) -> None:
        handle, self.handle = self.handle, None  # swap first: stop() and the monitor may both close
        if handle:
            ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(ctypes.c_void_p(handle))


def request_console_stop(pid: int) -> bool:
    """Send Ctrl+Break to a CREATE_NEW_PROCESS_GROUP child's hidden console, from a helper process.

    The manager has no console of its own, and a console control event can only be
    sent from a process attached to the same console. Both engines' servers treat
    Ctrl+Break as a clean stop (Strata: QUIT to the engine, then exit).
    """
    if os.name != "nt":
        return False
    script = ("import ctypes,sys; k=ctypes.windll.kernel32; k.FreeConsole(); "
              "sys.exit(0 if k.AttachConsole(int(sys.argv[1])) and k.SetConsoleCtrlHandler(None, 1) and k.GenerateConsoleCtrlEvent(1, 0) else 1)")
    try:
        done = subprocess.run([sys.executable, "-c", script, str(pid)], timeout=10, capture_output=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # The helper shares the console it signals, so the break usually ends it too:
        # STATUS_CONTROL_C_EXIT (0xC000013A) means the event was delivered.
        return done.returncode in (0, 0xC000013A, -1073741510)
    except Exception:
        return False


def suspend_process(proc: subprocess.Popen, pause: bool) -> tuple[bool, str]:
    if os.name != "nt":
        return False, "Process suspend/resume is implemented for Windows only."
    try:
        ntdll = ctypes.WinDLL("ntdll")
        fn = ntdll.NtSuspendProcess if pause else ntdll.NtResumeProcess
        status = fn(ctypes.c_void_p(int(proc._handle)))
        if status != 0:
            return False, f"Windows process control returned NTSTATUS 0x{status & 0xffffffff:08X}"
        return True, "Paused" if pause else "Resumed"
    except Exception as exc:
        return False, str(exc)


class _LanRelayHandler(socketserver.BaseRequestHandler):
    """Forward one TCP connection from a private LAN interface to loopback Strata.

    Each direction ends on its own: when one side stops sending, its remaining bytes are
    flushed and the peer gets a half-close, so a slow reader still receives the whole reply."""
    def handle(self) -> None:
        client = self.request
        upstream = None
        try:
            upstream = socket.create_connection(("127.0.0.1", self.server.target_port), timeout=8)
            client.setblocking(False)
            upstream.setblocking(False)
            peers = {client: upstream, upstream: client}
            pending = {client: bytearray(), upstream: bytearray()}
            finished, half_closed = set(), set()
            while True:
                reading = [s for s in (client, upstream) if s not in finished and len(pending[peers[s]]) < RELAY_BUFFER_BYTES]
                writing = [s for s in (client, upstream) if pending[s]]
                if not reading and not writing:
                    return
                readable, writable, broken = select.select(reading, writing, [client, upstream], RELAY_IDLE_SECONDS)
                if broken or not (readable or writable):
                    return
                for source in readable:
                    chunk = source.recv(65536)
                    if chunk:
                        pending[peers[source]].extend(chunk)
                    else:
                        finished.add(source)
                for destination in writable:
                    del pending[destination][:destination.send(pending[destination])]
                for source in finished - half_closed:
                    if not pending[peers[source]]:
                        peers[source].shutdown(socket.SHUT_WR)
                        half_closed.add(source)
        except (OSError, TimeoutError):
            return
        finally:
            for sock in (client, upstream):
                if sock:
                    try: sock.close()
                    except OSError: pass


class _LanRelayServer(socketserver.ThreadingTCPServer):
    # No allow_reuse_address: on Windows SO_REUSEADDR lets a second process share a busy port.
    daemon_threads = True
    block_on_close = False

    def __init__(self, bind_ip: str, bind_port: int, target_port: int):
        self.target_port = target_port
        super().__init__((bind_ip, bind_port), _LanRelayHandler)


class StrataManager:
    def __init__(self, root: pathlib.Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._state_save_lock = threading.RLock()
        self._integration_lock = threading.RLock()
        self.backup_root = self.root / "backups"
        self.backup_root.mkdir(exist_ok=True)
        self.state_path = self.root / "gui-state.json"
        self.legacy_profiles_path = self.root / "profiles.json"
        self.log_path = self.root / "manager.log"
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.job = WindowsJob()
        self.server_data: dict[str, Any] | None = None
        self.runtime_update_jobs: dict[str, dict[str, Any]] = {}
        self.runtime_update_lock = threading.RLock()
        self._release_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._release_cache_ttl = 300.0
        self.lan_server: _LanRelayServer | None = None
        self.lan_thread: threading.Thread | None = None
        self.gpu_restore: dict[str, Any] | None = None
        self.last_cpu_sample: tuple[float, float] | None = None
        self._hardware_cache: dict[str, Any] | None = None
        self._hardware_cache_at = 0.0
        self._hardware_cache_lock = threading.Lock()
        self.state = self._load_state()
        self.basalt_setup = BasaltSetup(self.runtime_by_id, self._save_state, self._log)
        self.api_router = LocalApiRouter(self._router_runtime_routes, self._log)
        self.performance_lab = PerformanceLab(self.root, self.hardware, self.server_status, self._log)
        self.calibration = HardwareCalibration(self.root, self.hardware)
        self.optimization = OptimizationLab(self.root, self.optimization_target, self.apply_trial_cpu, self.start_performance_benchmark,
                                            self.performance_lab.status, self.performance_lab.cancel)
        self.monitor = LiveMonitor(self.server_status, probe_engine, self.hardware, self._engine_log_tail, self._log)
        self.agent = AgentRuntime(self.root, AgentBridge(self._log, kill_process_tree), self.agent_engine, self._github_json,
                                  install_single_file, lambda: self.state.setdefault("agent", {}), self._save_state, self._log)
        self.hf_token = self._load_hf_token()
        self.downloads = ModelDownloads(lambda: self.state.setdefault("hfDownloadJobs", {}), self._save_state, self._log,
                                        lambda: self.hf_token, self._register_completed_download, f"LocalInferenceManager/{APP_VERSION}")
        self.catalog = CuratedCatalog(self.downloads.start, lambda: self.state.get("profiles", []), self.runtime_by_id)
        self.conversations = Conversations(lambda: self.state.setdefault("conversations", {}), self._save_state, self.agent_engine)
        self.engine_info: dict[str, Any] = {"features": "", "help": "", "flags": [], "featureMap": {}, "serve": False}
        self.omp_info: dict[str, Any] = {}
        self.opencode_info: dict[str, Any] = {}
        self.claude_info: dict[str, Any] = {}
        self.continue_info: dict[str, Any] = {}
        self.aider_info: dict[str, Any] = {}
        self._initialize_runtime_registry()
        self.detect_integrations()
        self.restore_stale_gpu_power()
        self._log("Manager initialized")
        threading.Thread(target=self._startup_recovery, daemon=True, name="startup-recovery").start()
        try:
            cfg = self._router_config()
            if cfg.get("enabled"):
                self.api_router.start(safe_int(cfg.get("port"), 8090, 1024, 65535))
        except Exception as exc:
            self._log(f"Saved API Router could not be restarted: {exc}", "WARN")

    @property
    def app_root(self) -> pathlib.Path:
        return self.root

    def _log(self, message: str, level: str = "INFO") -> None:
        # The session token travels in the page URL; it must never reach the log.
        line = f"[{now_stamp()}] [{level}] {TOKEN_IN_TEXT.sub('token=[redacted]', message)}"
        try:
            if self.log_path.exists() and self.log_path.stat().st_size > LOG_ROTATE_BYTES:
                os.replace(self.log_path, self.log_path.with_name("manager.log.1"))
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass  # logging must never take the manager down

    def _read_state_file(self) -> Any:
        """Return the saved state, None when there is none yet. A file that exists but cannot be
        read is never treated as 'no state': the next save would overwrite the user's profiles."""
        for attempt in range(STATE_READ_RETRIES):
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                return None
            except json.JSONDecodeError:
                stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                kept = self.state_path.with_name(f"gui-state.corrupt-{stamp}.json")
                shutil.copy2(self.state_path, kept)
                self._log(f"gui-state.json was not valid JSON; a copy was kept as {kept.name}", "ERROR")
                return None
            except PermissionError:  # a scanner or indexer briefly holds the file
                if attempt == STATE_READ_RETRIES - 1:
                    raise
                time.sleep(0.2 * (attempt + 1))

    def _load_state(self) -> dict[str, Any]:
        state = self._read_state_file()
        if isinstance(state, dict):
            # Port migration: 8080 was the previous generated default. It runs once;
            # a user who later picks 8080 on purpose keeps it.
            if not state.get("portMigrationDone"):
                migrated = 0
                for item in state.get("profiles", []):
                    if isinstance(item, dict) and safe_int(item.get("EnginePort"), 0) == 8080:
                        item["EnginePort"] = DEFAULT_PORT
                        migrated += 1
                if migrated:
                    self._log(f"Migrated {migrated} legacy profile(s) from default API port 8080 to {DEFAULT_PORT}")
                state["portMigrationDone"] = True
            # Keep a full copy of the state file before the first run of each new app version.
            if str(state.get("version", "")) != APP_VERSION:
                self.backup_file(self.state_path, "version-migration")
            state.setdefault("profiles", [])
            state.setdefault("enginePath", "")
            state.setdefault("selectedProfileId", "")
            state.setdefault("lastProfileId", "")
            state.setdefault("integrations", {})
            state.setdefault("runtimes", [])
            state.setdefault("activeRuntimeId", "")
            state.setdefault("modelRoots", [])
            state.setdefault("libraryCache", [])
            state.setdefault("hfDownloadJobs", {})
            state.setdefault("hfTokenConfigured", False)
            state.setdefault("apiRouter", {"port": 8090, "routes": [], "enabled": False})
            if isinstance(state.get("apiRouter"), dict):
                routes = state["apiRouter"].get("routes", [])
                if isinstance(routes, list):
                    for route in routes:
                        if isinstance(route, dict):
                            for secret_key in ("apiKey", "token", "secret", "authorization"):
                                route.pop(secret_key, None)
            for profile in state.get("profiles", []):
                self._normalize_profile(profile)
            valid_profiles = [x for x in state.get("profiles", []) if isinstance(x, dict) and x.get("Id") and x.get("Model")]
            valid_ids = {x.get("Id") for x in valid_profiles}
            if state.get("selectedProfileId") not in valid_ids:
                preferred = state.get("lastProfileId")
                state["selectedProfileId"] = preferred if preferred in valid_ids else (valid_profiles[0]["Id"] if valid_profiles else "")
            if state.get("lastProfileId") not in valid_ids:
                state["lastProfileId"] = state.get("selectedProfileId", "")
            return state
        profiles: list[dict[str, Any]] = []
        legacy = read_json(self.legacy_profiles_path, [])
        if isinstance(legacy, dict):
            legacy = [legacy]
        if isinstance(legacy, list):
            for p in legacy:
                if isinstance(p, dict):
                    profiles.append(self._normalize_profile(dict(p)))
        engine_file = self.root / "engine-path.txt"
        engine_path = ""
        try:
            engine_path = engine_file.read_text(encoding="utf-8-sig").strip()
        except Exception:
            pass
        last_id = ""
        try:
            last_id = (self.root / "last-profile.txt").read_text(encoding="utf-8-sig").strip()
        except Exception:
            pass
        state = {"version": APP_VERSION, "enginePath": engine_path, "profiles": profiles, "selectedProfileId": last_id, "lastProfileId": last_id, "integrations": {}, "runtimes": [], "activeRuntimeId": "", "modelRoots": [], "libraryCache": [], "hfDownloadJobs": {}, "hfTokenConfigured": False, "apiRouter": {"port": 8090, "routes": [], "enabled": False}, "createdAt": now_stamp()}
        self._save_state(state)
        return state

    def _normalize_profile(self, p: dict[str, Any]) -> dict[str, Any]:
        p.setdefault("Id", str(uuid.uuid4()))
        p.setdefault("RuntimeKind", "strata-q4-lite")
        p.setdefault("RuntimeId", "")
        p.setdefault("ModelFormat", pathlib.Path(str(p.get("Model", ""))).suffix.lower().lstrip("."))
        p.setdefault("BasaltGpu", "0")
        p.setdefault("BasaltGpuMode", "")
        p.setdefault("BasaltGpuShare", "")
        p.setdefault("BasaltKv", "int8")
        p.setdefault("BasaltVision", "dynamic")
        p.setdefault("BasaltVramReserveMiB", 700)
        p.setdefault("BasaltRamReserveMiB", 4096)
        p.setdefault("BasaltPeerReserveMiB", 600)
        p.setdefault("BasaltIdleSleep", 300)
        p.setdefault("BasaltConversationCacheDiskMiB", 0)
        p.setdefault("BasaltExpertCache", "auto")
        p.setdefault("BasaltResidentExperts", True)
        p.setdefault("BasaltRouterEnabled", True)
        p.setdefault("Name", pathlib.Path(p.get("Folder", "Model profile")).name or "Model profile")
        p.setdefault("Folder", "")
        p.setdefault("Model", "")
        p.setdefault("Ple", None)
        p.setdefault("Mtp", None)
        p.setdefault("Vision", None)
        p.setdefault("Loop", None)
        p.setdefault("ContextMax", Q4_STRATA_FAMILY_CEILING)
        p.setdefault("ContextSource", "Q4-Lite .strata family ceiling fallback")
        p.setdefault("Context", min(131072, safe_int(p.get("ContextMax"), Q4_STRATA_FAMILY_CEILING, 2048, 2097152)))
        p["ContextMax"] = safe_int(p.get("ContextMax"), Q4_STRATA_FAMILY_CEILING, 2048, 2097152)
        p["Context"] = min(safe_int(p.get("Context"), 131072, 2048, 2097152), p["ContextMax"])
        p["EnginePort"] = safe_int(p.get("EnginePort"), DEFAULT_PORT, 1, 65535)
        p["LanPort"] = safe_int(p.get("LanPort"), DEFAULT_LAN_PORT, 1, 65535)
        p.setdefault("Lan", False)
        p.setdefault("ResourceMode", "balanced")
        p.setdefault("CustomCpu", 80)
        p.setdefault("CustomGpu", 80)
        p.setdefault("CustomRam", 70)
        p.setdefault("CustomVramReserve", 20)
        p.setdefault("GpuIndex", -1)
        p.setdefault("Kv", "int8")
        p.setdefault("Spec", 2)
        p.setdefault("MaxOutputTokens", 32768)
        p.setdefault("ToolsEnabled", True)
        p.setdefault("ExtraArgs", [])
        p.setdefault("ParallelRequests", 1)
        p.setdefault("KvInitCells", 0)
        p.setdefault("VisionReserveMiB", 512)
        p.setdefault("LoopPasses", 2)
        p.setdefault("LoopCoda", "universal")
        if not isinstance(p.get("ExtraArgs"), list): p["ExtraArgs"] = []
        return p

    def _save_state(self, state: dict[str, Any] | None = None) -> None:
        # Download workers, setup workers and HTTP handlers all save; one writer at a time.
        with self._state_save_lock:
            if state is not None:
                self.state = state
            self.state["version"] = APP_VERSION
            self.state["updatedAt"] = now_stamp()
            for attempt in range(STATE_SERIALIZE_RETRIES):
                try:
                    write_json_atomic(self.state_path, self.state)
                    break
                except RuntimeError:  # another thread changed the dict while it was being serialised
                    if attempt == STATE_SERIALIZE_RETRIES - 1:
                        raise
                    time.sleep(0.02)

    def profile(self, profile_id: str | None = None) -> dict[str, Any] | None:
        pid = profile_id or self.state.get("selectedProfileId")
        for p in self.state.get("profiles", []):
            if p.get("Id") == pid:
                return p
        return None

    def save_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self._normalize_profile(profile)
            # The caller may pass the profile object already held in self.state.
            # Copy it before clearing/replacing an existing profile to avoid
            # clearing the source object when it aliases the destination.
            profile = dict(profile)
            if not profile.get("Model"):
                raise ValueError("Select a main model before saving this profile")
            model_path = pathlib.Path(str(profile.get("Model", "")))
            expected_kind = runtime_for_model(model_path, profile.get("RuntimeKind", ""))
            if not expected_kind:
                raise ValueError("The selected file requires a matching runtime. Choose a native pack or a GGUF explicitly supported by Magnitude.")
            profile["ModelFormat"] = model_path.suffix.lower().lstrip(".")
            profile["RuntimeKind"] = expected_kind
            chosen_runtime = self.runtime_by_id(profile.get("RuntimeId"))
            minimum = str(profile.get("MinRuntimeVersion") or "")
            if not chosen_runtime or chosen_runtime.get("kind") != expected_kind or not pathlib.Path(chosen_runtime.get("path", "")).is_file() or not version_satisfies(chosen_runtime.get("version", ""), minimum):
                profile["RuntimeId"] = self._first_runtime_id(expected_kind, minimum)
            if expected_kind == "basalt":
                # Basalt packs carry their own vision implementation; Strata-only companions
                # must never leak into a Basalt launch profile.
                profile["Ple"] = profile["Mtp"] = profile["Vision"] = profile["Loop"] = None
            profile["EnginePort"] = safe_int(profile.get("EnginePort"), DEFAULT_PORT, 1, 65535)
            profile["LanPort"] = safe_int(profile.get("LanPort"), DEFAULT_LAN_PORT, 1, 65535)
            profile["Context"] = min(safe_int(profile.get("Context"), 131072, 2048, 2097152), safe_int(profile.get("ContextMax"), Q4_STRATA_FAMILY_CEILING, 2048, 2097152))
            profile.pop("LastQualification", None)
            existing = next((x for x in self.state["profiles"] if x.get("Id") == profile["Id"]), None)
            evidence = (existing or {}).get("LastQualification") or {}
            if evidence.get("fingerprint") == profile_fingerprint(profile):
                profile["LastQualification"] = evidence
            if existing is None:
                self.state["profiles"].append(profile)
            else:  # swap the list slot in one step; clear()+update() could be saved half-empty
                self.state["profiles"][self.state["profiles"].index(existing)] = profile
            self.state["selectedProfileId"] = profile["Id"]
            self.state["lastProfileId"] = profile["Id"]
            self._save_state()
            return profile

    def attach_companion(self, profile_id: str, role: str, choose_path: Callable[[str, list[str]], str | None]) -> dict[str, Any] | None:
        """Open the picker for a saved Strata profile and merge one attachment into its current value."""
        roles = {"ple": ("Ple", ".gguf"), "mtp": ("Mtp", ".strata"), "vision": ("Vision", ".strata")}
        if role not in roles:
            raise ValueError("Unknown companion role")
        field, suffix = roles[role]
        with self.lock:
            profile = self._companion_profile(profile_id)
            if role == "ple" and profile.get("RuntimeKind") == "strata-nemochonk":
                raise ValueError("NemoChonk does not use a separate PLE component")
            original = profile["Model"]
        picked = choose_path("file", [suffix])
        if not picked:
            return None
        path = pathlib.Path(picked)
        if path.suffix.lower() != suffix or not path.is_file():
            raise ValueError(f"Choose an existing {suffix} file for this companion")
        with self.lock:
            current = self._companion_profile(profile_id)
            if current["Model"] != original:
                raise ValueError("The main model changed while choosing the companion. Choose the file again.")
            updated = {**current, field: str(path)}
            profiles = self.state["profiles"]
            index = profiles.index(current)
            profiles[index] = updated
            try:
                self._save_state()
            except OSError:
                profiles[index] = current
                raise
            return updated

    def _companion_profile(self, profile_id: str) -> dict[str, Any]:
        profile = self.profile(profile_id) if profile_id else None
        if not profile:
            raise LookupError("Choose a saved model profile first")
        if pathlib.Path(str(profile.get("Model") or "")).suffix.lower() != ".strata":
            raise ValueError("Companion files can be attached to Strata profiles")
        return profile

    def engine_candidates(self) -> list[str]:
        candidates: list[str] = []
        saved = self.state.get("enginePath")
        if saved and pathlib.Path(saved).is_file(): candidates.append(saved)
        roots = [
            pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Strata/components/shapes/q4_lite/engine",
            pathlib.Path(os.environ.get("PROGRAMDATA", "")) / "Strata/components/shapes/q4_lite/engine",
            pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Strata/components",
            pathlib.Path(os.environ.get("PROGRAMDATA", "")) / "Strata/components",
        ]
        for root in roots:
            if root.is_dir():
                try:
                    for path in root.rglob(ENGINE_NAME):
                        if path.is_file(): candidates.append(str(path))
                except Exception:
                    pass
        found = shutil.which(ENGINE_NAME)
        if found: candidates.append(found)
        unique = []
        seen = set()
        for item in candidates:
            norm = os.path.normcase(os.path.abspath(item))
            if norm not in seen:
                unique.append(item); seen.add(norm)
        return unique

    def set_engine(self, path: str) -> dict[str, Any]:
        runtime = self.add_runtime(path, "strata-q4-lite", persist=False)
        self.select_runtime(runtime["id"])
        return self.engine_summary()

    def inspect_engine(self) -> dict[str, Any]:
        path = self.state.get("enginePath") or ""
        if not path or not pathlib.Path(path).is_file():
            self.engine_info = {"features": "", "help": "", "flags": [], "featureMap": {}, "serve": False, "error": "Engine not found"}
            return self.engine_summary()
        def run(args: list[str]) -> str:
            try:
                cp = subprocess.run([path] + args, cwd=str(pathlib.Path(path).parent), capture_output=True, text=True, timeout=12, errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return (cp.stdout or "") + ("\n" + cp.stderr if cp.stderr else "")
            except Exception as exc:
                return f"[probe failed: {exc}]"
        features = run(["--features"])
        help_text = run(["--help"])
        flag_set = sorted(set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9-]*", help_text)))
        fmap = {k.strip(): v.strip() for k, v in re.findall(r"([a-zA-Z][a-zA-Z0-9_-]*)\s*=\s*([^\s,]+)", features)}
        self.engine_info = {"features": features.strip(), "help": help_text.strip(), "flags": flag_set, "featureMap": fmap, "serve": ("--serve" in flag_set or fmap.get("serve") == "1"), "portSupported": "--port" in flag_set, "modelSupported": "--model" in flag_set, "error": ""}
        return self.engine_summary()

    def engine_summary(self) -> dict[str, Any]:
        path = self.state.get("enginePath") or ""
        active = self.runtime_by_id(self.state.get("activeRuntimeId", ""))
        info = dict(self.engine_info)
        if active and active.get("kind") == "basalt":
            info = {"features": "Basalt server API", "help": active.get("probeText", ""), "flags": [], "featureMap": active.get("features", {}), "serve": bool(active.get("ready")), "error": active.get("error", ""), "launchReady": bool(active.get("ready")) if active.get("kind") != "basalt" else bool((pathlib.Path(active.get("envPath") or (pathlib.Path(active.get("root", "")) / ".venv")) / "Scripts" / "python.exe").is_file() and (not active.get("cuda13") or active.get("cuda13", {}).get("available")) and active.get("hardware", {}).get("supported") is not False)}
            path = active.get("path", path)
        return {"path": path, "found": bool(path and pathlib.Path(path).is_file()), "activeKind": active.get("kind") if active else "strata-q4-lite", "activeRuntimeId": active.get("id", "") if active else "", **info}

    def _initialize_runtime_registry(self) -> None:
        """Migrate the v4.2 engine path into the versioned runtime registry."""
        self.state.setdefault("runtimes", [])
        self.state.setdefault("modelRoots", [])
        self.state.setdefault("libraryCache", [])
        legacy = str(self.state.get("enginePath") or "").strip()
        if legacy and pathlib.Path(legacy).is_file():
            try:
                self.add_runtime(legacy, "strata-q4-lite", persist=False)
            except Exception as exc:
                self._log(f"Legacy Strata engine migration could not probe the executable: {exc}", "WARN")
        # Search only conventional install locations and PATH; never crawl whole drives.
        for candidate in self.runtime_candidates(include_registered=True):
            try:
                self.add_runtime(candidate["path"], candidate["kind"], persist=False)
            except Exception as exc:
                self._log(f"Runtime discovery skipped {candidate.get('path')}: {exc}", "WARN")
        runtimes = self.state.get("runtimes", [])
        active_id = self.state.get("activeRuntimeId")
        if not any(r.get("id") == active_id and pathlib.Path(r.get("path", "")).is_file() for r in runtimes):
            preferred = next((r for r in runtimes if r.get("kind") == "strata-q4-lite" and r.get("ready")), None) or next((r for r in runtimes if r.get("ready")), None)
            if preferred:
                self.state["activeRuntimeId"] = preferred["id"]
        active = self.runtime_by_id(self.state.get("activeRuntimeId", ""))
        if active and active.get("kind") == "strata-q4-lite":
            self.state["enginePath"] = active["path"]
            try: self.inspect_engine()
            except Exception: pass
        self._save_state()

    def runtime_by_id(self, runtime_id: str | None) -> dict[str, Any] | None:
        if not runtime_id:
            return None
        for runtime in self.state.get("runtimes", []):
            if runtime.get("id") == runtime_id:
                return runtime
        return None

    def _first_runtime_id(self, kind: str, minimum: str = "") -> str:
        match = next((r for r in self.state.get("runtimes", []) if r.get("kind") == kind and pathlib.Path(r.get("path", "")).is_file() and version_satisfies(r.get("version", ""), minimum)), None)
        return str(match.get("id", "")) if match else ""

    def runtime_candidates(self, include_registered: bool = True) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        if include_registered:
            for runtime in self.state.get("runtimes", []):
                path = str(runtime.get("path", ""))
                if path and pathlib.Path(path).is_file():
                    key = os.path.normcase(os.path.abspath(path))
                    if key not in seen:
                        found.append({"path": path, "kind": runtime.get("kind", ""), "source": "registered"}); seen.add(key)
        for path in self.engine_candidates():
            key = os.path.normcase(os.path.abspath(path))
            if key not in seen:
                found.append({"path": path, "kind": "strata-q4-lite", "source": "discovered"}); seen.add(key)
        basalt_paths: list[str] = []
        which = shutil.which("basalt.exe") or shutil.which("basalt")
        if which: basalt_paths.append(which)
        roots = [
            pathlib.Path(os.environ.get("LOCALAPPDATA", "C:/Users/Default/AppData/Local")) / "Basalt" / "bin" / "basalt.exe",
            pathlib.Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "Basalt" / "bin" / "basalt.exe",
            pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Basalt" / "bin" / "basalt.exe",
            pathlib.Path(os.environ.get("USERPROFILE", str(pathlib.Path.home()))) / "Basalt" / "bin" / "basalt.exe",
        ]
        basalt_paths.extend(str(x) for x in roots if x.is_file())
        # Managed installations are stored beneath this application-owned folder.
        # Discover them independently of PATH and external Strata/Basalt installs.
        managed = self.root / "managed-runtimes"
        if managed.is_dir():
            for candidate in managed.rglob("strata-q4-lite.exe"):
                if candidate.is_file():
                    key = os.path.normcase(os.path.abspath(str(candidate)))
                    if key not in seen:
                        found.append({"path": str(candidate), "kind": "strata-q4-lite", "source": "discovered"}); seen.add(key)
            for candidate in managed.rglob("basalt.exe"):
                if candidate.is_file():
                    key = os.path.normcase(os.path.abspath(str(candidate)))
                    if key not in seen:
                        found.append({"path": str(candidate), "kind": "basalt", "source": "discovered"}); seen.add(key)
        extra = []
        strata_components = pathlib.Path(os.environ.get("LOCALAPPDATA", str(pathlib.Path.home()))) / "Strata" / "components"
        if strata_components.is_dir():
            extra.extend((path, "strata-nemochonk") for path in strata_components.rglob("strata-nemochonk.exe"))
        if managed.is_dir():
            for kind in ("strata-nemochonk", "magnitude"):
                extra.extend((path, kind) for path in managed.rglob(kind + ".exe"))
        for path, kind in extra:
            if path.is_file():
                key = os.path.normcase(os.path.abspath(str(path)))
                if key not in seen:
                    found.append({"path": str(path), "kind": kind, "source": "discovered"})
                    seen.add(key)
        for path in basalt_paths:
            key = os.path.normcase(os.path.abspath(path))
            if key not in seen:
                found.append({"path": path, "kind": "basalt", "source": "discovered"}); seen.add(key)
        return found

    def _is_managed_runtime_path(self, path: str) -> bool:
        try:
            pathlib.Path(path).resolve().relative_to((self.root / "managed-runtimes").resolve())
            return True
        except (ValueError, OSError):
            return False

    def resolve_runtime_for_profile(self, profile_id: str = "") -> dict[str, Any]:
        """Re-discover saved and conventional engines and pin a matching one to the selected model."""
        profile = next((x for x in self.state.get("profiles", []) if x.get("Id") == profile_id), None) if profile_id else self.profile()
        if not profile:
            raise ValueError("Select or import a model profile before launching")
        model = pathlib.Path(str(profile.get("Model", "")).strip()).expanduser()
        if not model.is_file():
            raise ValueError(f"The selected model file is missing: {model}")
        expected_kind = runtime_for_model(model, profile.get("RuntimeKind", ""))
        if not expected_kind:
            raise ValueError("No launch adapter is installed for this model format. Select a .strata or .basalt main model.")
        profile["RuntimeKind"] = expected_kind
        profile["ModelFormat"] = model.suffix.lower().lstrip(".")
        candidates = [x for x in self.runtime_candidates(include_registered=True)
                      if x.get("kind") == expected_kind and pathlib.Path(x.get("path", "")).is_file()]
        refreshed = []
        errors = []
        for candidate in candidates:
            try:
                refreshed.append(self.add_runtime(candidate["path"], expected_kind, persist=False))
            except Exception as exc:
                errors.append(f"{candidate.get('path')}: {exc}")
                self._log(f"Runtime auto-discovery probe failed for {candidate.get('path')}: {exc}", "WARN")
        if not refreshed:
            detail = (" Probe errors: " + " | ".join(errors[:3])) if errors else ""
            self._log(f"No matching runtime found for {model}", "ERROR")
            raise ValueError("No installed compatible runtime was found. Checked saved registrations, PATH, standard installation locations and the manager-owned managed-runtimes folder. Add a custom executable in Runtime Manager if it is stored elsewhere." + detail)
        preferred = str(profile.get("RuntimeId") or "")
        minimum = str(profile.get("MinRuntimeVersion") or "")
        if expected_kind == "basalt" and is_nemochonk(model):
            minimum = minimum or "0.9.0"
        if expected_kind == "strata-nemochonk":
            minimum = minimum or "0.1.85"
        refreshed = [item for item in refreshed if version_satisfies(item.get("version", ""), minimum)]
        if not refreshed:
            raise ValueError(f"No installed compatible runtime was found for {expected_kind} {minimum} or later. Install the recommended engine build.")
        runtime = next((x for x in refreshed if x.get("id") == preferred), None)
        if runtime is None:
            active = self.runtime_by_id(self.state.get("activeRuntimeId", ""))
            runtime = next((x for x in refreshed if active and x.get("id") == active.get("id")), None)
        if runtime is None and expected_kind == "basalt":
            runtime = next((x for x in refreshed if x.get("dependencyStatus") == "Installed"), None)
        if runtime is None:
            runtime = next((x for x in refreshed if x.get("managedByApp")), refreshed[0])
        profile["RuntimeId"] = runtime["id"]
        self.state["selectedProfileId"] = profile["Id"]
        self.state["lastProfileId"] = profile["Id"]
        self.state["activeRuntimeId"] = runtime["id"]
        if expected_kind == "strata-q4-lite":
            self.state["enginePath"] = runtime["path"]
            try: self.inspect_engine()
            except Exception as exc: self._log(f"Strata CLI capability inspection inconclusive; adapter will validate live API after launch: {exc}", "WARN")
        self._save_state()
        self._log(f"Resolved runtime {runtime.get('name')} ({runtime.get('path')}) for {model}")
        return {"profile": profile, "runtime": {k: v for k, v in runtime.items() if k not in {"probeText", "python", "setupLog"}}, "state": self.app_state()}

    def add_runtime(self, path: str, kind: str, persist: bool = True) -> dict[str, Any]:
        if kind not in RUNTIME_NAMES:
            raise ValueError("Choose Strata Q4-Lite, Strata NemoChonk, Basalt or Magnitude")
        selected = pathlib.Path(path).expanduser()
        if selected.is_dir():
            selected = selected / (kind + ".exe")
        # The browser supplies this path and probing runs the file, so only the engine's own name is accepted.
        if selected.stem.lower() != kind:
            raise ValueError(f"Select the engine executable ({kind}.exe), not '{selected.name}'")
        info = probe_runtime(str(selected), kind)
        rid = runtime_identity(str(selected), kind)
        record = {
            "id": rid, "kind": kind, "name": f"{RUNTIME_NAMES[kind]} {info.get('version', 'Unknown')}",
            "path": info["path"], "version": info.get("version", "Unknown"), "ready": bool(info.get("ready")),
            "status": info.get("status", "Inspected"), "error": info.get("error", ""),
            "features": info.get("features", {}), "flags": info.get("flags", []),
            "compatible": info.get("compatible", info.get("ready", False)),
            "serveSupported": info.get("serveSupported", False), "modelSupported": info.get("modelSupported", False),
            "portSupported": info.get("portSupported", False), "nativePort": info.get("nativePort", 8080),
            "root": info.get("root", str(pathlib.Path(info["path"]).parent)), "probeText": info.get("probeText", ""),
            "python312": info.get("python312", []), "python": info.get("python", {}), "pythonReady": info.get("pythonReady", bool(info.get("python"))), "serveDir": info.get("serveDir", ""), "requirements": info.get("requirements", ""),
            "cuda13": info.get("cuda13", {}), "hardware": info.get("hardware", {}), "warnings": info.get("warnings", []),
            "dependencyStatus": "Not installed" if kind == "basalt" else "Not required", "envPath": "",
            "registeredAt": now_stamp(),
            "managedByApp": self._is_managed_runtime_path(info["path"]),
        }
        runtimes = self.state.setdefault("runtimes", [])
        existing = next((x for x in runtimes if x.get("id") == rid), None)
        if existing:
            # A re-probe must not discard an already prepared Basalt environment,
            # dependency logs, setup progress, or the original registration date.
            for key in ("envPath", "dependencyStatus", "setupProgress", "setupMessage", "setupLog", "registeredAt"):
                if existing.get(key) not in (None, ""):
                    record[key] = existing[key]
            existing.update(record)
        else:
            runtimes.append(record)
        if kind == "strata-q4-lite" and not self.state.get("enginePath"):
            self.state["enginePath"] = info["path"]
        if not self.state.get("activeRuntimeId"):
            self.state["activeRuntimeId"] = rid
        self._log(f"Runtime detected: kind={kind} version={record.get('version')} exists={pathlib.Path(record['path']).is_file()} managed={record.get('managedByApp')} ready={record.get('ready')} path={record['path']}")
        if persist:
            self._save_state()
            self._auto_prepare_basalt(record)
        return record

    def rescan_runtimes(self) -> dict[str, Any]:
        """Re-probe every registered and conventionally installed engine, then save once."""
        candidates = self.runtime_candidates()
        added, refreshed = [], []
        for item in candidates:
            try:
                existed = self.runtime_by_id(runtime_identity(item["path"], item["kind"])) is not None
                runtime = self.add_runtime(item["path"], item["kind"], persist=False)
                (refreshed if existed else added).append(runtime)
            except Exception as exc:
                self._log(f"Runtime discovery/probe failed for {item['path']}: {exc}", "WARN")
        self._save_state()
        return {"candidates": candidates, "runtimes": self.runtime_summaries(), "added": added, "refreshed": refreshed}

    def _auto_prepare_basalt(self, runtime: dict[str, Any]) -> None:
        """Start dependency provisioning for a complete Basalt tree without user action."""
        try:
            if not AUTO_PREPARE_DEPENDENCIES:
                return
            if runtime.get("kind") != "basalt" or not runtime.get("ready"):
                return
            if (runtime.get("hardware") or {}).get("supported") is False:
                return
            self.start_runtime_setup(runtime["id"])
        except Exception as exc:
            self._log(f"Automatic Basalt preparation was not started: {exc}", "WARN")

    @property
    def runtime_setup_jobs(self) -> dict[str, dict[str, Any]]:
        return self.basalt_setup.jobs

    def runtime_setup_status(self, runtime_id: str) -> dict[str, Any]:
        return self.basalt_setup.status(runtime_id)

    def start_runtime_setup(self, runtime_id: str) -> dict[str, Any]:
        return self.basalt_setup.start(runtime_id)

    def runtime_launch_env(self, runtime: dict[str, Any]) -> dict[str, str] | None:
        return basalt_launch_environment(runtime) if runtime.get("kind") == "basalt" else None

    def select_runtime(self, runtime_id: str) -> dict[str, Any]:
        runtime = self.runtime_by_id(runtime_id)
        if not runtime or not pathlib.Path(runtime.get("path", "")).is_file():
            raise ValueError("Selected runtime is missing; rescan or import its executable")
        fresh = probe_runtime(runtime["path"], runtime["kind"])
        runtime.update({"version": fresh.get("version", runtime.get("version", "Unknown")), "ready": fresh.get("ready", False), "status": fresh.get("status", "Inspected"), "error": fresh.get("error", ""), "features": fresh.get("features", {}), "flags": fresh.get("flags", []), "compatible": fresh.get("compatible", False), "serveSupported": fresh.get("serveSupported", False), "modelSupported": fresh.get("modelSupported", False), "portSupported": fresh.get("portSupported", False), "nativePort": fresh.get("nativePort", 8080), "probeValidated": fresh.get("probeValidated", False), "probeText": fresh.get("probeText", ""), "python312": fresh.get("python312", []), "python": fresh.get("python", runtime.get("python", {})), "pythonReady": fresh.get("pythonReady", bool(fresh.get("python") or runtime.get("python"))), "cuda13": fresh.get("cuda13", runtime.get("cuda13", {})), "hardware": fresh.get("hardware", runtime.get("hardware", {})), "warnings": fresh.get("warnings", runtime.get("warnings", []))})
        self.state["activeRuntimeId"] = runtime_id
        if runtime["kind"] == "strata-q4-lite":
            self.state["enginePath"] = runtime["path"]
            self.inspect_engine()
        else:
            self.engine_info = {"features": "Basalt server API", "help": runtime.get("probeText", ""), "flags": [], "featureMap": runtime.get("features", {}), "serve": bool(runtime.get("ready")), "error": runtime.get("error", "")}
        self._save_state()
        return runtime

    def runtime_summaries(self) -> list[dict[str, Any]]:
        out = []
        for r in self.state.get("runtimes", []):
            path_exists = pathlib.Path(r.get("path", "")).is_file()
            # Strata Q4-Lite availability is determined by the actual executable.
            # Help output parsing is advisory only; the adapter attempts the
            # documented command and validates the live API after process start.
            server_ready = r.get("kind") not in STRATA_KINDS or (path_exists and StrataServer.find_control(r.get("path", "")) is not None)
            launch_ready = bool(path_exists and server_ready) if r.get("kind") in STRATA_KINDS else bool(path_exists and r.get("ready"))
            if r.get("kind") == "basalt":
                env_path = pathlib.Path(r.get("envPath") or (pathlib.Path(r.get("root", "")) / ".venv"))
                venv_ready = (env_path / "Scripts" / "python.exe").is_file()
                cuda = r.get("cuda13") or {}
                cuda_ready = bool(cuda.get("available")) if cuda else True
                hardware = r.get("hardware") or {}
                hardware_status = hardware.get("status", "Unknown")
                launch_ready = launch_ready and venv_ready and cuda_ready and hardware.get("supported") is not False
            else:
                venv_ready, cuda_ready, hardware_status = True, True, "Not applicable"
            record = {**r, "ready": (path_exists if r.get("kind") in STRATA_KINDS else bool(r.get("ready"))), "exists": path_exists, "serverReady": server_ready, "launchReady": launch_ready, "venvReady": venv_ready, "cudaReady": cuda_ready, "hardwareStatus": hardware_status, "active": r.get("id") == self.state.get("activeRuntimeId")}
            out.append({k: v for k, v in record.items() if k not in {"probeText", "python", "setupLog"}})
        return out

    def default_model_roots(self) -> list[str]:
        roots = []
        env_root = os.environ.get("LLM_MODELS") or os.environ.get("STRATA_MODEL_ROOT")
        if env_root and pathlib.Path(env_root).is_dir(): roots.append(str(pathlib.Path(env_root).resolve()))
        letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if os.name == "nt" else ""
        for letter in letters:
            for name in ("LLM Models", "AI Models"):
                candidate = pathlib.Path(f"{letter}:/{name}")
                if candidate.is_dir(): roots.append(str(candidate.resolve()))
        home_models = pathlib.Path.home() / "LLM Models"
        if home_models.is_dir(): roots.append(str(home_models.resolve()))
        return list(dict.fromkeys(roots))

    def add_model_root(self, folder: str) -> list[str]:
        root = pathlib.Path(folder).expanduser().resolve()
        if not root.is_dir(): raise ValueError("Select an existing model directory")
        roots = self.state.setdefault("modelRoots", [])
        if str(root) not in roots: roots.append(str(root))
        self._save_state()
        return roots

    def remove_model_root(self, folder: str) -> list[str]:
        target = os.path.normcase(os.path.abspath(folder))
        self.state["modelRoots"] = [x for x in self.state.get("modelRoots", []) if os.path.normcase(os.path.abspath(x)) != target]
        self._save_state()
        return self.state["modelRoots"]

    def _local_model_metadata(self, folder: pathlib.Path) -> dict[str, Any]:
        config = None
        for name in ("config.json", "model_config.json", "params.json", "metadata.json"):
            candidate = folder / name
            if candidate.is_file():
                config = read_json(candidate, None)
                if isinstance(config, dict):
                    break
        config = config if isinstance(config, dict) else {}
        return {
            "modelType": config.get("model_type", ""),
            "architectures": config.get("architectures", []) if isinstance(config.get("architectures", []), list) else [],
            "context": self._read_context_metadata(folder),
            "hiddenLayers": config.get("num_hidden_layers") or config.get("n_layer"),
            "hiddenSize": config.get("hidden_size") or config.get("n_embd"),
        }

    def _local_compatibility(self, fmt: str, size: int, runtime_summaries: list[dict[str, Any]] | None = None, runtime_kind: str = "") -> dict[str, Any]:
        kind = runtime_kind or ("strata-q4-lite" if fmt == "strata" else "basalt" if fmt == "basalt" else "")
        available_runtimes = runtime_summaries if runtime_summaries is not None else self.runtime_summaries()
        runtimes = [r for r in available_runtimes if kind and r.get("kind") == kind]
        ready = any(r.get("launchReady") for r in runtimes)
        if kind:
            status = "Ready" if ready else "Runtime setup required" if runtimes else "Matching runtime not installed"
        elif fmt == "gguf":
            status = "No GGUF runtime adapter"
        else:
            status = "Checkpoint / conversion required"
        return {
            "runtimeKind": kind, "runtimeCount": len(runtimes), "runtimeReady": ready, "status": status,
            "estimatedWeightMemoryBytes": int(size * 1.18) if size else None,
            "quantization": self._hf_quant_label("model." + fmt) if hasattr(self, "_hf_quant_label") else "Unknown",
        }

    def scan_global_library(self) -> dict[str, Any]:
        """Index supported packs and raw checkpoints across configured roots."""
        roots = self.state.get("modelRoots") or []
        if not roots:
            roots = self.default_model_roots()
            self.state["modelRoots"] = roots
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        max_files = 50000
        scanned = 0
        ignored = {".git", "__pycache__", "node_modules", ".venv", "venv", "env", "tmp", "temp", "trash"}
        for root_text in roots:
            root = pathlib.Path(root_text)
            if not root.is_dir(): continue
            for base, dirs, names in os.walk(root):
                dirs[:] = [d for d in dirs if d.lower() not in ignored and not d.startswith(".")]
                scanned += len(names)
                if scanned > max_files: break
                base_path = pathlib.Path(base)
                safe_names = [n for n in names if pathlib.Path(n).suffix.lower() in {".strata", ".basalt", ".gguf", ".safetensors"}]
                has_config = (base_path / "config.json").is_file() and any(n.lower().endswith((".safetensors", ".safetensors.index.json")) for n in names)
                if has_config:
                    key = os.path.normcase(os.path.abspath(str(base_path)))
                    if key not in seen:
                        total = sum((base_path / n).stat().st_size for n in names if n.lower().endswith((".safetensors", ".safetensors.index.json")) and (base_path / n).is_file())
                        entries.append({"id": runtime_identity(str(base_path), "safetensors-checkpoint"), "name": base_path.name, "path": str(base_path.resolve()), "format": "safetensors", "kind": "checkpoint", "size": total, "runtimeKind": "", "compatibility": "Requires conversion or a compatible checkpoint runtime", "context": self._read_context_metadata(base_path), "root": str(root)})
                        seen.add(key)
                for name in safe_names:
                    file_path = base_path / name
                    try:
                        key = os.path.normcase(os.path.abspath(str(file_path)))
                        if key in seen: continue
                        size = file_path.stat().st_size
                        ext = file_path.suffix.lower()
                        if ext == ".strata":
                            if re.search(r"(?i)(mtp|vision|loop)", file_path.name):
                                continue
                            runtime_kind = runtime_for_model(file_path)
                            kind, compat = "pack", RUNTIME_NAMES[runtime_kind]
                        elif ext == ".basalt":
                            kind, runtime_kind, compat = "pack", "basalt", "Basalt"
                        elif ext == ".gguf":
                            runtime_kind = runtime_for_model(file_path)
                            kind, compat = ("pack", "Magnitude family · local validation required") if runtime_kind else ("weights", "No matching GGUF family detected")
                        else:
                            continue
                        entries.append({"id": runtime_identity(str(file_path), ext), "name": file_path.name, "path": str(file_path.resolve()), "format": ext.lstrip("."), "kind": kind, "size": size, "runtimeKind": runtime_kind, "compatibility": compat, "context": self._read_context_metadata(base_path), "root": str(root)})
                        seen.add(key)
                    except OSError: pass
            if scanned > max_files: break
        runtime_cache = self.runtime_summaries()
        metadata_cache: dict[str, dict[str, Any]] = {}
        for entry in entries:
            folder = pathlib.Path(entry["path"]) if entry.get("format") == "safetensors" else pathlib.Path(entry["path"]).parent
            if entry.get("format") == "safetensors" and folder.is_file(): folder = folder.parent
            folder_key = os.path.normcase(str(folder.resolve()))
            if folder_key not in metadata_cache:
                metadata_cache[folder_key] = self._local_model_metadata(folder)
            entry["modelInfo"] = metadata_cache[folder_key]
            entry["analysis"] = self._local_compatibility(entry.get("format", ""), int(entry.get("size") or 0), runtime_cache, entry.get("runtimeKind", ""))
            entry["compatibility"] = entry["analysis"]["status"]
            if entry.get("format") == "gguf":
                entry["quantization"] = self._hf_quant_label(entry.get("name", ""))
        entries.sort(key=lambda x: (x["format"], x["name"].lower()))
        self.state["libraryCache"] = entries
        self.state["libraryScannedAt"] = now_stamp()
        self.state["libraryScanCount"] = scanned
        self._save_state()
        return {"roots": roots, "models": entries, "count": len(entries), "filesScanned": scanned, "truncated": scanned > max_files, "scannedAt": self.state["libraryScannedAt"]}

    def _read_context_metadata(self, folder: pathlib.Path) -> dict[str, Any]:
        keys = {"max_position_embeddings", "model_max_length", "max_sequence_length", "max_seq_len", "context_length", "n_ctx", "max_context", "max_ctx", "max_model_len"}
        for name in ("config.json", "model_config.json", "params.json", "metadata.json"):
            p = folder / name
            if not p.is_file(): continue
            data = read_json(p, None)
            if not isinstance(data, dict): continue
            stack = [data]
            while stack:
                obj = stack.pop()
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k.lower() in keys:
                            try:
                                raw_n = float(v)
                                n = int(raw_n)
                            except (TypeError, ValueError, OverflowError):
                                n = 0
                            if 2048 <= n <= 2097152: return {"max": n, "source": str(p)}
                        elif isinstance(v, (dict, list)): stack.append(v)
                elif isinstance(obj, list): stack.extend(obj)
        return {"max": None, "source": "No local context metadata found"}

    def import_library_model(self, item_id: str) -> dict[str, Any]:
        item = next((x for x in self.state.get("libraryCache", []) if x.get("id") == item_id), None)
        if not item: raise ValueError("Model library entry not found; rescan the configured roots")
        if item.get("format") not in {"strata", "basalt"} and item.get("runtimeKind") != "magnitude":
            raise ValueError("This indexed file requires a compatible runtime or conversion")
        path = pathlib.Path(item["path"]).resolve()
        result = self.scan_model_folder(str(path.parent), None)
        profile = result["profile"]
        profile["Model"] = str(path)
        profile["Name"] = path.stem
        profile["RuntimeKind"] = item["runtimeKind"]
        profile["ModelFormat"] = item["format"]
        profile["RuntimeId"] = self._first_runtime_id(item["runtimeKind"])
        # Re-resolve context from this exact model's repository directory. A sibling
        # .strata model must not donate its context metadata to a selected .basalt pack.
        if item["format"] == "basalt":
            detected = self._read_context_metadata(path.parent)
            if not detected.get("max"):
                detected = {"max": 8192, "source": "Conservative Basalt initial context; no local model metadata detected"}
            profile["ContextMax"] = detected["max"]
            profile["ContextSource"] = detected["source"]
            profile["Context"] = min(safe_int(profile.get("Context"), 8192, 2048, 2097152), detected["max"])
            profile["Ple"] = profile["Mtp"] = profile["Vision"] = profile["Loop"] = None
        elif profile["RuntimeKind"] == "strata-nemochonk":
            profile.update({"ContextMax": 1048576, "Context": 32768, "ContextSource": "NemoChonk upstream 1M context"})
        elif profile["RuntimeKind"] == "magnitude":
            profile.update({"ContextMax": 32768, "Context": 16384, "ContextSource": "Conservative Magnitude initial context; runtime validates the ceiling"})
        else:
            detected = self.detect_context(path.parent, path)
            profile["ContextMax"] = detected["max"]
            profile["ContextSource"] = detected["source"]
            profile["Context"] = min(safe_int(profile.get("Context"), 131072, 2048, 2097152), detected["max"])
        saved = self.save_profile(profile)
        return {"profile": saved, "state": self.app_state()}

    def scan_model_folder(self, folder: str, existing: dict[str, Any] | None = None) -> dict[str, Any]:
        root = pathlib.Path(folder).expanduser()
        if not root.is_dir(): raise ValueError("Model folder does not exist")
        files: list[pathlib.Path] = []
        for base, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d.lower() not in {".git", "__pycache__", "node_modules", ".venv", "venv"}]
            for name in names:
                if pathlib.Path(name).suffix.lower() in {".strata", ".basalt", ".gguf", ".safetensors"}:
                    files.append(pathlib.Path(base) / name)
        strata = [x for x in files if x.suffix.lower() == ".strata"]
        basalt = [x for x in files if x.suffix.lower() == ".basalt"]
        ggufs = [x for x in files if x.suffix.lower() == ".gguf"]
        model_candidates = [x for x in strata if not re.search(r"(?i)(mtp|vision|loop)", x.name)]
        model_candidates += basalt
        model_candidates += [x for x in ggufs if runtime_for_model(x) == "magnitude"]
        # Prefer the existing profile's main model, then a clearly named balanced
        # pack, then the shortest candidate. Keep Strata and Basalt packs distinct.
        model_candidates.sort(key=lambda x: (
            0 if existing and os.path.normcase(str(x.resolve())) == os.path.normcase(str(existing.get("Model", ""))) else 1,
            0 if "balanced" in x.name.lower() else 1,
            0 if "unbound" in x.name.lower() else 1,
            len(x.name), x.suffix.lower(), x.name.lower()))
        if not model_candidates:
            raise ValueError("No directly launchable .strata or .basalt model found. Raw GGUF and safetensors files can be indexed in the global library but require a compatible import/runtime adapter.")
        model = next((x for x in model_candidates if existing and str(x) == existing.get("Model")), None) or model_candidates[0]
        runtime_kind = runtime_for_model(model)
        detected = self.detect_context(root, model) if runtime_kind == "strata-q4-lite" else self._read_context_metadata(root)
        if is_nemochonk(model):
            detected = {"max": 1048576, "source": "Mistral 5 Nano upstream context ceiling", "detectedModelMax": 1048576, "engineCeiling": 1048576}
        if runtime_kind == "magnitude" and not detected.get("max"):
            detected = {"max": 32768, "source": "Conservative Magnitude start; runtime validates model context"}
        if runtime_kind == "basalt" and not detected.get("max"):
            detected = {"max": 8192, "source": "Conservative Basalt initial context; no local model metadata detected", "detectedModelMax": None, "engineCeiling": None}
        elif runtime_kind == "basalt":
            detected = {"max": detected["max"], "source": detected["source"], "detectedModelMax": detected["max"], "engineCeiling": None}
        mtp = next((x for x in strata if "mtp" in x.name.lower()), None)
        vision = next((x for x in strata if "vision" in x.name.lower()), None)
        loop = next((x for x in files if "loop" in x.name.lower() and x.suffix.lower() in {".strata", ".safetensors"}), None)
        ple = next((x for x in ggufs if "ple" in x.name.lower()), None)
        profile = dict(existing or {})
        profile.setdefault("Id", str(uuid.uuid4()))
        profile["Folder"] = str(root.resolve())
        profile["Name"] = profile.get("Name") or root.name
        profile["Model"] = str(model.resolve())
        profile["RuntimeKind"] = runtime_kind
        profile["RuntimeId"] = profile.get("RuntimeId") or self._first_runtime_id(runtime_kind)
        profile["ModelFormat"] = model.suffix.lower().lstrip(".")
        if runtime_kind in STRATA_KINDS:
            profile["Ple"] = profile.get("Ple") if profile.get("Ple") and pathlib.Path(profile["Ple"]).is_file() else (str(ple.resolve()) if ple else None)
            profile["Mtp"] = profile.get("Mtp") if profile.get("Mtp") and pathlib.Path(profile["Mtp"]).is_file() else (str(mtp.resolve()) if mtp else None)
            profile["Vision"] = profile.get("Vision") if profile.get("Vision") and pathlib.Path(profile["Vision"]).is_file() else (str(vision.resolve()) if vision else None)
            profile["Loop"] = profile.get("Loop") if profile.get("Loop") and pathlib.Path(profile["Loop"]).is_file() else (str(loop.resolve()) if loop else None)
        else:
            profile["Ple"] = profile["Mtp"] = profile["Vision"] = profile["Loop"] = None
        profile["ContextMax"] = detected["max"]
        profile["ContextSource"] = detected["source"]
        default_context = 32768 if is_nemochonk(model) else min(131072, detected["max"])
        profile["Context"] = min(safe_int(profile.get("Context"), default_context, 2048, 2097152), detected["max"])
        profile["DetectedFiles"] = [{"path": str(x.resolve()), "name": x.name, "type": x.suffix.lower(), "size": x.stat().st_size} for x in files]
        self._normalize_profile(profile)
        return {"profile": profile, "files": profile["DetectedFiles"], "context": detected, "candidateModels": [str(x.resolve()) for x in model_candidates], "ggufs": [str(x.resolve()) for x in ggufs]}

    def detect_context(self, folder: pathlib.Path, model: pathlib.Path) -> dict[str, Any]:
        values: list[tuple[int, str]] = []
        context_keys = {"max_position_embeddings", "model_max_length", "max_sequence_length", "max_seq_len", "context_length", "n_ctx", "max_context", "max_ctx", "max_model_len"}
        for p in folder.rglob("*.json"):
            if p.name.lower() not in {"config.json", "model_config.json", "params.json", "metadata.json"}:
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            stack = [data]
            while stack:
                obj = stack.pop()
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k.lower() in context_keys:
                            try:
                                raw_n = float(v)
                                n = int(raw_n)
                            except (TypeError, ValueError, OverflowError):
                                n = 0
                            if 2048 <= n <= 2097152: values.append((n, str(p)))
                        elif isinstance(v, (dict, list)):
                            stack.append(v)
                elif isinstance(obj, list): stack.extend(obj)
        # Engine metadata is more specific than loosely named config files.
        engine_path = self.state.get("enginePath")
        if engine_path and self.engine_info.get("help") and "--info" in self.engine_info.get("flags", []):
            try:
                cp = subprocess.run([engine_path, "--model", str(model), "--info"], capture_output=True, text=True, timeout=18, errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                info = (cp.stdout or "") + "\n" + (cp.stderr or "")
                for pattern in [r"(?im)\bmax(?:imum)?[ _-]*(?:context|ctx)(?:[ _-]*(?:window|length|capacity))?\s*[:=]\s*([0-9][0-9,]*)", r"(?im)\bcontext[ _-]*(?:window|length|capacity)\s*[:=]\s*([0-9][0-9,]*)"]:
                    m = re.search(pattern, info)
                    if m:
                        n = safe_int(m.group(1).replace(",", ""), 0, 2048, 2097152)
                        if n >= 2048: values.insert(0, (n, "Q4-Lite engine --info")); break
            except Exception:
                pass
        if values:
            model_max, source = values[0]
            cap = min(model_max, Q4_STRATA_FAMILY_CEILING)
            why = f"{source}; capped by Q4-Lite engine family ceiling" if model_max > cap else source
            return {"max": cap, "source": why, "detectedModelMax": model_max, "engineCeiling": Q4_STRATA_FAMILY_CEILING}
        return {"max": Q4_STRATA_FAMILY_CEILING, "source": "Q4-Lite .strata family ceiling fallback (individual metadata not found)", "detectedModelMax": None, "engineCeiling": Q4_STRATA_FAMILY_CEILING}

    def _preset(self, p: dict[str, Any]) -> dict[str, Any]:
        mode = p.get("ResourceMode", "balanced")
        if mode in RESOURCE_PRESETS: return dict(RESOURCE_PRESETS[mode])
        return {"name": "Custom", "cpu": safe_int(p.get("CustomCpu"), 80, 1, 98), "gpu": safe_int(p.get("CustomGpu"), 80, 1, 98), "ram": safe_int(p.get("CustomRam"), 70, 10, 98), "vramReserve": safe_int(p.get("CustomVramReserve"), 20, 0, 90)}

    def _profile_gpu_index(self, p: dict[str, Any]) -> int:
        raw = p.get("BasaltGpu") if p.get("RuntimeKind") == "basalt" else p.get("GpuIndex")
        return safe_int(str(raw or "0").split(",")[0], 0, 0, 64)

    def _limits_for(self, p: dict[str, Any]) -> dict[str, Any]:
        """The limits this profile's launch asks for, from its preset and this machine's memory."""
        gpu = next((g for g in self.hardware().get("gpus", []) if g["index"] == self._profile_gpu_index(p)), None)
        return derive_limits(self._preset(p), self._ram_total() / 2**30, gpu["memoryTotalMiB"] if gpu else 0, p, MIN_STRATA_RAM_KEEP_GIB)

    def _refresh_caps(self) -> None:
        """Rebuild the per-limit report (what was asked, what is in force) for the running server."""
        data = self.server_data
        if data and data.get("limits"):
            current = self._limits_for(data["profileSnapshot"])
            if data.get("trialCpuCap") is not None:
                current["cpuCap"] = data["trialCpuCap"]
            data["caps"] = caps_rows(current, data["limits"], data["runtimeKind"], is_elevated(),
                                     data.get("jobMessage", ""), data.get("gpuMessage", ""))

    def hardware(self, force: bool = False) -> dict[str, Any]:
        # nvidia-smi is a subprocess; avoid running it multiple times per UI poll.
        with self._hardware_cache_lock:
            if not force and self._hardware_cache is not None and time.time() - self._hardware_cache_at < 5:
                return json.loads(json.dumps(self._hardware_cache))
        out = {"os": platform.platform(), "cpuCount": os.cpu_count() or 0, "ramTotal": 0, "ramAvailable": 0, "ramUsedPct": None, "gpus": []}
        if os.name == "nt":
            try:
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
                mem = MEMORYSTATUSEX(); mem.dwLength = ctypes.sizeof(mem)
                ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(mem))
                out.update({"ramTotal": mem.ullTotalPhys, "ramAvailable": mem.ullAvailPhys, "ramUsedPct": mem.dwMemoryLoad})
            except Exception: pass
        nvsmi = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
        if not nvsmi:
            candidate = pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "NVIDIA Corporation/NVSMI/nvidia-smi.exe"
            if candidate.is_file(): nvsmi = str(candidate)
        if nvsmi:
            query = [nvsmi, "--query-gpu=index,name,memory.total,memory.used,utilization.gpu,power.draw,power.limit,power.default_limit,power.min_limit,power.max_limit", "--format=csv,noheader,nounits"]
            try:
                cp = subprocess.run(query, capture_output=True, text=True, timeout=4, errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                for line in cp.stdout.splitlines():
                    parts = [x.strip() for x in line.split(",")]
                    if len(parts) >= 10:
                        def num(v):
                            try: return float(v)
                            except Exception: return 0.0
                        out["gpus"].append({"index": safe_int(parts[0]), "name": parts[1], "memoryTotalMiB": num(parts[2]), "memoryUsedMiB": num(parts[3]), "util": num(parts[4]), "powerDrawW": num(parts[5]), "powerLimitW": num(parts[6]), "powerDefaultW": num(parts[7]), "powerMinW": num(parts[8]), "powerMaxW": num(parts[9])})
            except Exception: pass
        with self._hardware_cache_lock:
            self._hardware_cache = json.loads(json.dumps(out))
            self._hardware_cache_at = time.time()
        return out

    def _nvidia_smi(self) -> str | None:
        p = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
        if p: return p
        c = pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "NVIDIA Corporation/NVSMI/nvidia-smi.exe"
        return str(c) if c.is_file() else None

    def _set_power_limit(self, gpu_index: int, watts: int) -> tuple[bool, str]:
        """The one place that runs `nvidia-smi -pl`. Returns (ok, nvidia-smi's own text on failure)."""
        tool = self._nvidia_smi()
        if not tool: return False, "nvidia-smi unavailable"
        try:
            cp = subprocess.run([tool, "-i", str(gpu_index), "-pl", str(watts)], capture_output=True, text=True, timeout=8, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        return cp.returncode == 0, "" if cp.returncode == 0 else (cp.stderr or cp.stdout or "nvidia-smi rejected the setting").strip()

    def _apply_gpu_cap(self, gpu_index: int, percent: int) -> tuple[bool, str]:
        gpu = next((g for g in self.hardware()["gpus"] if g["index"] == gpu_index), None)
        if not gpu or not gpu["powerDefaultW"] or not gpu["powerMinW"]: return False, "Selected GPU does not expose adjustable power limits"
        target = round(gpu["powerDefaultW"] * percent / 100)
        target = max(round(gpu["powerMinW"]), min(round(gpu["powerMaxW"] or target), target))
        ok, text = self._set_power_limit(gpu_index, target)
        return ok, f"GPU {gpu_index} power limit {target} W ({percent}% of default)" if ok else text

    def _save_gpu_restore(self, gpu: dict[str, Any]) -> None:
        record = {"index": gpu["index"], "watts": round(gpu["powerLimitW"]), "savedAt": now_stamp()}
        write_json_atomic(self.root / "gpu-power-restore.json", record)
        self.gpu_restore = record

    def restore_stale_gpu_power(self) -> str:
        """At start-up: put back a power limit that a previous run capped and never restored."""
        return self._restore_gpu_power()

    def detect_integrations(self) -> dict[str, Any]:
        home = pathlib.Path.home()
        # OMP (oh-my-pi): prefer OMP's own resolver when available.
        omp_cmd = shutil.which("omp") or shutil.which("omp.exe")
        omp_dir = None
        if omp_cmd:
            try:
                cp = self._run_cli([omp_cmd, "config", "path"], 8)
                if cp.get("ok"):
                    for line in cp.get("stdout", "").splitlines():
                        text = line.strip().strip('"')
                        candidate = pathlib.Path(text) if text else None
                        if candidate and candidate.is_absolute() and candidate.is_dir(): omp_dir = candidate; break
            except Exception: pass
        if not omp_dir:
            explicit = os.environ.get("PI_CODING_AGENT_DIR")
            if explicit: omp_dir = pathlib.Path(explicit)
            else:
                config_root = pathlib.Path(os.environ.get("PI_CONFIG_DIR") or (home / ".omp"))
                if not config_root.is_absolute(): config_root = home / config_root
                profile = os.environ.get("OMP_PROFILE") or os.environ.get("PI_PROFILE") or "default"
                omp_dir = config_root / "profiles" / profile / "agent" if profile != "default" else config_root / "agent"
        omp_file = next((p for p in [omp_dir / "models.yml", omp_dir / "models.yaml"] if p.is_file()), omp_dir / "models.yml")
        legacy_json = omp_dir / "models.json"
        omp_detected = bool(omp_cmd or omp_dir.exists() or legacy_json.exists())
        self.omp_info = {"detected": omp_detected, "cli": omp_cmd or "", "agentDir": str(omp_dir), "configFile": str(omp_file), "legacyJson": str(legacy_json) if legacy_json.is_file() else "", "status": "Detected" if omp_detected else "Not found"}

        # OpenCode's documented per-user Windows path is ~/.config/opencode.
        # Retain APPDATA candidates for installations created by older builds.
        opencode_cmd = shutil.which("opencode") or shutil.which("opencode.exe")
        opencode_candidates = [home / ".config/opencode/opencode.json", home / ".config/opencode/opencode.jsonc",
            pathlib.Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / "opencode/opencode.json",
            pathlib.Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / "opencode/opencode.jsonc"]
        opencode_file = next((p for p in opencode_candidates if p.is_file()), opencode_candidates[0])
        opencode_detected = bool(opencode_cmd or any(p.parent.exists() for p in opencode_candidates))
        self.opencode_info = {"detected": opencode_detected, "cli": opencode_cmd or "", "configFile": str(opencode_file), "status": "Detected" if opencode_detected else "Not found", "format": opencode_file.suffix}

        claude_cmd = shutil.which("claude") or shutil.which("claude.exe")
        claude_dir = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude"))
        claude_file = claude_dir / "settings.json"
        claude_detected = bool(claude_cmd or claude_dir.exists())
        self.claude_info = {"detected": claude_detected, "cli": claude_cmd or "", "configFile": str(claude_file), "status": "Detected" if claude_detected else "Not found", "directCompatible": False, "reason": "Claude Code uses the Anthropic Messages API; the manager's router is OpenAI-compatible. A separate Anthropic-compatible bridge is required."}

        continue_cmd = shutil.which("cn") or shutil.which("cn.exe") or shutil.which("continue") or shutil.which("continue.exe")
        continue_dir = home / ".continue"
        continue_candidates = [continue_dir / "config.yaml", continue_dir / "config.yml", continue_dir / "config.json"]
        continue_file = next((p for p in continue_candidates if p.is_file()), continue_candidates[0])
        continue_detected = bool(continue_cmd or continue_dir.exists())
        self.continue_info = {"detected": continue_detected, "cli": continue_cmd or "", "configFile": str(continue_file), "status": "Detected" if continue_detected else "Not found", "format": continue_file.suffix}

        aider_cmd = shutil.which("aider") or shutil.which("aider.exe")
        aider_candidates = [home / ".aider.conf.yml", home / ".aider.conf.yaml"]
        aider_file = next((p for p in aider_candidates if p.is_file()), aider_candidates[0])
        aider_detected = bool(aider_cmd or any(p.exists() for p in aider_candidates))
        self.aider_info = {"detected": aider_detected, "cli": aider_cmd or "", "configFile": str(aider_file), "status": "Detected" if aider_detected else "Not found"}
        return self.integrations_status()

    def integrations_status(self) -> dict[str, Any]:
        return {"omp": self.omp_info, "opencode": self.opencode_info, "claude": self.claude_info, "continue": self.continue_info, "aider": self.aider_info, "backups": self.list_backups()[:12]}

    def list_backups(self) -> list[dict[str, Any]]:
        found = []
        for p in self.backup_root.glob("*/*"):
            try:
                info = p.stat()  # one stat per file; a file may vanish between glob and stat
            except OSError:
                continue
            if p.name.lower() != "manifest.json" and p.is_file():
                found.append((info.st_mtime, p, info.st_size))
        found.sort(key=lambda item: item[0], reverse=True)
        return [{"path": str(p), "name": p.name, "size": size, "time": _dt.datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")}
                for mtime, p, size in found[:BACKUP_LIST_LIMIT]]

    def backup_file(self, path: pathlib.Path, integration: str) -> pathlib.Path | None:
        if not path.exists(): return None
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dest_dir = self.backup_root / f"{stamp}-{integration}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(str(path).encode("utf-8", "replace")).hexdigest()[:10]
        dest = dest_dir / f"{digest}-{path.name}"
        shutil.copy2(path, dest)
        meta = {"source": str(path), "backup": str(dest), "integration": integration, "time": now_stamp()}
        write_json_atomic(dest_dir / "manifest.json", meta)
        self._log(f"Backed up {path} to {dest}")
        return dest

    def _transactional_write(self, path: pathlib.Path, content: str, integration: str, validator) -> dict[str, Any]:
        with self._integration_lock:  # two clicks must not interleave a read-modify-write of one config file
            backup = self.backup_file(path, integration) if path.exists() else None
            original = path.read_bytes() if path.exists() else None
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.strata-tmp")
            try:
                temp.write_text(content, encoding="utf-8")
                validator(temp.read_text(encoding="utf-8"))
                os.replace(temp, path)
                validator(path.read_text(encoding="utf-8"))
                return {"ok": True, "backup": str(backup) if backup else "", "created": original is None, "path": str(path)}
            except Exception as exc:
                temp.unlink(missing_ok=True)
                self._restore_original(path, original, exc)
                raise

    def _restore_original(self, path: pathlib.Path, original: bytes | None, cause: Exception) -> None:
        """Put the user's file back. A failure here is logged, never allowed to hide the first error."""
        try:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(original)
        except OSError as exc:
            self._log(f"Could not restore {path} after '{cause}': {exc}. The backup in {self.backup_root} has the original.", "ERROR")

    def _omp_block(self, base_url: str, model_id: str, display_name: str, context: int, max_tokens: int) -> str:
        def y(v: str) -> str: return "'" + v.replace("'", "''") + "'"
        return "\n".join([
            "  # BEGIN managed by Strata Q4-Lite GUI",
            "  strata-unbound:",
            f"    baseUrl: {y(base_url)}",
            "    api: openai-completions",
            "    auth: none",
            "    models:",
            f"      - id: {y(model_id)}",
            f"        name: {y(display_name)}",
            f"        contextWindow: {context}",
            f"        maxTokens: {max_tokens}",
            "        input: [text]",
            "        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }",
            "  # END managed by Strata Q4-Lite GUI",
        ])

    def _patch_omp_yaml(self, content: str, block: str) -> str:
        begin = "  # BEGIN managed by Strata Q4-Lite GUI"
        end = "  # END managed by Strata Q4-Lite GUI"
        lines = content.splitlines()
        # Remove our previously managed block only.
        if begin in lines:
            s = lines.index(begin)
            try: e = lines.index(end, s)
            except ValueError: raise ValueError("Strata-managed OMP block has no matching end marker; refusing to edit")
            del lines[s:e+1]
        if any(re.match(r"^\s{2,}strata-unbound\s*:", line) for line in lines):
            raise ValueError("OMP already has a user-owned strata-unbound provider. It was not overwritten.")
        provider_lines = [i for i, line in enumerate(lines) if re.match(r"^providers\s*:\s*$", line)]
        inline = [line for line in lines if re.match(r"^providers\s*:\s*\S+", line)]
        if inline: raise ValueError("OMP providers uses inline/scalar YAML; safe automatic insertion is unavailable")
        if len(provider_lines) > 1: raise ValueError("Multiple top-level providers maps; refusing an ambiguous change")
        if not provider_lines:
            if lines and any(x.strip() for x in lines): lines.append("")
            lines.extend(["providers:", block])
        else:
            idx = provider_lines[0]
            # Insert before the next non-comment, non-empty root-level line.
            insert_at = len(lines)
            for i in range(idx + 1, len(lines)):
                line = lines[i]
                if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
                    insert_at = i
                    break
            lines.insert(insert_at, block)
        return "\n".join(lines).rstrip() + "\n"

    def test_api(self, base_url: str, model_id: str | None = None, chat: bool = False) -> dict[str, Any]:
        base = base_url.rstrip("/")
        result: dict[str, Any] = {"ok": False, "models": [], "modelId": model_id or "", "message": ""}
        try:
            req = urllib.request.Request(base + "/models", headers={"Accept": "application/json"})
            with LOCAL_OPENER.open(req, timeout=4) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
            models = payload.get("data", payload.get("models", [])) if isinstance(payload, dict) else []
            ids = [str(x.get("id")) for x in models if isinstance(x, dict) and x.get("id")]
            result["models"] = ids
            if not ids: raise RuntimeError("The server responded, but /models returned no model IDs")
            chosen = model_id or ids[0]
            if chosen not in ids:
                raise RuntimeError(f"Configured model ID '{chosen}' is not in /models: {', '.join(ids)}")
            result["modelId"] = chosen
            entry = next(x for x in models if isinstance(x, dict) and str(x.get("id")) == chosen)
            architecture = entry.get("architecture")
            modalities = architecture.get("input_modalities") if isinstance(architecture, dict) else None
            result["vision"] = isinstance(modalities, list) and "image" in modalities
            result["ok"] = True
            result["message"] = f"GET {base}/models succeeded; model '{chosen}' is advertised"
            if chat:
                body = json.dumps({"model": chosen, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 2, "stream": False}).encode("utf-8")
                req = urllib.request.Request(base + "/chat/completions", data=body, headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
                # A first request can include engine warm-up on large models; 25 s was too short.
                with LOCAL_OPENER.open(req, timeout=CHAT_TEST_TIMEOUT_SECONDS) as response:
                    completion = json.loads(response.read().decode("utf-8", "replace"))
                if not isinstance(completion, dict) or not completion.get("choices"):
                    raise RuntimeError("Chat Completions returned no choices")
                result["message"] += " · Chat Completions request succeeded"
                result["chatOk"] = True
            return result
        except Exception as exc:
            result["ok"] = False
            result["message"] = str(exc)
            return result

    def active_runtime_profile(self) -> dict[str, Any] | None:
        if self.proc and self.proc.poll() is None and self.server_data:
            snap = self.server_data.get("profileSnapshot")
            if isinstance(snap, dict):
                return json.loads(json.dumps(snap))
        return self.profile()

    def _rollback_transaction(self, path: pathlib.Path, tx: dict[str, Any]) -> None:
        backup = tx.get("backup")
        if backup and pathlib.Path(backup).is_file():
            shutil.copy2(backup, path)
        elif tx.get("created"):
            path.unlink(missing_ok=True)

    def _run_cli(self, command: list[str], timeout: int = 60) -> dict[str, Any]:
        run_command: Any = command
        # npm/pnpm CLIs on Windows are commonly exposed as .cmd shims, which only cmd.exe can run.
        # An argument such as a model name comes from the engine, so cmd.exe must never see a metacharacter.
        if os.name == "nt" and pathlib.Path(command[0]).suffix.lower() in (".cmd", ".bat"):
            if any(CMD_UNSAFE.search(part) for part in command):
                return {"ok": False, "returncode": None, "stdout": "", "stderr": "Refused: an argument contains characters that cmd.exe would interpret (& | < > ^ % \" !)"}
            # /s makes cmd strip exactly the outer quotes, so a shim path containing spaces survives.
            run_command = f'{os.environ.get("COMSPEC", "cmd.exe")} /d /s /c "{subprocess.list2cmdline(command)}"'
        try:
            proc = subprocess.Popen(run_command, cwd=str(pathlib.Path.home()), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc.pid)  # otherwise communicate() waits for the grandchild that holds the pipes
            out, err = proc.communicate()
            return {"ok": False, "returncode": None, "stdout": (out or "")[-6000:], "stderr": f"Client CLI test timed out after {timeout}s"}
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": (out or "")[-6000:], "stderr": (err or "")[-6000:]}

    def apply_omp(self, profile: dict[str, Any]) -> dict[str, Any]:
        self.detect_integrations()
        info = self.omp_info
        if not info.get("detected"):
            raise ValueError("OMP was not detected. Install OMP or select its active agent directory first.")
        if info.get("legacyJson") and not pathlib.Path(info["configFile"]).exists():
            raise ValueError("OMP has a legacy models.json but no YAML registry. Let OMP perform its documented migration first; the existing JSON was left untouched.")
        base, model_id = self._client_endpoint(profile)
        pre = self.test_api(base, model_id, chat=False)
        if not pre["ok"]:
            raise RuntimeError("API preflight failed: " + pre["message"])
        path = pathlib.Path(info["configFile"])
        old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        block = self._omp_block(base, model_id, profile.get("Name", "Strata Unbound"),
            safe_int(profile.get("Context"), 131072), safe_int(profile.get("MaxOutputTokens"), 32768))
        new = self._patch_omp_yaml(old, block)
        tx = self._transactional_write(path, new, "omp", lambda x: self._validate_omp_block(x))
        cli_result: dict[str, Any] = {"available": bool(info.get("cli")), "ok": None,
            "modelLookup": "OMP CLI not detected; only registry structure and direct API were checked.", "inference": "Not run"}
        selector = f"strata-unbound/{model_id}"
        try:
            if info.get("cli"):
                lookup = self._run_cli([info["cli"], "models", "find", "strata-unbound", "--json"], 25)
                lookup_text = lookup["stdout"] + "\n" + lookup["stderr"]
                lookup_ok = lookup["ok"] and "strata-unbound" in lookup_text and model_id in lookup_text
                cli_result.update({"modelLookupOk": lookup_ok, "modelLookupOutput": lookup_text[-2500:]})
                if not lookup_ok:
                    raise RuntimeError("OMP did not load the managed provider/model. " + lookup_text[-900:])
                # A real one-turn print-mode call verifies that OMP resolves and
                # sends a request through the new provider, not just that YAML parses.
                inference = self._run_cli([info["cli"], "-p", "--model", selector,
                    "--max-time", "45s", "--no-title", "Reply with exactly STRATA_OMP_OK."], 55)
                inference_text = inference["stdout"] + "\n" + inference["stderr"]
                inference_ok = inference["ok"] and "STRATA_OMP_OK" in inference_text.upper()
                cli_result.update({"ok": inference_ok, "inferenceOk": inference_ok,
                    "inferenceOutput": inference_text[-2500:]})
                if not inference_ok:
                    raise RuntimeError("OMP resolved the model but its live inference probe failed. " + inference_text[-1000:])
            api_test = self.test_api(base, model_id, chat=True)
            if not api_test["ok"]:
                raise RuntimeError("Direct API verification failed: " + api_test["message"])
        except Exception as exc:
            self._rollback_transaction(path, tx)
            raise RuntimeError(f"OMP integration was rolled back; the original configuration was restored. {exc}")
        self.state.setdefault("integrations", {})["omp"] = {"path": str(path), "backup": tx.get("backup", ""),
            "modelId": model_id, "selector": selector, "baseUrl": base, "lastApplied": now_stamp(),
            "connectionTest": "OMP CLI inference passed" if cli_result.get("inferenceOk") else "Direct API only; CLI unavailable"}
        self._save_state()
        self._log(f"OMP provider registered and end-to-end tested for model {model_id}")
        message = "OMP provider loaded; model lookup, OMP inference and direct API tests passed" if cli_result.get("inferenceOk") else "OMP config validated and direct API passed; OMP CLI was unavailable for end-to-end testing"
        return {"ok": True, "message": message, "path": str(path), "backup": tx.get("backup", ""),
            "selector": selector, "baseUrl": base, "cli": cli_result, "apiTest": api_test}

    def _validate_omp_block(self, text: str) -> None:
        if "providers:" not in text or "strata-unbound:" not in text or "# BEGIN managed by Strata Q4-Lite GUI" not in text or "# END managed by Strata Q4-Lite GUI" not in text:
            raise ValueError("OMP YAML marker/provider validation failed")

    def _opencode_provider(self, profile: dict[str, Any], base_url: str, model_id: str) -> dict[str, Any]:
        key = re.sub(r"[^a-z0-9_-]+", "-", model_id.lower()).strip("-") or "strata-model"
        input_types = ["text", "image"] if profile.get("Vision") else ["text"]
        return {"name": "Strata Unbound (local)", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": base_url}, "models": {key: {"modelID": model_id,
            "name": profile.get("Name", "Strata Unbound"),
            "limit": {"context": safe_int(profile.get("Context"), 131072), "output": safe_int(profile.get("MaxOutputTokens"), 32768)},
            "capabilities": {"tools": bool(profile.get("ToolsEnabled", True)), "input": input_types, "output": ["text"]}}}}

    def _patch_opencode_jsonc(self, content: str, provider: dict[str, Any]) -> str:
        data = json.loads(jsonc_to_json(content))
        if not isinstance(data, dict): raise ValueError("OpenCode config root must be a JSON object")
        providers = data.get("providers")
        provider_id = "strata-unbound"
        marker_start = "// BEGIN managed by Strata Q4-Lite GUI"
        marker_end = "// END managed by Strata Q4-Lite GUI"
        lines = content.splitlines(keepends=True)
        start_i = next((i for i, line in enumerate(lines) if marker_start in line), None)
        if start_i is not None:
            end_i = next((i for i in range(start_i, len(lines)) if marker_end in lines[i]), None)
            if end_i is None: raise ValueError("OpenCode managed block has no end marker")
            del lines[start_i:end_i + 1]
            content = "".join(lines)
            data = json.loads(jsonc_to_json(content))
            providers = data.get("providers")
        if isinstance(providers, dict) and provider_id in providers:
            raise ValueError("OpenCode already has a user-owned strata-unbound provider. It was not overwritten.")
        provider_text = json.dumps(provider, indent=2, ensure_ascii=False)
        provider_text = provider_text.replace("\n", "\n      ")
        property_text = f"{json.dumps(provider_id)}: {provider_text}"
        rng = find_top_level_object_property(content, "providers")
        if rng:
            _, close_index = rng
            # Insert after the last existing provider. Move trailing whitespace
            # aside so the comma belongs to the previous property (not its own line).
            before_close = content[:close_index]
            significant = before_close.rstrip()
            if isinstance(providers, dict) and providers and not significant.endswith(","):
                significant += ","
            insertion = f"\n    {marker_start}\n    {property_text}\n    {marker_end}\n  "
            content = significant + insertion + content[close_index:]
        else:
            root_open = content.find("{")
            root_close = find_matching_brace(content, root_open)
            if root_open < 0 or root_close < 0:
                raise ValueError("OpenCode configuration root object could not be located")
            root_obj = data
            significant = content[:root_close].rstrip()
            if root_obj and not significant.endswith(","):
                significant += ","
            provider_map = json.dumps({provider_id: provider}, indent=2, ensure_ascii=False)
            provider_map_inner = provider_map[1:-1].strip()
            insertion = f"\n  {marker_start}\n  \"providers\": {{{provider_map_inner}\n  }}\n  {marker_end}\n"
            content = significant + insertion + content[root_close:]
        parsed = json.loads(jsonc_to_json(content))
        if "strata-unbound" not in parsed.get("providers", {}):
            raise ValueError("OpenCode provider insertion validation failed")
        return content

    def apply_opencode(self, profile: dict[str, Any]) -> dict[str, Any]:
        self.detect_integrations()
        base, model_id = self._client_endpoint(profile)
        api_test = self.test_api(base, model_id, chat=False)
        if not api_test["ok"]:
            raise RuntimeError("API preflight failed: " + api_test["message"])
        path = pathlib.Path(self.opencode_info["configFile"])
        old = path.read_text(encoding="utf-8-sig") if path.exists() else "{}\n"
        provider = self._opencode_provider(profile, base, model_id)
        new = self._patch_opencode_jsonc(old, provider)
        tx = self._transactional_write(path, new, "opencode", lambda x: json.loads(jsonc_to_json(x)))
        provider_model = next(iter(provider["models"]))
        selector = f"strata-unbound/{provider_model}"
        cli_result: dict[str, Any] = {"available": bool(self.opencode_info.get("cli")), "ok": None,
            "modelLookup": "OpenCode CLI not detected; config parse and direct API were checked."}
        try:
            if self.opencode_info.get("cli"):
                listed = self._run_cli([self.opencode_info["cli"], "models", "strata-unbound"], 25)
                listing = listed["stdout"] + "\n" + listed["stderr"]
                listed_ok = listed["ok"] and (selector in listing or provider_model in listing or model_id in listing)
                cli_result.update({"modelLookupOk": listed_ok, "modelLookupOutput": listing[-2500:]})
                if not listed_ok:
                    raise RuntimeError("OpenCode did not list the Strata model. " + listing[-900:])
                inference = self._run_cli([self.opencode_info["cli"], "run", "--model", selector,
                    "--format", "json", "Reply with exactly STRATA_OPENCODE_OK."], 70)
                inference_text = inference["stdout"] + "\n" + inference["stderr"]
                inference_ok = inference["ok"] and "STRATA_OPENCODE_OK" in inference_text.upper()
                cli_result.update({"ok": inference_ok, "inferenceOk": inference_ok,
                    "inferenceOutput": inference_text[-2500:]})
                if not inference_ok:
                    raise RuntimeError("OpenCode resolved the model but its live inference probe failed. " + inference_text[-1000:])
            api_test = self.test_api(base, model_id, chat=True)
            if not api_test["ok"]:
                raise RuntimeError("Direct API verification failed: " + api_test["message"])
        except Exception as exc:
            self._rollback_transaction(path, tx)
            raise RuntimeError(f"OpenCode integration was rolled back; the original configuration was restored. {exc}")
        self.state.setdefault("integrations", {})["opencode"] = {"path": str(path), "backup": tx.get("backup", ""),
            "modelId": model_id, "selector": selector, "baseUrl": base, "provider": "strata-unbound", "lastApplied": now_stamp(),
            "connectionTest": "OpenCode CLI inference passed" if cli_result.get("inferenceOk") else "Direct API only; CLI unavailable"}
        self._save_state()
        self._log(f"OpenCode provider registered and tested for model {model_id}")
        message = "OpenCode provider loaded; model lookup, inference and direct API tests passed" if cli_result.get("inferenceOk") else "OpenCode config validated and direct API passed; CLI was unavailable for end-to-end testing"
        return {"ok": True, "message": message, "path": str(path), "backup": tx.get("backup", ""),
            "selector": selector, "baseUrl": base, "apiTest": api_test, "cli": cli_result}

    @staticmethod
    def _yaml_q(value: str) -> str:
        return json.dumps(str(value), ensure_ascii=False)

    def _patch_continue_yaml(self, content: str, model_name: str, model_id: str, base_url: str, context: int, tools: bool, vision: bool) -> str:
        begin = "  # BEGIN Local Inference Manager managed model"
        end = "  # END Local Inference Manager managed model"
        lines = content.splitlines()
        if any(line.strip() == "models: []" for line in lines):
            lines = ["models:" if line.strip() == "models: []" else line for line in lines]
        if begin in lines:
            bi = lines.index(begin)
            try: ei = lines.index(end, bi)
            except ValueError: raise ValueError("Continue managed model block has no end marker; refusing to edit")
            del lines[bi:ei + 1]
        model_headers = [i for i, line in enumerate(lines) if re.match(r"^models\s*:\s*(?:#.*)?$", line)]
        any_model_headers = [line for line in lines if re.match(r"^models\s*:", line)]
        inline_models = [line for line in lines if re.match(r"^models\s*:\s*\[", line)]
        if inline_models: raise ValueError("Continue models uses inline YAML; refusing an unsafe automatic edit")
        if any_model_headers and not model_headers:
            raise ValueError("Continue uses an unsupported models YAML declaration (for example an anchor or inline object); refusing to add a duplicate key")
        if len(model_headers) > 1: raise ValueError("Continue config has multiple top-level models lists; refusing an ambiguous edit")
        if f"model: {self._yaml_q(model_id)}" in content and begin not in content:
            raise ValueError("Continue already has a model with this exact model ID outside the manager-owned block")
        capabilities = (['tool_use'] if tools else []) + (['image_input'] if vision else [])
        capability_yaml = "[" + ", ".join(self._yaml_q(x) for x in capabilities) + "]"
        block = [begin, f"  - name: {self._yaml_q(model_name)}", "    provider: openai", f"    model: {self._yaml_q(model_id)}", f"    apiBase: {self._yaml_q(base_url)}", "    apiKey: lm-manager-local", f"    contextLength: {safe_int(context, 131072, 2048, 2097152)}", f"    capabilities: {capability_yaml}", "    roles:", "      - chat", "      - edit", "      - apply", end]
        if not model_headers:
            if lines and any(x.strip() for x in lines): lines.append("")
            lines.extend(["models:"] + block)
        else:
            idx = model_headers[0]
            insert_at = len(lines)
            for i in range(idx + 1, len(lines)):
                if lines[i].strip() and not lines[i][0].isspace() and not lines[i].lstrip().startswith("#"):
                    insert_at = i
                    break
            # Append to the end of the top-level models list, preserving all other sections.
            lines[insert_at:insert_at] = block
        result = "\n".join(lines).rstrip() + "\n"
        if "models:" not in result or begin not in result or end not in result:
            raise ValueError("Continue YAML managed-block validation failed")
        return result

    def _patch_aider_yaml(self, content: str, model_id: str, base_url: str) -> str:
        begin = "# BEGIN Local Inference Manager"
        end = "# END Local Inference Manager"
        lines = content.splitlines()
        if begin in lines:
            bi = lines.index(begin)
            try: ei = lines.index(end, bi)
            except ValueError: raise ValueError("Aider managed block has no end marker; refusing to edit")
            del lines[bi:ei + 1]
        protected = {"model", "openai-api-base", "openai-api-key"}
        for line in lines:
            m = re.match(r"^([A-Za-z0-9_-]+)\s*:", line)
            if m and m.group(1).lower() in protected:
                raise ValueError(f"Aider already defines user-owned '{m.group(1)}'. The manager will not overwrite it.")
        block = [begin, f"openai-api-base: {self._yaml_q(base_url)}", "openai-api-key: lm-manager-local", f"model: {self._yaml_q('openai/' + model_id)}", end]
        if lines and any(x.strip() for x in lines): lines.append("")
        lines.extend(block)
        result = "\n".join(lines).rstrip() + "\n"
        if begin not in result or end not in result: raise ValueError("Aider managed-block validation failed")
        return result

    def _client_endpoint(self, profile: dict[str, Any]) -> tuple[str, str]:
        server = self.server_status()
        if not server.get("running") or not server.get("ready"):
            raise ValueError("Start the selected model and wait for the API to become ready before configuring clients")
        model_id = str(server.get("modelId") or "")
        port = safe_int(server.get("port"), safe_int(profile.get("EnginePort"), DEFAULT_PORT), 1, 65535)
        if not model_id: raise ValueError("The running server has not advertised its exact model ID")
        direct = str(server.get("baseUrl") or f"http://127.0.0.1:{port}/v1")
        if self.api_router.status().get("running"):
            matching = next((r for r in reversed(self._router_runtime_routes()) if r.get("enabled", True) and r.get("targetModel") == model_id and r.get("baseUrl") == direct), None)
            if matching:
                return self.api_router.status()["baseUrl"], str(matching["alias"])
        return direct, model_id

    def router_test_draft(self, base_url: str, target_model: str) -> dict[str, Any]:
        base = self._validate_router_base(base_url)
        target_model = target_model.strip()
        if not target_model: raise ValueError("Exact backend model ID is required")
        return self.test_api(base, target_model, chat=True)

    def apply_continue(self, profile: dict[str, Any]) -> dict[str, Any]:
        self.detect_integrations()
        if not self.continue_info.get("detected"):
            raise ValueError("Continue was not detected. Install the Continue extension or create ~/.continue first.")
        base, model_id = self._client_endpoint(profile)
        test = self.test_api(base, model_id, chat=True)
        if not test.get("ok"): raise RuntimeError("OpenAI-compatible API test failed: " + test.get("message", "unknown error"))
        path = pathlib.Path(self.continue_info["configFile"])
        if path.suffix.lower() == ".json":
            raise ValueError("Continue only has the legacy config.json. Let Continue migrate it to config.yaml first; the JSON was left untouched.")
        old = path.read_text(encoding="utf-8-sig") if path.exists() else "name: Local Inference Manager\nversion: 1.0.0\nschema: v1\n"
        display = "Local Inference Manager · " + str(profile.get("Name") or model_id)
        new = self._patch_continue_yaml(old, display, model_id, base, safe_int(profile.get("Context"), 131072), bool(profile.get("ToolsEnabled", True)), bool(profile.get("Vision")))
        # Optional PyYAML validation when present; never make it a runtime dependency.
        def validate(text: str) -> None:
            if "# BEGIN Local Inference Manager managed model" not in text or "# END Local Inference Manager managed model" not in text: raise ValueError("Continue managed model markers missing")
            try:
                import yaml  # type: ignore
                parsed = yaml.safe_load(text)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("models"), list): raise ValueError("Continue config must contain a top-level models list")
            except ImportError:
                # Validate the manager's conservative list-item shape without adding a package dependency.
                if not re.search(r"(?m)^models:\s*$", text) or not re.search(r"(?m)^  - name:\s*", text): raise ValueError("Continue YAML structural validation failed")
        tx = self._transactional_write(path, new, "continue", validate)
        self.state.setdefault("integrations", {})["continue"] = {"path": str(path), "backup": tx.get("backup", ""), "modelId": model_id, "baseUrl": base, "lastApplied": now_stamp(), "connectionTest": "Direct OpenAI-compatible chat request passed; Continue CLI not available for native test"}
        self._save_state(); self._log(f"Continue model entry added and API-tested: {model_id}")
        return {"ok": True, "path": str(path), "backup": tx.get("backup", ""), "baseUrl": base, "modelId": model_id, "apiTest": test, "message": "Continue model was added in a backed-up managed block and the target API passed a real chat request. Restart/reload Continue to see it."}

    def apply_aider(self, profile: dict[str, Any]) -> dict[str, Any]:
        self.detect_integrations()
        if not self.aider_info.get("detected"):
            raise ValueError("Aider was not detected. Install Aider or create ~/.aider.conf.yml first.")
        base, model_id = self._client_endpoint(profile)
        test = self.test_api(base, model_id, chat=True)
        if not test.get("ok"): raise RuntimeError("OpenAI-compatible API test failed: " + test.get("message", "unknown error"))
        path = pathlib.Path(self.aider_info["configFile"])
        old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        new = self._patch_aider_yaml(old, model_id, base)
        def validate(text: str) -> None:
            if "# BEGIN Local Inference Manager" not in text or "# END Local Inference Manager" not in text: raise ValueError("Aider managed block validation failed")
        tx = self._transactional_write(path, new, "aider", validate)
        self.state.setdefault("integrations", {})["aider"] = {"path": str(path), "backup": tx.get("backup", ""), "modelId": model_id, "baseUrl": base, "lastApplied": now_stamp(), "connectionTest": "Direct OpenAI-compatible chat request passed"}
        self._save_state(); self._log(f"Aider model entry added and API-tested: {model_id}")
        return {"ok": True, "path": str(path), "backup": tx.get("backup", ""), "baseUrl": base, "modelId": model_id, "apiTest": test, "message": "Aider configuration was added in a backed-up managed block and the target API passed a real chat request."}

    # API Router: stable aliases for one or more local OpenAI-compatible backends.
    def _router_config(self) -> dict[str, Any]:
        cfg = self.state.setdefault("apiRouter", {"port": 8090, "routes": [], "enabled": False})
        if not isinstance(cfg, dict):
            cfg = {"port": 8090, "routes": [], "enabled": False}; self.state["apiRouter"] = cfg
        cfg.setdefault("port", 8090); cfg.setdefault("routes", []); cfg.setdefault("enabled", False)
        return cfg

    def _router_routes(self) -> list[dict[str, Any]]:
        routes = self._router_config().get("routes", [])
        return [r for r in routes if isinstance(r, dict)]

    def _router_runtime_routes(self) -> list[dict[str, Any]]:
        routes = self._router_routes()
        data = self.server_data or {}
        if self._router_config().get("stableAlias") and data.get("ready") and not data.get("paused") and self.proc and self.proc.poll() is None and not any(r.get("alias") == "lim-active" for r in routes):
            return [*routes, {"id": "managed-active", "alias": "lim-active", "name": "Current managed model",
                              "enabled": True, "baseUrl": f"http://127.0.0.1:{data['port']}{data.get('apiPath', '/v1')}",
                              "targetModel": data["modelId"], "profileId": data.get("profileId", ""), "apiKey": ""}]
        return routes

    def enable_stable_endpoint(self) -> dict[str, Any]:
        if any(route.get("alias") == "lim-active" for route in self._router_routes()):
            raise ValueError("A user-configured lim-active alias already exists. Rename it before enabling the managed alias.")
        cfg = self._router_config()
        previous = cfg.get("stableAlias", False)
        cfg["stableAlias"] = True
        try:
            if not self.api_router.status().get("running"):
                self.router_start()
        except Exception:
            cfg["stableAlias"] = previous
            raise
        self._save_state()
        return self.router_status()

    def router_status(self) -> dict[str, Any]:
        status = self.api_router.status()
        cfg = self._router_config()
        safe_routes = [{k: v for k, v in r.items() if k not in {"apiKey", "token", "secret"}} for r in self._router_routes()]
        return {**status, "configuredPort": safe_int(cfg.get("port"), 8090, 1, 65535), "routes": safe_routes, "routeCount": len(safe_routes),
                "stableAlias": "lim-active" if cfg.get("stableAlias") else "", "stableAvailable": any(r.get("id") == "managed-active" for r in self._router_runtime_routes())}

    @staticmethod
    def _validate_router_base(base_url: str) -> str:
        parsed = urllib.parse.urlsplit(base_url.strip())
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("API Router backends must be local loopback HTTP endpoints (127.0.0.1/localhost).")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Backend URL must not contain credentials, query strings or fragments")
        path = parsed.path.rstrip("/")
        if not path.endswith("/v1"):
            raise ValueError("Backend URL must end in /v1")
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    def router_add_route(self, alias: str, name: str, base_url: str, target_model: str, api_key: str = "", profile_id: str = "") -> dict[str, Any]:
        alias = re.sub(r"[^a-z0-9._-]+", "-", alias.strip().lower()).strip("-._")
        if not alias or len(alias) > 64: raise ValueError("Alias must be 1–64 characters using letters, numbers, dot, underscore or hyphen")
        target_model = target_model.strip()
        if not target_model: raise ValueError("Backend model ID is required")
        base_url = self._validate_router_base(base_url)
        router_port = self.api_router.status().get("port") or self._router_config().get("port")
        if urllib.parse.urlsplit(base_url).port == router_port:
            raise ValueError("A route cannot point at the API Router's own port; that would proxy requests to itself")
        cfg = self._router_config()
        if alias == "lim-active" and cfg.get("stableAlias"):
            raise ValueError("lim-active is reserved for the managed stable endpoint")
        routes = self._router_routes()
        existing = next((r for r in routes if r.get("alias") == alias), None)
        if api_key.strip():
            raise ValueError("Backend API-key storage is not enabled in v5.4. Do not paste credentials into the manager state file; use a keyless local backend for now.")
        route = {"id": existing.get("id") if existing else str(uuid.uuid4()), "alias": alias, "name": name.strip() or alias,
                 "baseUrl": base_url, "targetModel": target_model,
                 "profileId": profile_id, "enabled": True, "updatedAt": now_stamp()}
        if existing:
            routes[routes.index(existing)] = route
        else:
            routes.append(route)
        cfg["routes"] = routes; self._save_state()
        self._log(f"API Router alias '{alias}' configured for backend model '{target_model}' at {base_url}")
        return route

    def router_add_active_model(self, alias: str = "") -> dict[str, Any]:
        profile = self.active_runtime_profile()
        if not profile: raise ValueError("Select a model profile first")
        server = self.server_status()
        if not server.get("running") or not server.get("ready"):
            raise ValueError("Start the selected model and wait for the API to become ready before adding it to the router")
        # The route must point at the engine itself. _client_endpoint may answer with the router's own URL, which would loop.
        model_id = str(server.get("modelId") or "")
        base = str(server.get("baseUrl") or f"http://127.0.0.1:{safe_int(server.get('port'), DEFAULT_PORT, 1, 65535)}/v1")
        if not model_id: raise ValueError("The running server has not advertised its exact model ID")
        default_alias = re.sub(r"[^a-z0-9._-]+", "-", (profile.get("Name") or model_id).lower()).strip("-._")[:60] or "local-model"
        return self.router_add_route(alias or default_alias, str(profile.get("Name") or model_id), base, model_id, "", str(profile.get("Id") or ""))

    def router_remove_route(self, route_id: str) -> dict[str, Any]:
        cfg = self._router_config(); before = len(cfg.get("routes", []))
        cfg["routes"] = [r for r in cfg.get("routes", []) if r.get("id") != route_id]
        if len(cfg["routes"]) == before: raise ValueError("Router route not found")
        self._save_state(); return self.router_status()

    def router_test_route(self, route_id: str, chat: bool = True) -> dict[str, Any]:
        route = next((r for r in self._router_routes() if r.get("id") == route_id), None)
        if not route: raise ValueError("Router route not found")
        if self.api_router.status().get("running"):
            result = self.test_api(self.api_router.status()["baseUrl"], route["alias"], chat=chat)
            result["routeAlias"] = route["alias"]
            result["backendModelId"] = route["targetModel"]
            if result.get("ok"):
                result["message"] = "Router alias and proxied backend passed " + ("model-list and chat-completion tests" if chat else "model-list test")
            return result
        result = self.test_api(route["baseUrl"], route["targetModel"], chat=chat)
        result["message"] = "Router is stopped; direct backend " + result.get("message", "test completed")
        return result

    def router_start(self, port: int | None = None) -> dict[str, Any]:
        cfg = self._router_config(); chosen = safe_int(port if port is not None else cfg.get("port"), 8090, 1024, 65535)
        if not self._router_routes() and not cfg.get("stableAlias"):
            raise ValueError("Add at least one backend route before starting the API Router")
        self.api_router.start(chosen)
        cfg["port"] = chosen; cfg["enabled"] = True; self._save_state()
        return self.router_status()

    def router_stop(self) -> dict[str, Any]:
        self.api_router.stop()
        cfg = self._router_config(); cfg["enabled"] = False; self._save_state()
        return self.router_status()

    def test_client_connection(self, client: str) -> dict[str, Any]:
        server = self.server_status()
        if not server.get("running") or not server.get("ready"):
            raise ValueError("Start Strata and wait until the API is ready before testing a client")
        profile = self.active_runtime_profile()
        model_id = str(server.get("modelId") or "")
        if not profile or not model_id:
            raise ValueError("The running server has not advertised a model ID")
        client_base, client_model_id = self._client_endpoint(profile)
        model_id = client_model_id
        if client_base != server.get("baseUrl"):
            server = {**server, "baseUrl": client_base}
        if client == "omp":
            self.detect_integrations()
            cli = self.omp_info.get("cli")
            if not cli: raise ValueError("OMP CLI was not detected; config/API validation is available during provider installation only")
            lookup = self._run_cli([cli, "models", "find", "strata-unbound", "--json"], 25)
            raw = lookup["stdout"] + "\n" + lookup["stderr"]
            if not lookup["ok"] or model_id not in raw:
                raise RuntimeError("OMP did not resolve the registered model: " + raw[-1000:])
            selector = f"strata-unbound/{model_id}"
            run = self._run_cli([cli, "-p", "--model", selector, "--max-time", "45s", "--no-title", "Reply with exactly STRATA_OMP_OK."], 55)
            output = run["stdout"] + "\n" + run["stderr"]
            if not run["ok"] or "STRATA_OMP_OK" not in output.upper():
                raise RuntimeError("OMP model selection worked, but its real inference request failed: " + output[-1200:])
            return {"ok": True, "selector": selector, "message": "OMP model discovery and print-mode inference succeeded", "output": output[-1200:]}
        if client == "opencode":
            self.detect_integrations()
            cli = self.opencode_info.get("cli")
            if not cli: raise ValueError("OpenCode CLI was not detected; the config can still be validated through Add to OpenCode")
            provider = self._opencode_provider(profile, server["baseUrl"], model_id)
            model_key = next(iter(provider["models"]))
            selector = f"strata-unbound/{model_key}"
            lookup = self._run_cli([cli, "models", "strata-unbound"], 25)
            raw = lookup["stdout"] + "\n" + lookup["stderr"]
            if not lookup["ok"] or (model_id not in raw and model_key not in raw):
                raise RuntimeError("OpenCode did not resolve the registered model: " + raw[-1000:])
            run = self._run_cli([cli, "run", "--model", selector, "--format", "json", "Reply with exactly STRATA_OPENCODE_OK."], 70)
            output = run["stdout"] + "\n" + run["stderr"]
            if not run["ok"] or "STRATA_OPENCODE_OK" not in output.upper():
                raise RuntimeError("OpenCode model selection worked, but its inference request failed: " + output[-1200:])
            return {"ok": True, "selector": selector, "message": "OpenCode model discovery and non-interactive inference succeeded", "output": output[-1200:]}
        if client in ("continue", "aider"):
            base, model_id = self._client_endpoint(profile)
            test = self.test_api(base, model_id, chat=True)
            if not test.get("ok"): raise RuntimeError(test.get("message", "OpenAI-compatible endpoint test failed"))
            return {"ok": True, "message": f"{client.title()} target endpoint passed a real OpenAI-compatible chat request. This is an API test, not an in-client UI test.", "apiTest": test}
        raise ValueError("Unsupported client test")

    def apply_claude_bridge(self, profile: dict[str, Any], bridge_url: str, token: str = "") -> dict[str, Any]:
        self.detect_integrations()
        if not bridge_url.startswith(("http://", "https://")):
            raise ValueError("Enter a full http:// or https:// Anthropic-compatible bridge URL")
        parsed_bridge = urllib.parse.urlsplit(bridge_url)
        runtime_port = safe_int((self.server_data or {}).get("port"), 0)
        is_loopback = (parsed_bridge.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}
        bridge_port = parsed_bridge.port or (443 if parsed_bridge.scheme == "https" else 80)
        bridge_path = parsed_bridge.path.rstrip("/")
        # Reject the active Strata listener regardless of whether the user enters
        # its root URL, /v1, or a nested OpenAI endpoint path.
        if is_loopback and runtime_port and bridge_port == runtime_port and (bridge_path in {"", "/v1"} or bridge_path.startswith("/v1/")):
            raise ValueError("This is Strata's own OpenAI-compatible endpoint, not an Anthropic Messages endpoint. Use a separate Anthropic-compatible bridge.")
        if not self.claude_info.get("detected"):
            raise ValueError("Claude Code was not detected. Install it first so its settings folder exists.")
        if parsed_bridge.username or parsed_bridge.password:
            raise ValueError("Put credentials in the token field, not in the bridge URL")
        model_id = str((self.server_data or {}).get("modelId") or "")
        if not model_id:
            raise ValueError("Start the model and wait for the API to become ready; Claude Code needs its exact model ID")
        path = pathlib.Path(self.claude_info["configFile"])
        # A settings.json that does not parse is reported, never replaced by an empty object.
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(data, dict): raise ValueError("Claude Code settings.json must contain a JSON object")
        env = data.setdefault("env", {})
        if not isinstance(env, dict): raise ValueError("Claude Code settings env value is not an object; refusing to overwrite it")
        saved = self.state.get("integrations", {}).get("claude", {})
        old_env = saved.get("managedEnv", {})
        for key in ["ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL"]:
            if key in env and env[key] != old_env.get(key):
                raise ValueError(f"Claude Code already has a user-managed {key}. It was not overwritten.")
        # The manager's state file never holds the token (AGENTS.md); it keeps a digest to tell its own token from the user's.
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
        existing_token = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
        if existing_token and token and hashlib.sha256(existing_token.encode("utf-8")).hexdigest() != saved.get("tokenSha256"):
            raise ValueError("Claude Code already has a user-managed ANTHROPIC_AUTH_TOKEN. It was not overwritten.")
        # A local bridge may expose Anthropic Messages at its root or /v1. The URL is user-supplied.
        managed = {"ANTHROPIC_BASE_URL": bridge_url.rstrip("/"), "ANTHROPIC_MODEL": model_id}
        env.update(managed)
        if token: env["ANTHROPIC_AUTH_TOKEN"] = token
        new = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        tx = self._transactional_write(path, new, "claude-code", lambda x: json.loads(x))
        self.state.setdefault("integrations", {})["claude"] = {"path": str(path), "backup": tx.get("backup", ""), "managedEnv": managed, "tokenSha256": token_digest or saved.get("tokenSha256", ""), "bridgeUrl": bridge_url, "lastApplied": now_stamp()}
        self._save_state()
        return {"ok": True, "message": "Claude Code bridge settings saved. Restart Claude Code; test the bridge with its own /v1/messages compatibility check.", "path": str(path), "backup": tx.get("backup", ""), "warning": "This does not convert Strata's OpenAI API. The supplied bridge must implement Anthropic Messages and translate requests to Strata."}

    def build_launch_command(self, p: dict[str, Any], preview: bool = False) -> dict[str, Any]:
        """Build the engine command. With preview=True nothing is installed or written: a GET must not start pip."""
        runtime_id = p.get("RuntimeId") or self.state.get("activeRuntimeId")
        runtime = self.runtime_by_id(runtime_id)
        minimum = str(p.get("MinRuntimeVersion") or "")
        if not runtime or runtime.get("kind") != p.get("RuntimeKind") or not version_satisfies(runtime.get("version", ""), minimum):
            runtime = next((r for r in self.state.get("runtimes", []) if r.get("kind") == p.get("RuntimeKind") and version_satisfies(r.get("version", ""), minimum)), None)
        if not runtime or not pathlib.Path(runtime.get("path", "")).is_file():
            raise ValueError(f"No installed {p.get('RuntimeKind', 'selected')} runtime. Add its executable in Runtime Manager.")
        if runtime.get("kind") != p.get("RuntimeKind"):
            raise ValueError(f"Profile requires {p.get('RuntimeKind')} but the selected runtime is {runtime.get('kind')}. Choose a matching runtime in Inference Setup.")
        if runtime.get("kind") == "magnitude":
            if not pathlib.Path(str(p.get("Model", ""))).is_file() or pathlib.Path(p["Model"]).suffix.lower() != ".gguf":
                raise ValueError("Magnitude requires an existing GGUF model")
            built = MagnitudeServer.build_command(runtime, p, safe_int(p.get("EnginePort"), DEFAULT_PORT, 1, 65535), self.root, preview)
            limits = self._limits_for(p)
            limits["cpuCap"] = None  # Magnitude owns its contained process tree and automatic tier budget.
            return {**built, "limits": limits}
        if runtime.get("kind") in STRATA_KINDS and not StrataServer.find_control(runtime["path"]):
            # An engine without Strata's server component cannot serve; use one that can.
            usable = next((r for r in self.state.get("runtimes", []) if r.get("kind") == runtime.get("kind")
                           and pathlib.Path(r.get("path", "")).is_file() and StrataServer.find_control(r["path"])), None)
            if usable:
                self._log(f"Strata engine {runtime['path']} has no server component; using {usable['path']} instead")
                runtime = usable
        if runtime.get("kind") == "basalt":
            # Re-probe immediately before launch so newly installed CUDA DLLs,
            # driver changes and GPU inventory are reflected without re-registering.
            fresh = probe_runtime(runtime["path"], "basalt")
            runtime.update({
                "version": fresh.get("version", runtime.get("version", "Unknown")),
                "ready": fresh.get("ready", False), "status": fresh.get("status", "Inspected"),
                "error": fresh.get("error", ""), "features": fresh.get("features", {}),
                "python": fresh.get("python", runtime.get("python", {})),
                "python312": fresh.get("python312", []), "cuda13": fresh.get("cuda13", {}),
                "hardware": fresh.get("hardware", {}), "warnings": fresh.get("warnings", []),
            })
            self._save_state()
            if not runtime.get("ready"):
                raise ValueError("Basalt runtime is not ready: " + (runtime.get("error") or "check the release folder and Python 3.12+"))
            # Provision Python, requirements and CUDA 13 libraries automatically.
            if fresh.get("hardware", {}).get("supported") is not False:
                if not basalt_is_prepared(runtime):
                    if preview:
                        raise ValueError("Basalt's Python environment is not prepared yet. Launch once and it is installed automatically.")
                    status = self.start_runtime_setup(runtime["id"])
                    if status.get("status") != "Installed":
                        raise ValueError("Basalt is preparing its Python environment, requirements and CUDA 13 libraries automatically. Follow progress on the Downloads page, then launch again.")
            # Raises a useful message when CUDA 13, Blackwell or the isolated Python environment is missing.
            launch_env = self.runtime_launch_env(runtime)
        else:
            # Re-probe the executable immediately before building its command.
            # A missing optional --port flag is not a blocker; it activates the
            # documented native-port proxy path below.
            fresh = probe_runtime(runtime["path"], runtime["kind"])
            runtime.update({"version": fresh.get("version", runtime.get("version", "Unknown")), "ready": bool(pathlib.Path(runtime["path"]).is_file()), "status": fresh.get("status", "Inspected"), "error": fresh.get("error", ""), "features": fresh.get("features", {}), "flags": fresh.get("flags", []), "compatible": fresh.get("compatible", False), "serveSupported": fresh.get("serveSupported", False), "modelSupported": fresh.get("modelSupported", False), "portSupported": fresh.get("portSupported", False), "nativePort": fresh.get("nativePort", 8080), "probeValidated": fresh.get("probeValidated", False), "probeText": fresh.get("probeText", "")})
            self._save_state()
            if runtime["kind"] == "strata-q4-lite":
                self.state["enginePath"] = runtime["path"]
                self.inspect_engine()
            if not pathlib.Path(runtime["path"]).is_file():
                raise ValueError("The selected Strata Q4-Lite executable disappeared. Re-select it in Runtime Manager.")
            launch_env = None
        port = safe_int(p.get("EnginePort"), DEFAULT_PORT, 1, 65535)
        model = pathlib.Path(str(p.get("Model", "")))
        if not model.is_file(): raise ValueError("The selected model file is missing")
        if runtime.get("kind") in STRATA_KINDS:
            if runtime_for_model(model) != runtime["kind"]:
                raise ValueError("The selected Strata pack requires a different engine family")
            if runtime["kind"] == "strata-q4-lite":
                self.state["enginePath"] = runtime["path"]
            context = min(safe_int(p.get("Context"), 131072, 2048, 2097152), safe_int(p.get("ContextMax"), Q4_STRATA_FAMILY_CEILING, 2048, 2097152))
            logs = self.root / "logs"
            if not preview:
                logs.mkdir(exist_ok=True)
            limits = self._limits_for(p)
            # The LAN relay forwards every path, so the request monitor (which holds prompt text) stays off while it is on.
            server = StrataServer.build_command(runtime["path"], p, port, context, self.root / "runtime-configs",
                                                self.root / "strata-tokenizers", logs / f"strata-engine-{p.get('Id', 'profile')}.log",
                                                vram_reserve_mib=limits["vramReserveMiB"], api_monitor=not p.get("Lan"), preview=preview)
            if limits["ramKeepGiB"] > 0:
                server["env"]["STRATA_RAM_KEEP_GIB"] = str(limits["ramKeepGiB"])
            self._log(f"Strata server component {server['control']['version']} at {server['control']['root']}; run config {server['configPath']}; keeps {server['env'].get('STRATA_RAM_KEEP_GIB', 'default')} GiB RAM and {limits['vramReserveMiB']} MiB VRAM free")
            return {"engine": server["executable"], "args": server["args"], "command": [server["executable"], *server["args"]],
                    "runtime": runtime, "env": server["env"], "cwd": server["cwd"], "configPath": server["configPath"],
                    "readyFile": server["readyFile"], "publicPort": port, "nativePort": port, "limits": limits}
        if runtime.get("kind") == "basalt":
            if model.suffix.lower() != ".basalt": raise ValueError("Basalt requires a .basalt model pack")
            def basalt_entry(profile: dict[str, Any]) -> dict[str, Any]:
                model_path = pathlib.Path(str(profile.get("Model", ""))).resolve()
                if not model_path.is_file() or model_path.suffix.lower() != ".basalt":
                    raise ValueError(f"Basalt router profile {profile.get('Name', 'unnamed')} has no valid .basalt pack")
                gpu = str(profile.get("BasaltGpu") or "0")
                item: dict[str, Any] = {
                    "alias": str(profile.get("Name") or model_path.stem),
                    "model": str(model_path),
                    "gpu": gpu,
                    "kv": str(profile.get("BasaltKv") or "int8"),
                    "max-context": safe_int(profile.get("Context"), 8192, 2048, 2097152),
                }
                gpu_mode = str(profile.get("BasaltGpuMode") or "").strip().lower()
                gpu_count = len([x for x in gpu.split(",") if x.strip()]) if gpu.lower() != "all" else len(self.hardware().get("gpus", []))
                if gpu.lower() == "all" and gpu_count == 0:
                    raise ValueError("Basalt GPU=all needs a readable NVIDIA GPU inventory. Specify explicit GPU indices instead.")
                if gpu_count > 1:
                    if not gpu_mode: raise ValueError(f"Basalt profile {profile.get('Name')} requires a GPU mode for multiple GPUs")
                    if gpu_mode == "pool" and not runtime.get("features", {}).get("poolMode"):
                        raise ValueError("This Basalt build does not advertise pool mode. Use v0.7.0 or newer, or choose peer/split/tensor.")
                    if gpu_mode not in {"peer", "split", "tensor", "pool"}:
                        raise ValueError("Basalt GPU mode must be peer, split, tensor or pool")
                    item["gpu-mode"] = gpu_mode
                elif gpu_mode == "pool":
                    raise ValueError("Basalt pool mode needs at least two GPUs")
                gpu_share = str(profile.get("BasaltGpuShare") or "").strip()
                if gpu_share:
                    shares = [x.strip() for x in gpu_share.split(",")]
                    if not runtime.get("features", {}).get("gpuShare"):
                        raise ValueError("This Basalt build does not advertise gpu-share. Use a v0.7.0-or-newer build.")
                    if gpu_count < 2 or len(shares) != gpu_count or any(not re.fullmatch(r"\d+(?:\.\d+)?", x) or float(x) <= 0 for x in shares):
                        raise ValueError("Basalt GPU share must contain one positive number per selected GPU (for example 3,1); pool mode does not use shares.")
                    if gpu_mode == "pool": raise ValueError("Basalt pool mode does not accept gpu-share")
                    item["gpu-share"] = gpu_share
                vision = str(profile.get("BasaltVision") or "off")
                if is_nemochonk(model_path):
                    if not runtime.get("features", {}).get("mistral5"):
                        raise ValueError("Mistral 5 Nano requires Basalt 0.9.0 or newer (0.10.0 recommended)")
                    if item["kv"] not in {"int8", "fp8"}:
                        raise ValueError("Mistral 5 Nano Basalt KV must be int8 or fp8")
                    if vision not in {"off", "dynamic"}:
                        raise ValueError("Mistral 5 Nano Basalt vision supports dynamic or off")
                    item["spec"] = safe_int(profile.get("Spec"), 4, 0, 16)
                if vision != "off": item["vision"] = vision
                return item
            router_profiles = [p]
            if p.get("BasaltRouterEnabled", True):
                compatible_profiles = [candidate for candidate in self.state.get("profiles", [])
                    if candidate.get("Id") != p.get("Id") and candidate.get("RuntimeKind") == "basalt"
                    and pathlib.Path(str(candidate.get("Model", ""))).is_file()]
                if compatible_profiles and not runtime.get("features", {}).get("multiModelRouter"):
                    raise ValueError("This Basalt build does not advertise the multi-model router. Use v0.7.0 or newer, or disable multi-model routing in the profile.")
                router_profiles.extend(compatible_profiles)
            entries = [basalt_entry(x) for x in router_profiles]
            # Basalt aliases must be unique; reject instead of silently shadowing an entry.
            aliases = [x["alias"].casefold() for x in entries]
            if len(aliases) != len(set(aliases)):
                raise ValueError("Basalt router aliases must be unique. Rename the duplicate model profiles.")
            expert_cache = str(p.get("BasaltExpertCache") or "auto").strip().lower()
            if expert_cache != "auto" and not (expert_cache.isdigit() and int(expert_cache) > 0):
                raise ValueError("Basalt expert cache must be 'auto' or a positive integer count")
            limits = self._limits_for(p)
            config = {
                "version": 2,
                "engine": {
                    "resident-experts": bool(p.get("BasaltResidentExperts", True)),
                    "vram-reserve-mib": safe_int(limits["vramReserveMiB"], 700, 0, 65536),
                    "ram-reserve-mib": safe_int(limits["ramReserveMiB"], 4096, 0, 1048576),
                    "peer-reserve-mib": safe_int(p.get("BasaltPeerReserveMiB"), 600, 0, 65536),
                    "idle-sleep": safe_int(p.get("BasaltIdleSleep"), 300, 0, 86400),
                    "expert-cache": expert_cache if expert_cache == "auto" else int(expert_cache),
                },
                "models": entries,
                "server": {"host": "127.0.0.1", "port": port},
            }
            if any(is_nemochonk(entry["model"]) for entry in entries):
                config["engine"].pop("resident-experts", None)
                for entry in entries:
                    if not is_nemochonk(entry["model"]):
                        entry["resident-experts"] = bool(p.get("BasaltResidentExperts", True))
            disk_cache = safe_int(p.get("BasaltConversationCacheDiskMiB"), 0, 0, 1048576)
            if disk_cache > 0:
                config["engine"]["conversation-cache-disk-mib"] = disk_cache
            config_dir = self.root / "runtime-configs"
            config_dir.mkdir(parents=True, exist_ok=True)
            config_path = config_dir / f"basalt-{p.get('Id', uuid.uuid4())}.json"
            if not preview:
                write_json_atomic(config_path, config)
            args = ["serve", "--config", str(config_path)]
            return {"engine": runtime["path"], "args": args, "command": [runtime["path"], *args], "runtime": runtime, "config": config, "configPath": str(config_path), "env": launch_env, "publicPort": port, "nativePort": port, "limits": limits}
        raise ValueError(f"No launch adapter is registered for {runtime.get('kind')}")

    def launch_preview(self) -> dict[str, Any]:
        p = self.profile()
        if not p: raise ValueError("Import or select a model profile first")
        built = self.build_launch_command(p, preview=True)
        command = built["command"]
        return {"args": command, "command": quote_display(command), "profile": p.get("Name"), "port": p.get("EnginePort", DEFAULT_PORT), "runtime": built["runtime"].get("name"), "config": built.get("config"), "configPath": built.get("configPath"), "routedModels": len((built.get("config") or {}).get("models", []))}

    def _port_free(self, port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try: s.bind(("127.0.0.1", port)); return True
            except OSError: return False

    def _ram_total(self) -> int:
        return safe_int(self.hardware().get("ramTotal"), 0)

    def _start_lan_relay(self, port: int, lan_port: int) -> tuple[bool, str, str]:
        """Bind only to the selected private IPv4 interface; never to 0.0.0.0."""
        self._stop_lan_relay()
        lan_ip = self.get_lan_ip()
        if not lan_ip:
            return False, "No private IPv4 interface was detected; local API remains available", ""
        try:
            relay = _LanRelayServer(lan_ip, lan_port, port)
            thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
            thread.start()
            self.lan_server = relay
            self.lan_thread = thread
            self._log(f"LAN relay listening on {lan_ip}:{lan_port} -> 127.0.0.1:{port}")
            return True, f"Listening on {lan_ip}:{lan_port}; Windows Firewall may still require an inbound rule", lan_ip
        except OSError as exc:
            self._log(f"LAN relay could not start: {exc}", "WARN")
            return False, f"LAN relay unavailable: {exc}; local API remains available", lan_ip

    def _stop_lan_relay(self) -> None:
        relay = self.lan_server
        self.lan_server = None
        self.lan_thread = None
        if relay:
            try: relay.shutdown()
            except Exception: pass
            try: relay.server_close()
            except Exception: pass
            self._log("LAN relay stopped")

    def _check_launch_ports(self, p: dict[str, Any], port: int) -> int:
        if not self._port_free(port):
            raise ValueError(f"Public API port {port} is already in use. Change the profile port or stop the other service.")
        lan_port = safe_int(p.get("LanPort"), DEFAULT_LAN_PORT, 1, 65535)
        if p.get("Lan") and not self._port_free(lan_port):
            raise ValueError(f"LAN relay port {lan_port} is already in use")
        return lan_port

    def _apply_gpu_limit(self, p: dict[str, Any], data: dict[str, Any]) -> None:
        """Cap the board's power limit and keep a restore record until it is put back. Safe to call again while capped."""
        percent = data["limits"]["gpuPercent"]
        if percent is None:
            data["gpuMessage"] = self._restore_gpu_power() or "No GPU power limit at this setting"
            return
        if not is_elevated():  # nvidia-smi -pl is refused to a normal user; trying only fills the log with the same refusal
            data["gpuMessage"] = "Not applied: Windows only lets an administrator change a GPU's power limit"
            return
        gpus = self.hardware(force=True).get("gpus", [])  # a cached reading could still show the previous cap
        gpu = next((g for g in gpus if g["index"] == self._profile_gpu_index(p)), None) or (gpus[0] if gpus else None)
        if not gpu:
            return
        if gpu["powerLimitW"] <= 0:
            data["gpuMessage"] = "Not applied: the GPU did not report its current power limit"
            return
        fresh_record = self.gpu_restore is None
        if fresh_record:
            self._save_gpu_restore(gpu)  # written first, so a crash while capped still leaves a way back; never overwritten while capped
        ok, message = self._apply_gpu_cap(gpu["index"], percent)
        data["gpuMessage"] = message if ok else "Not applied: " + message
        if ok:
            data["gpuIndex"] = gpu["index"]
        elif fresh_record:
            self._log(data["gpuMessage"], "WARN")
            (self.root / "gpu-power-restore.json").unlink(missing_ok=True)  # nothing was changed, so nothing to restore
            self.gpu_restore = None

    def _start_engine(self, built: dict[str, Any], out_path: pathlib.Path, err_path: pathlib.Path) -> None:
        runtime = built["runtime"]
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if built["limits"]["cpuCap"] is not None:
            flags |= BELOW_NORMAL_PRIORITY  # children (Strata's engine process) inherit it
        cwd = built.get("cwd") or (runtime.get("root") if runtime.get("kind") == "basalt" else str(pathlib.Path(built["engine"]).parent))
        try:
            with out_path.open("a", encoding="utf-8", errors="replace") as out, err_path.open("a", encoding="utf-8", errors="replace") as err:
                self.proc = subprocess.Popen([built["engine"]] + built["args"], cwd=cwd or str(pathlib.Path(built["engine"]).parent),
                                             stdout=out, stderr=err, stdin=subprocess.DEVNULL, creationflags=flags, env=built.get("env"))
        except OSError as exc:
            self._log(f"Engine process creation failed: {exc}", "ERROR")
            raise

    # WHY LONG: one launch is one ordered sequence (preflight, spawn, limits, relay, monitor); splitting it would hide the order
    def launch(self) -> dict[str, Any]:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                raise ValueError("An inference server is already running")
            p = self.profile()
            if not p:
                raise ValueError("Import or select a model profile first")
            self._normalize_profile(p)
            self._log(f"Launch preflight started for profile={p.get('Name')} model={p.get('Model')}")
            try:
                built = self.build_launch_command(p)
            except Exception as exc:
                self._log(f"Launch preflight failed: {exc}\n{traceback.format_exc()}", "ERROR")
                raise
            engine, runtime = built["engine"], built["runtime"]
            runtime_kind = runtime.get("kind", "strata-q4-lite")
            public_port = safe_int(built.get("publicPort", p.get("EnginePort")), DEFAULT_PORT, 1, 65535)
            lan_port = self._check_launch_ports(p, public_port)
            logdir = self.root / "logs"
            logdir.mkdir(exist_ok=True)
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            out_path, err_path = logdir / f"engine-{stamp}.stdout.log", logdir / f"engine-{stamp}.stderr.log"
            self._log(f"Launch requested: profile={p.get('Name')} runtime={runtime_kind} executable={engine} port={public_port}")
            self._log("Launch command: " + quote_display([engine, *built["args"]]))
            self._start_engine(built, out_path, err_path)
            self.server_data = {
                "pid": self.proc.pid, "port": public_port, "nativePort": public_port,
                "apiPath": built.get("apiPath", "/v1"), "readyFile": built.get("readyFile", ""),
                "lan": bool(p.get("Lan")), "lanReady": False, "lanMessage": "LAN relay disabled",
                "lanPort": lan_port, "lanIP": "", "started": now_stamp(), "startEpoch": time.time(),
                "ready": False, "paused": False, "modelId": "", "health": None,
                "stdout": str(out_path), "stderr": str(err_path), "profileId": p["Id"], "profileName": p["Name"],
                "profileSnapshot": json.loads(json.dumps(p)), "runtimeKind": runtime_kind,
                "runtimeName": runtime.get("name", runtime_kind), "runtimeId": runtime.get("id", ""), "runtimeVersion": runtime.get("version"),
                "runtimePath": engine, "configPath": built.get("configPath", ""), "resource": self._preset(p), "limits": built["limits"], "caps": [],
                "jobMessage": "Applying process limits...", "gpuMessage": "GPU power cap pending", "lastError": "",
                "apiProbeMessage": "Waiting for /v1/models", "stdoutLog": str(out_path), "stderrLog": str(err_path),
            }
            try:
                self.job = WindowsJob()
                cpu_cap = built["limits"]["cpuCap"]
                self.server_data["jobMessage"] = self.job.assign(self.proc, cpu_cap) if cpu_cap is not None else "No CPU limit at this setting"
                if runtime_kind == "magnitude":
                    self.server_data["gpuMessage"] = "Magnitude manages its own memory placement; no system GPU power change"
                else:
                    self._apply_gpu_limit(p, self.server_data)
                self._refresh_caps()
                if p.get("Lan"):
                    self.server_data["lanReady"], self.server_data["lanMessage"], self.server_data["lanIP"] = self._start_lan_relay(public_port, lan_port)
                self.state["selectedProfileId"] = self.state["lastProfileId"] = p["Id"]
                self._save_state()
            except Exception:
                self._log("Launch setup failed after the engine started; stopping the engine so it is not left orphaned", "ERROR")
                self.stop()
                raise
            self._log(f"Started {runtime_kind} PID {self.proc.pid}; API endpoint http://127.0.0.1:{public_port}/v1")
            # The monitor is bound to this launch: a later launch must never be torn down by it.
            threading.Thread(target=self._monitor_server, args=(self.proc, self.server_data, self.job), daemon=True).start()
            return self.server_status()

    @staticmethod
    def _read_health(port: int) -> dict[str, Any] | None:
        """GET /health as JSON, or None when the engine has no such route or is not up yet."""
        try:
            with LOCAL_OPENER.open(f"http://127.0.0.1:{port}/health", timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
            return payload if isinstance(payload, dict) else None
        except urllib.error.HTTPError as exc:
            # Basalt answers 503 for its first seconds and, with --health-loading 503, for the whole load.
            return {"loaded": False, "percent": None} if exc.code == 503 else None
        except Exception:
            return None

    def _engine_failure_summary(self) -> str:
        """The last meaningful lines the engine wrote, for a plain error message."""
        lines: list[str] = []
        for key in ("stderr", "stdout"):
            try:
                text = pathlib.Path(str((self.server_data or {}).get(key, ""))).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines += [x.strip() for x in text.splitlines() if x.strip() and not x.lstrip().startswith(("usage:", "File ", "Traceback", "raise "))]
        telling = [x for x in lines if FAILURE_WORDS.search(x)]
        chosen = list(dict.fromkeys((telling or lines)[-3:]))
        summary = " | ".join(chosen)[:600]
        if any("could not pin RAM" in x or ("pinning" in x and "failed" in x) for x in lines):
            summary += " | Not enough free RAM for these settings: lower the context in Inference setup or turn off the MTP drafter, then launch again."
        return summary

    def _watch_startup(self, data: dict[str, Any]) -> None:
        """One probe of a starting engine: update `data` with loading progress or readiness."""
        port = data["port"]
        api_path = data.get("apiPath", "/v1")
        model_id = None
        if data.get("runtimeKind") == "magnitude":
            ready = read_json(pathlib.Path(data.get("readyFile") or ""), {})
            model_id = ready.get("modelId") if isinstance(ready, dict) else None
            if not model_id:
                progress = read_json(pathlib.Path(data["readyFile"]).with_name("lim-progress.json"), {})
                phase = progress.get("phase") if isinstance(progress, dict) else None
                stage = progress.get("stage", "") if isinstance(progress, dict) else ""
                data["apiProbeMessage"] = "Magnitude · " + (f"{phase} {stage}".strip() if phase else "Inspecting and preparing weight placement")
                return
            data["allocation"] = ready.get("allocation")
        test = (self.test_api(f"http://127.0.0.1:{port}{api_path}", model_id=model_id, chat=False) if model_id else
                self.test_api(f"http://127.0.0.1:{port}{api_path}", chat=False))
        health = self._read_health(port) if data.get("runtimeKind") != "magnitude" else None
        data["health"] = health
        # Basalt's server answers /v1/models at once and loads the model behind it;
        # /health reports "loaded": false with a percent until the weights are placed.
        still_loading = isinstance(health, dict) and health.get("loaded") is False
        if test.get("ok") and still_loading:
            percent = health.get("percent")
            data["apiProbeMessage"] = f"Loading model {percent}%" if isinstance(percent, (int, float)) else "Loading model"
        elif test.get("ok"):
            data["modelId"] = test["modelId"]
            data["vision"] = test.get("vision") is True
            data["ready"] = True
            data["apiProbeMessage"] = "Model loaded; API ready"
            self._log(f"API ready at http://127.0.0.1:{port}{api_path}; model id {test['modelId']}; loaded after {time.time() - data.get('startEpoch', time.time()):.0f}s")
        else:
            data["apiProbeMessage"] = test.get("message", "Waiting for API")

    def _monitor_server(self, proc: subprocess.Popen, data: dict[str, Any], job: WindowsJob) -> None:
        """Follow one engine process from start to exit, then release what that launch owned."""
        while proc.poll() is None:
            try:
                if not data.get("ready"):
                    self._watch_startup(data)
                time.sleep(2)
            except Exception as exc:
                self._log(f"Startup monitor error: {exc}", "WARN")
                time.sleep(3)
        job.close()
        if self.proc is not proc:
            return  # a newer launch owns the relay, proxy and GPU cap now
        code = proc.poll()
        if not data.get("ready") and not data.get("stopRequested"):
            data["lastError"] = f"The engine stopped before it was ready (exit code {code}). {self._engine_failure_summary()}".strip()
            data["apiProbeMessage"] = data["lastError"]
            self._log(data["lastError"], "ERROR")
        self._log(f"{data.get('runtimeKind', 'inference')} process exited with code {code}")
        self._stop_lan_relay()
        self._restore_gpu_power()

    def server_status(self) -> dict[str, Any]:
        with self.lock:
            if not self.proc:
                return {"running": False, "ready": False, "message": "Stopped"}
            code = self.proc.poll()
            if code is not None:
                data = self.server_data or {}
                error = data.get("lastError") or ""
                if not error and not data.get("ready") and not data.get("stopRequested"):
                    # Built here, not only in the monitor thread, so the reason shows the moment the process ends.
                    error = f"The engine stopped before it was ready (exit code {code}). {self._engine_failure_summary()}".strip()
                    data["lastError"] = error
                message = "Stopped" if data.get("stopRequested") else (error or f"Process exited ({code})")
                return {"running": False, "ready": False, "exitCode": None if data.get("stopRequested") else code, "message": message, "lastError": error,  # a stop the user asked for is not a crash code
                        "apiMessage": message, "runtimeKind": data.get("runtimeKind"), "profileName": data.get("profileName"),
                        "logs": {"stdout": data.get("stdout"), "stderr": data.get("stderr")}}
            data = self.server_data or {}
            age = max(0, int(time.time() - data.get("startEpoch", time.time())))
            gpu = self.hardware().get("gpus", [])
            selected_gpu = next((g for g in gpu if g.get("index") == data.get("gpuIndex")), None)
            process_mem = 0
            cpu_pct = None
            if os.name == "nt":
                try:
                    import ctypes.wintypes as wt
                    class FILETIME(ctypes.Structure): _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]
                    creation = FILETIME(); exit_t = FILETIME(); kernel = FILETIME(); user = FILETIME()
                    ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes(ctypes.c_void_p(int(self.proc._handle)), ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel), ctypes.byref(user))
                    def ft(x): return (x.dwHighDateTime << 32) | x.dwLowDateTime
                    total = ft(kernel) + ft(user)
                    sample = time.time()
                    if self.last_cpu_sample:
                        old_total, old_time = self.last_cpu_sample
                        cpu_pct = max(0.0, min(100.0, (total - old_total) / 10_000_000 / max(0.001, sample - old_time) / max(1, os.cpu_count() or 1) * 100))
                    self.last_cpu_sample = (total, sample)
                except Exception: pass
                try:
                    class PMC(ctypes.Structure): _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong), ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t)] + [(x, ctypes.c_size_t) for x in ("QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
                    pmc = PMC(); pmc.cb = ctypes.sizeof(pmc)
                    ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo(ctypes.c_void_p(int(self.proc._handle)), ctypes.byref(pmc), pmc.cb)
                    process_mem = pmc.WorkingSetSize
                except Exception: pass
            return {"running": True, "ready": bool(data.get("ready")), "paused": bool(data.get("paused")), "pid": self.proc.pid, "port": data.get("port"), "nativePort": data.get("nativePort", data.get("port")), "baseUrl": f"http://127.0.0.1:{data.get('port')}{data.get('apiPath', '/v1')}", "lan": bool(data.get("lanReady")), "lanRequested": bool(data.get("lan")), "lanReady": bool(data.get("lanReady")), "lanMessage": data.get("lanMessage", ""), "lanUrl": f"http://{data.get('lanIP')}:{data.get('lanPort')}/v1" if data.get("lanReady") and data.get("lanIP") else "", "lanIP": data.get("lanIP"), "modelId": data.get("modelId"), "profileName": data.get("profileName"), "modelPath": (data.get("profileSnapshot") or {}).get("Model", ""), "profileId": data.get("profileId", ""), "runtimeKind": data.get("runtimeKind", ""), "runtimeName": data.get("runtimeName", ""), "uptime": age, "apiMessage": data.get("apiProbeMessage"), "jobMessage": data.get("jobMessage"), "gpuMessage": data.get("gpuMessage"), "cpuPct": cpu_pct, "processRam": process_mem, "gpu": selected_gpu, "resource": data.get("resource"), "logs": {"stdout": data.get("stdout"), "stderr": data.get("stderr")}, "exitCode": None, "caps": data.get("caps", []), "allocation": data.get("allocation")}

    def agent_engine(self) -> dict[str, Any]:
        """What the Agent page connects to: the running engine, with the context size of the profile it was started with."""
        server = self.server_status()
        engine_data = self.server_data or {}
        snapshot = engine_data.get("profileSnapshot") or {}
        ready = bool(server.get("running") and server.get("ready") and server.get("modelId"))
        return {"ready": ready, "baseUrl": server.get("baseUrl") or "", "modelId": str(server.get("modelId") or ""),
                "generation": engine_data.get("startEpoch") if ready else None,
                "name": server.get("profileName") or "", "context": safe_int(snapshot.get("Context"), 131072),
                "maxTokens": safe_int(snapshot.get("MaxOutputTokens"), 32768), "vision": ready and engine_data.get("vision") is True}

    def get_lan_ip(self) -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("1.1.1.1", 53)); ip = s.getsockname()[0]; s.close()
            return ip if is_private_ipv4(ip) else ""
        except Exception: return ""

    def update_resource(self, mode: str, custom: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.optimization.status().get("running"):
            raise ValueError("Wait for the CPU comparison to complete or cancel it first")
        # When a different profile is selected while a server is running, apply
        # the resource change to the process that is actually running.
        running = bool(self.proc and self.proc.poll() is None and self.server_data)
        active_id = self.server_data.get("profileId") if running else self.state.get("selectedProfileId")
        p = self.profile(active_id)
        if not p:
            raise ValueError("No active model profile")
        if mode in RESOURCE_PRESETS:
            p["ResourceMode"] = mode
        elif mode == "custom":
            p["ResourceMode"] = "custom"
            custom = custom or {}
            p["CustomCpu"] = safe_int(custom.get("cpu"), 80, 1, 98)
            p["CustomGpu"] = safe_int(custom.get("gpu"), 80, 1, 98)
            p["CustomRam"] = safe_int(custom.get("ram"), 70, 10, 98)
            p["CustomVramReserve"] = safe_int(custom.get("vramReserve"), 20, 0, 90)
        else:
            raise ValueError("Unknown resource preset")
        p.pop("LastQualification", None)
        self._save_state()
        resource = self._preset(p)
        if running:
            # Keep the immutable active-runtime snapshot in sync with the
            # profile's live resource values; model/port remain unchanged.
            self.server_data["profileSnapshot"].update({
                "ResourceMode": p.get("ResourceMode"),
                "CustomCpu": p.get("CustomCpu"),
                "CustomGpu": p.get("CustomGpu"),
                "CustomRam": p.get("CustomRam"),
                "CustomVramReserve": p.get("CustomVramReserve"),
            })
            self.server_data["resource"] = resource
            self.server_data.pop("trialCpuCap", None)
            if self.server_data.get("runtimeKind") == "magnitude":
                self._refresh_caps()
                return {"profile": p, "resource": resource, "server": self.server_status()}
            limits = self._limits_for(self.server_data["profileSnapshot"])
            cap = limits["cpuCap"]
            if self.job.handle:
                self.job.update(cap if cap is not None else 100)  # 100% is the job's way of saying "no cap"
            elif cap is not None:
                self.job.assign(self.proc, cap)
            self.server_data["jobMessage"] = self.job.message if cap is not None else "No CPU limit at this setting"
            # RAM and VRAM reserves are read by the engine at start: `limits` keeps the launched values so the report can say so.
            self.server_data["limits"].update(cpuCap=cap, gpuPercent=limits["gpuPercent"])
            if self.server_data.get("runtimeKind") != "magnitude":
                self._apply_gpu_limit(p, self.server_data)
            self._refresh_caps()
        return {"profile": p, "resource": resource, "server": self.server_status()}

    def pause_resume(self) -> dict[str, Any]:
        if not self.proc or self.proc.poll() is not None or not self.server_data: raise ValueError("No running server")
        if self.server_data.get("runtimeKind") == "magnitude":
            raise ValueError("Magnitude manages its own process tree. Stop the engine to release its resources.")
        pause = not self.server_data.get("paused")
        ok, msg = suspend_process(self.proc, pause)
        if not ok: raise RuntimeError(msg)
        self.server_data["paused"] = pause
        self._log(f"Strata process {'paused' if pause else 'resumed'}")
        return self.server_status()

    def stop(self) -> dict[str, Any]:
        if self.proc and self.proc.poll() is None:
            try:
                if self.server_data and self.server_data.get("paused"):
                    suspend_process(self.proc, False)
                if self.server_data:
                    self.server_data["stopRequested"] = True
                graceful = request_console_stop(self.proc.pid)
                try:
                    self.proc.wait(timeout=GRACEFUL_STOP_SECONDS if graceful else 1)
                except subprocess.TimeoutExpired:
                    # Terminate the whole tree: Strata's server.py and Basalt's workers are children that keep VRAM and the port.
                    self._log("Engine did not stop cleanly in time; ending its process tree", "WARN")
                    kill_process_tree(self.proc.pid)
                    self.proc.wait(timeout=8)
            except (OSError, subprocess.SubprocessError) as exc:
                self._log(f"Stop failed: {exc}", "ERROR")
                raise RuntimeError(f"The engine could not be stopped: {exc}") from exc
        self._stop_lan_relay()
        self._restore_gpu_power()
        self.job.close()
        self._log("Inference server stop requested")
        return self.server_status()

    def _restore_gpu_power(self) -> str:
        path = self.root / "gpu-power-restore.json"
        rec = self.gpu_restore or read_json(path, None)
        if not isinstance(rec, dict) or safe_int(rec.get("watts"), 0) <= 0:
            path.unlink(missing_ok=True)  # a record without a real wattage can never be restored; keeping it would retry forever
            self.gpu_restore = None
            return ""
        ok, text = self._set_power_limit(safe_int(rec.get("index"), 0), safe_int(rec["watts"]))
        if not ok:
            return f"GPU power restore failed; recovery record retained: {text}"
        path.unlink(missing_ok=True)
        self.gpu_restore = None
        self._log(f"Restored NVIDIA GPU {rec['index']} power limit to {rec['watts']} W")
        return "GPU power limit restored"

    def live_logs(self, lines: int = 200) -> dict[str, Any]:
        data = self.server_data or {}
        def tail(path: str) -> list[str]:
            # Read only the end: an engine log can be hundreds of MB and this runs on every poll.
            try:
                with open(path, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
                    return f.read().decode("utf-8", errors="replace").splitlines(keepends=True)[-lines:]
            except OSError: return []
        return {"stdout": tail(data.get("stdout", "")), "stderr": tail(data.get("stderr", "")), "manager": tail(str(self.log_path)), "paths": {"stdout": data.get("stdout", ""), "stderr": data.get("stderr", ""), "manager": str(self.log_path)}}

    def _engine_log_tail(self, max_bytes: int) -> str:
        """The end of the running engine's stdout log: the Monitor reads Strata's start-up narration from it."""
        try:
            with open(str((self.server_data or {}).get("stdout", "")), "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - max_bytes))
                return f.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def monitor_request(self, request_id: str) -> dict[str, Any]:
        """The prompt, answer and reasoning of one request, read from the engine's own request monitor."""
        status = self.server_status()
        if not status.get("running") or not request_id:
            raise LookupError("No running engine to ask")
        record = engine_request_detail(status.get("runtimeKind", ""), int(status.get("nativePort") or status["port"]), request_id)
        if record is None:
            raise LookupError("The engine no longer holds this request, or its request monitor is off")
        return record

    def test_integrations(self) -> dict[str, Any]:
        status = self.integrations_status()
        server = self.server_status()
        model_id = server.get("modelId") or ""
        if server.get("running") and server.get("ready"):
            api = self.test_api(server["baseUrl"], model_id, chat=True)
        else:
            api = {"ok": False, "message": "Start an inference runtime and wait until its API is ready"}
        return {"clients": status, "api": api, "server": server}

    def _hf_token_path(self) -> pathlib.Path:
        return self.root / "huggingface-token.dpapi"

    def _load_hf_token(self) -> str:
        path = self._hf_token_path()
        if os.name != "nt" or not path.is_file(): return ""
        try:
            class BLOB(ctypes.Structure): _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
            raw = path.read_bytes(); buf = ctypes.create_string_buffer(raw)
            blob = BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))); out = BLOB()
            if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(blob), None, None, None, None, 0, ctypes.byref(out)): return ""
            try: return ctypes.string_at(out.pbData, out.cbData).decode("utf-8")
            finally: ctypes.windll.kernel32.LocalFree(out.pbData)
        except Exception: return ""

    def _save_hf_token(self, token: str) -> bool:
        if os.name != "nt": return False
        try:
            class BLOB(ctypes.Structure): _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
            raw = token.encode("utf-8"); buf = ctypes.create_string_buffer(raw)
            blob = BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))); out = BLOB()
            if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(blob), "Local Inference Manager Hugging Face token", None, None, None, 0, ctypes.byref(out)): return False
            try: self._hf_token_path().write_bytes(ctypes.string_at(out.pbData, out.cbData))
            finally: ctypes.windll.kernel32.LocalFree(out.pbData)
            return True
        except Exception: return False

    # Hugging Face gallery and download manager (stdlib-only; token remains in memory).
    def hf_request(self, url: str, token: str = "", timeout: int = 35) -> Any:
        headers = {"User-Agent": f"LocalInferenceManager/{APP_VERSION}"}
        if token: headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
                ctype = response.headers.get("Content-Type", "")
                if "json" in ctype or raw[:1] in (b"{", b"["):
                    return json.loads(raw.decode("utf-8"))
                return raw
        except urllib.error.HTTPError as exc:
            detail = exc.read(1200).decode("utf-8", "replace")
            if exc.code == 401: raise ValueError("Hugging Face rejected the token or repository access (401).")
            if exc.code == 403: raise ValueError("Access denied. Accept the model's terms on Hugging Face and use an authorized token (403).")
            if exc.code == 404: raise ValueError("Repository or file not found (404). Check its ID and visibility.")
            raise ValueError(f"Hugging Face HTTP {exc.code}: {detail}")

    def hf_search(self, query: str = "", task: str = "", library: str = "", sort: str = "downloads", limit: int = 30, gated: str = "") -> list[dict[str, Any]]:
        params = {"search": query.strip(), "limit": str(safe_int(limit, 30, 1, 100)), "sort": sort if sort in {"downloads", "likes", "lastModified"} else "downloads", "direction": "-1"}
        if task and task != "any": params["pipeline_tag"] = task
        if library and library != "any": params["library"] = library
        if gated == "true": params["gated"] = "true"
        elif gated == "false": params["gated"] = "false"
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode(params)
        rows = self.hf_request(url, self.hf_token)
        result=[]
        for m in rows if isinstance(rows,list) else []:
            result.append({"id":m.get("id"),"author":m.get("author"),"downloads":m.get("downloads",0),"likes":m.get("likes",0),"pipeline_tag":m.get("pipeline_tag"),"library_name":m.get("library_name"),"lastModified":m.get("lastModified"),"gated":m.get("gated"),"private":m.get("private"),"tags":(m.get("tags") or [])[:18],"sha":m.get("sha")})
        return result

    def _hf_validate_repo_id(self, repo_id: str) -> str:
        repo_id = str(repo_id or "").strip().strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_id) or any(part in {".", ".."} for part in repo_id.split("/")):
            raise ValueError("Enter a Hugging Face repository ID in owner/name format")
        return repo_id

    @staticmethod
    def _hf_validate_file_path(name: str, allow_glob: bool = False) -> pathlib.PurePosixPath:
        name = str(name or "")
        if not name or len(name) > 500 or "\\" in name or ":" in name or "\x00" in name:
            raise ValueError("Unsafe Hugging Face repository file path")
        path = pathlib.PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("Unsafe Hugging Face repository file path")
        if not allow_glob and any(ch in name for ch in "*?["):
            raise ValueError("Wildcard selectors are not valid as downloaded file names")
        reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
        if any(part.split(".", 1)[0].upper() in reserved for part in path.parts):
            raise ValueError("Repository file uses a Windows-reserved filename")
        return path

    def _hf_resolve_json(self, repo_id: str, revision: str, filename: str) -> dict[str, Any] | None:
        repo_id = self._hf_validate_repo_id(repo_id)
        self._hf_validate_file_path(filename)
        url = "https://huggingface.co/" + urllib.parse.quote(repo_id, safe="/") + "/resolve/" + urllib.parse.quote(revision or "main", safe="") + "/" + urllib.parse.quote(filename, safe="/")
        try:
            value = self.hf_request(url, self.hf_token, timeout=20)
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    @staticmethod
    def _hf_context_from_config(config: dict[str, Any] | None) -> int | None:
        if not isinstance(config, dict):
            return None
        keys = {"max_position_embeddings", "model_max_length", "max_sequence_length", "max_seq_len", "context_length", "n_ctx", "max_context", "max_ctx", "max_model_len"}
        stack = [config]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key.lower() in keys:
                        try:
                            raw_n = float(value)
                            n = int(raw_n)
                        except (TypeError, ValueError, OverflowError):
                            n = 0
                        # Tokenizer configs sometimes use enormous sentinel values
                        # (for example 1e30) to mean "unbounded/unspecified". Do not
                        # clamp those into a plausible-looking context window.
                        if 2048 <= n <= 2097152:
                            return n
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)
        return None

    @staticmethod
    def _hf_quant_label(filename: str) -> str:
        name = pathlib.Path(filename).name.upper()
        patterns = [
            r"\b(IQ[1-4]_[A-Z0-9_]+|Q[2-8]_[A-Z0-9_]+|Q[2-8]_[0-9]+|Q[2-8])\b",
            r"\b(NVFP4|MXFP[468]|FP8|FP16|BF16|F16|INT8|AWQ|GPTQ|EXL2)\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, name)
            if match:
                return match.group(1).replace("_", "_")
        return "Full precision / unspecified"

    def _hf_variants(self, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        weights = [x for x in files if x.get("isWeight")]
        if not weights:
            return []
        groups: dict[str, list[dict[str, Any]]] = {}
        formats: dict[str, str] = {}
        for item in weights:
            name = item["name"]
            ext = pathlib.Path(name).suffix.lower()
            quant = self._hf_quant_label(name)
            # Hugging Face transformer shards without explicit quant tags form one
            # checkpoint variant. GGUF/Strata/Basalt files are standalone variants.
            if ext in {".safetensors", ".bin", ".pt", ".pth"} and quant == "Full precision / unspecified":
                key = "full-checkpoint"
            else:
                stem = pathlib.Path(name).stem
                stem = re.sub(r"-\d{5}-of-\d{5}$", "", stem, flags=re.I)
                key = f"{ext}:{quant}:{stem if ext in {'.gguf', '.strata', '.basalt'} else quant}"
            groups.setdefault(key, []).append(item)
            formats[key] = ext.lstrip(".")
        variants = []
        for i, (key, entries) in enumerate(groups.items()):
            entries = sorted(entries, key=lambda x: x["name"].lower())
            fmt = formats[key]
            quant = self._hf_quant_label(entries[0]["name"])
            if fmt in {"safetensors", "bin", "pt", "pth"} and key == "full-checkpoint":
                label = f"Full checkpoint · {fmt} · {len(entries)} file(s)"
            else:
                label = f"{quant} · {fmt.upper()} · {len(entries)} file(s)"
            variants.append({"id": f"variant-{i+1}", "label": label, "format": fmt, "quantization": quant, "files": [x["name"] for x in entries], "size": sum(int(x.get("size") or 0) for x in entries), "sizeKnown": all(x.get("size") is not None for x in entries), "fileCount": len(entries), "sha256": {x["name"]: x.get("sha256") for x in entries if x.get("sha256")}})
        # Prefer a conventional Q4 GGUF variant by default, then any Q4, then a
        # full-precision checkpoint; preserve the full list for explicit choice.
        def rank(item: dict[str, Any]) -> tuple[int, str]:
            q = item["quantization"].upper()
            if "Q4_K_M" in q: score = 0
            elif q.startswith("Q4"): score = 1
            elif "NVFP4" in q: score = 2
            elif item["format"] == "safetensors": score = 3
            else: score = 4
            return score, item["label"].lower()
        variants.sort(key=rank)
        return variants

    def _hf_model_card(self, repo_id: str, revision: str) -> dict[str, Any]:
        """Read a bounded README model card and extract only trusted HF image URLs."""
        encoded = urllib.parse.quote(repo_id, safe="/")
        rev = urllib.parse.quote(revision or "main", safe="")
        url = f"https://huggingface.co/{encoded}/resolve/{rev}/README.md"
        try:
            raw = self.hf_request(url, self.hf_token, timeout=25)
            markdown = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
        except Exception as exc:
            return {"markdown": "", "images": [], "error": str(exc)[:300]}
        markdown = markdown[:60000]
        base = f"https://huggingface.co/{encoded}/resolve/{rev}/"
        candidates: list[tuple[str, str]] = []
        for match in re.finditer(r"!\[([^\]]{0,300})\]\(<?([^\s)>]+)>?(?:\s+[^)]*)?\)", markdown):
            candidates.append((match.group(2), match.group(1)))
        for match in re.finditer(r"<img\b[^>]*?src\s*=\s*['\"]([^'\"]+)['\"][^>]*>", markdown, flags=re.I):
            alt_match = re.search(r"\balt\s*=\s*['\"]([^'\"]*)['\"]", match.group(0), flags=re.I)
            candidates.append((match.group(1), alt_match.group(1) if alt_match else "Model card image"))
        images: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw_url, alt in candidates:
            raw_url = raw_url.strip().strip("<>")
            if not raw_url or raw_url.startswith(("data:", "javascript:", "blob:")):
                continue
            resolved = urllib.parse.urljoin(base, raw_url)
            parsed = urllib.parse.urlparse(resolved)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not (host == "huggingface.co" or host.endswith(".huggingface.co")):
                continue
            if resolved in seen: continue
            seen.add(resolved)
            images.append({"url": resolved, "alt": (alt or "Model card image")[:300]})
            if len(images) >= 24: break
        return {"markdown": markdown, "images": images, "error": ""}

    def _hf_repo_snapshot(self, repo_id: str, revision: str = "main", include_manifest: bool = True) -> dict[str, Any]:
        repo_id = self._hf_validate_repo_id(repo_id)
        encoded = urllib.parse.quote(repo_id, safe="/")
        revision_path = "/revision/" + urllib.parse.quote(revision or "main", safe="") if revision and revision != "main" else ""
        data = self.hf_request("https://huggingface.co/api/models/" + encoded + revision_path + "?blobs=true", self.hf_token)
        siblings = data.get("siblings", []) if isinstance(data, dict) else []
        files = []
        for item in siblings:
            name = item.get("rfilename", "")
            if not name or (name.startswith(".") and name != ".lm-manager.json"):
                continue
            try: self._hf_validate_file_path(name)
            except ValueError: continue
            lfs = item.get("lfs") or {}
            oid = lfs.get("oid") or ""
            sha256 = oid.split(":", 1)[1] if oid.startswith("sha256:") else (oid if re.fullmatch(r"[a-fA-F0-9]{64}", oid) else "")
            lower = name.lower()
            is_weight = lower.endswith((".safetensors", ".gguf", ".strata", ".basalt", ".bin", ".pt", ".pth")) and not lower.endswith(".index.json")
            is_metadata = lower in {"config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "added_tokens.json", "processor_config.json", "preprocessor_config.json", "model.safetensors.index.json", "chat_template.jinja", "merges.txt"} or lower.startswith(("vocab.", "tokenizer.")) or lower.endswith((".model", ".tiktoken", ".jinja", ".index.json"))
            files.append({"name": name, "size": lfs.get("size") or item.get("size"), "sha256": sha256, "isWeight": is_weight, "isMetadata": is_metadata})
        files.sort(key=lambda x: (not x["isWeight"], not x["isMetadata"], x["name"].lower()))
        config = self._hf_resolve_json(repo_id, revision, "config.json")
        tokenizer_config = self._hf_resolve_json(repo_id, revision, "tokenizer_config.json")
        context = self._hf_context_from_config(config) or self._hf_context_from_config(tokenizer_config)
        architectures = config.get("architectures", []) if isinstance(config, dict) else []
        model_info = {
            "modelType": (config or {}).get("model_type", ""),
            "architectures": architectures if isinstance(architectures, list) else [],
            "contextMax": context,
            "hiddenLayers": (config or {}).get("num_hidden_layers") or (config or {}).get("n_layer"),
            "hiddenSize": (config or {}).get("hidden_size") or (config or {}).get("n_embd"),
            "vocabSize": (config or {}).get("vocab_size"),
            "configFound": bool(config),
        }
        manifest = None
        if include_manifest:
            mf = next((x for x in files if pathlib.PurePosixPath(x["name"]).name in {"lm-manager.json", ".lm-manager.json"}), None)
            if mf:
                manifest = self._hf_resolve_json(repo_id, revision, mf["name"])
        tags = data.get("tags") or []
        model_card = self._hf_model_card(repo_id, revision or "main")
        author = data.get("author") or repo_id.split("/", 1)[0]
        author_profile = {}
        try:
            author_data = self.hf_request("https://huggingface.co/api/users/" + urllib.parse.quote(str(author), safe=""), self.hf_token, timeout=12)
            if isinstance(author_data, dict):
                avatar = str(author_data.get("avatarUrl") or author_data.get("avatar_url") or "")
                parsed_avatar = urllib.parse.urlparse(avatar)
                host_avatar = (parsed_avatar.hostname or "").lower()
                if parsed_avatar.scheme == "https" and (host_avatar == "huggingface.co" or host_avatar.endswith(".huggingface.co")):
                    author_profile = {"avatarUrl": avatar, "fullName": str(author_data.get("fullname") or author_data.get("fullName") or author),
                                      "bio": str(author_data.get("bio") or "")[:600], "profileUrl": "https://huggingface.co/" + urllib.parse.quote(str(author), safe="")}
        except Exception:
            pass
        return {
            "id": data.get("id", repo_id), "sha": data.get("sha"), "private": data.get("private", False), "gated": data.get("gated", False),
            "pipeline_tag": data.get("pipeline_tag"), "library_name": data.get("library_name"), "downloads": data.get("downloads", 0), "likes": data.get("likes", 0),
            "lastModified": data.get("lastModified"), "tags": tags[:40], "files": files, "manifest": manifest if isinstance(manifest, dict) else None,
            "cardData": data.get("cardData", {}), "modelInfo": model_info, "variants": self._hf_variants(files),
            "cardMarkdown": model_card.get("markdown", ""), "cardImages": model_card.get("images", []), "cardError": model_card.get("error", ""),
            "author": author, "authorProfile": author_profile,
        }

    def _hf_compatibility(self, repo: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
        fmt = str(variant.get("format", "")).lower()
        runtimes = self.runtime_summaries()
        runtime_kind = "strata-q4-lite" if fmt == "strata" else "basalt" if fmt == "basalt" else ""
        if fmt == "strata" and any(is_nemochonk(name) for name in variant.get("files", [])):
            runtime_kind = "strata-nemochonk"
        matching = [r for r in runtimes if runtime_kind and r.get("kind") == runtime_kind]
        ready = any(r.get("launchReady") for r in matching)
        installed = bool(matching)
        if runtime_kind:
            support = "Direct pack support"
            status = "Ready" if ready else "Runtime missing or requires setup"
            explanation = f"{runtime_kind} can directly load this pack format. " + ("A compatible registered runtime is ready." if ready else "Register or prepare a matching runtime before launch.")
        elif fmt == "gguf":
            support, status = "Magnitude inspection", "Inspect after download"
            explanation = "Magnitude supports specific GGUF architectures. The file must be inspected locally before it can be matched to a runtime; Q4-Lite and Basalt do not load a GGUF as a main model."
        else:
            support, status = "Checkpoint / conversion required", "Not directly launchable"
            explanation = "Safetensors and other raw checkpoints are discoverable, but need a compatible runtime/import adapter or conversion before launch."
        size = int(variant.get("size") or 0)
        # This is deliberately only a rough weight footprint, not a promise of fit.
        estimate = int(size * 1.18) if size else 0
        hw = self.hardware()
        gpu_free = max((max(0, int((g.get("memoryTotalMiB", 0) - g.get("memoryUsedMiB", 0)) * 1024 * 1024)) for g in hw.get("gpus", [])), default=0)
        ram_free = int(hw.get("ramAvailable") or 0)
        if estimate and gpu_free and estimate <= gpu_free:
            memory = "Weight footprint is below currently free VRAM on the largest single GPU; KV cache and runtime overhead are additional."
            memory_status = "Likely VRAM candidate"
        elif estimate and gpu_free and estimate <= gpu_free + ram_free:
            memory = "Weights exceed currently free VRAM on the largest single GPU. RAM/offload support and context KV memory will determine whether this configuration works."
            memory_status = "Potential offload / tight"
        elif estimate and gpu_free:
            memory = "Estimated weight footprint exceeds currently free VRAM on the largest single GPU plus available system RAM. A smaller quantization is recommended."
            memory_status = "Likely too large"
        elif estimate:
            memory = "Weight size is known, but free VRAM on an individual GPU could not be measured."
            memory_status = "Hardware fit unknown"
        else:
            memory = "Repository file sizes are incomplete; hardware fit cannot be estimated."
            memory_status = "Hardware fit unknown"
        context = (repo.get("modelInfo") or {}).get("contextMax")
        return {
            "format": fmt, "runtimeKind": runtime_kind, "matchingRuntimeCount": len(matching), "runtimeInstalled": installed,
            "runtimeReady": ready, "support": support, "status": status, "canLaunch": ready and bool(runtime_kind),
            "explanation": explanation, "variantBytes": size, "estimatedWeightMemoryBytes": estimate,
            "memoryStatus": memory_status, "memoryExplanation": memory, "contextMax": context,
            "contextSource": "Hugging Face config.json / tokenizer_config.json" if context else "No reliable context field found in repository config",
        }

    def hf_repo(self, repo_id: str, revision: str = "main") -> dict[str, Any]:
        result = self._hf_repo_snapshot(repo_id, revision or "main", True)
        variants = result.get("variants", [])
        if variants:
            result["compatibility"] = self._hf_compatibility(result, variants[0])
        else:
            result["compatibility"] = {"status": "No model weights detected", "canLaunch": False, "explanation": "No supported model weight files were identified in this repository."}
        result["manifestStatus"] = "Declared" if result.get("manifest") else "Not declared"
        return result

    def _hf_manifest_tasks(self, manifest: dict[str, Any], parent_revision: str, prefix: str = "components", depth: int = 0, visited: set[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
        if visited is None:
            visited = set()
        warnings: list[str] = []
        tasks: list[dict[str, Any]] = []
        if not isinstance(manifest, dict) or manifest.get("schema") not in (1, "1"):
            return [], ["Companion manifest schema is missing or unsupported; no companion files were downloaded."]
        components = manifest.get("components", [])
        if not isinstance(components, list) or len(components) > 40:
            return [], ["Manifest component list is invalid or exceeds the safety limit."]
        for index, component in enumerate(components):
            if not isinstance(component, dict):
                warnings.append(f"Component {index+1} is not an object and was skipped.")
                continue
            try:
                repo_id = self._hf_validate_repo_id(component.get("repo_id", ""))
            except Exception as exc:
                warnings.append(f"Component {index+1} skipped: {exc}")
                continue
            revision = str(component.get("revision") or parent_revision or "main")
            if len(revision) > 200 or "\\" in revision or revision.startswith("/") or ".." in pathlib.PurePosixPath(revision).parts:
                warnings.append(f"Component {repo_id} uses an unsafe revision and was skipped.")
                continue
            marker = f"{repo_id}@{revision}"
            if marker in visited:
                warnings.append(f"Circular companion reference to {marker} was skipped.")
                continue
            if depth >= 2:
                warnings.append(f"Nested manifest depth limit reached at {marker}.")
                continue
            visited.add(marker)
            snapshot = self._hf_repo_snapshot(repo_id, revision, include_manifest=True)
            available = {f["name"]: f for f in snapshot.get("files", [])}
            selectors = component.get("files") or component.get("patterns") or []
            if isinstance(selectors, str): selectors = [selectors]
            if not isinstance(selectors, list) or not selectors or len(selectors) > 100:
                warnings.append(f"Component {repo_id} has no valid explicit files/patterns and was skipped.")
                visited.discard(marker)
                continue
            selected: dict[str, dict[str, Any]] = {}
            for selector in selectors:
                if not isinstance(selector, str) or len(selector) > 300:
                    continue
                try:
                    selector_path = self._hf_validate_file_path(selector, allow_glob=True)
                except ValueError:
                    warnings.append(f"Unsafe file selector in {repo_id} was ignored.")
                    continue
                if any(ch in selector for ch in "*?["):
                    matches = [name for name in available if fnmatch.fnmatchcase(name, selector)]
                else:
                    matches = [selector] if selector in available else []
                for name in matches:
                    selected[name] = available[name]
            if selected and component.get("include_metadata", True) is not False:
                for metadata_name, metadata_info in available.items():
                    if metadata_info.get("isMetadata"):
                        selected.setdefault(metadata_name, metadata_info)
            if not selected:
                warnings.append(f"No declared files from companion repository {repo_id} matched its current revision; inspect the manifest or revision.")
                visited.discard(marker)
                continue
            role = re.sub(r"[^A-Za-z0-9_-]", "-", str(component.get("role") or "companion"))[:40]
            safe_repo = repo_id.replace("/", "__")
            task_prefix = f"{prefix}/{role}/{safe_repo}"
            task_id = f"component-{hashlib.sha1((marker + role + task_prefix).encode()).hexdigest()[:12]}"
            tasks.append({"id": task_id, "role": role, "repo": repo_id, "revision": revision, "files": list(selected.values()), "prefix": task_prefix, "required": bool(component.get("required", not component.get("optional", False))), "label": f"{role} · {repo_id}"})
            nested = snapshot.get("manifest")
            if isinstance(nested, dict):
                nested_tasks, nested_warnings = self._hf_manifest_tasks(nested, revision, task_prefix, depth + 1, visited)
                tasks.extend(nested_tasks); warnings.extend(nested_warnings)
            visited.discard(marker)
        return tasks, warnings

    def hf_plan(self, repo_id: str, revision: str = "main", variant_id: str = "", destination: str = "") -> dict[str, Any]:
        snapshot = self._hf_repo_snapshot(repo_id, revision or "main", True)
        variants = snapshot.get("variants", [])
        if not variants:
            raise ValueError("This repository has no recognizable model weight files.")
        variant = next((v for v in variants if v["id"] == variant_id), None) if variant_id else variants[0]
        if not variant:
            raise ValueError("The selected model variant is no longer present at this revision. Inspect the repository again.")
        compatibility = self._hf_compatibility(snapshot, variant)
        files_by_name = {f["name"]: f for f in snapshot.get("files", [])}
        main_names = set(variant.get("files", []))
        metadata_names = {name for name, item in files_by_name.items() if item.get("isMetadata")}
        main_files = [files_by_name[n] for n in sorted(main_names | metadata_names) if n in files_by_name]
        main_task = {"id": "main", "role": "main", "repo": snapshot["id"], "revision": revision or "main", "files": main_files, "prefix": "", "required": True, "label": f"Main model · {snapshot['id']}"}
        tasks = [main_task]
        warnings = []
        manifest = snapshot.get("manifest")
        if manifest:
            component_tasks, manifest_warnings = self._hf_manifest_tasks(manifest, revision or "main")
            tasks.extend(component_tasks); warnings.extend(manifest_warnings)
        else:
            warnings.append("No lm-manager.json dependency manifest is published. Companion weights cannot be safely inferred from filenames; only the selected variant and tokenizer/config metadata will be downloaded.")
        # Deduplicate task file URLs while retaining each task's destination prefix.
        total_files = sum(len(x["files"]) for x in tasks)
        total_bytes = sum(int(f.get("size") or 0) for task in tasks for f in task["files"])
        unknown = sum(1 for task in tasks for f in task["files"] if f.get("size") is None)
        if unknown:
            warnings.append(f"{unknown} selected file(s) have no published size. Disk-space preflight is incomplete for those files.")
        free_bytes = None
        if destination:
            try:
                dest_path = pathlib.Path(destination).expanduser().resolve()
                probe = dest_path if dest_path.exists() else dest_path.parent
                while not probe.exists() and probe != probe.parent: probe = probe.parent
                free_bytes = shutil.disk_usage(probe).free
            except Exception:
                pass
        hardware = self.hardware()
        return {
            "repo": snapshot["id"], "revision": revision or "main", "variant": variant, "modelInfo": snapshot.get("modelInfo", {}),
            "compatibility": compatibility, "tasks": tasks, "totalFiles": total_files, "totalBytes": total_bytes,
            "unknownSizeFiles": unknown, "diskFreeBytes": free_bytes,
            "diskEnough": None if free_bytes is None or not total_bytes or unknown else free_bytes >= int(total_bytes * 1.05),
            "warnings": warnings, "hardware": {"ramAvailable": hardware.get("ramAvailable"), "gpus": hardware.get("gpus", [])},
            "manifestDeclared": bool(manifest),
        }

    def hf_start_plan_download(self, repo_id: str, revision: str, variant_id: str, destination: str, task_ids: list[str] | None = None) -> dict[str, Any]:
        destination = str(destination or "").strip()
        if not destination:
            raise ValueError("Choose a destination folder before downloading.")
        selected_path = pathlib.Path(destination).expanduser().resolve()
        # Rebuild the plan server-side; never trust file paths supplied by the browser.
        plan = self.hf_plan(repo_id, revision or "main", variant_id, destination)
        selected = set(task_ids or [x["id"] for x in plan["tasks"]])
        selected.add("main")
        tasks = [x for x in plan["tasks"] if x["id"] in selected]
        if len(tasks) == 0 or tasks[0]["id"] != "main":
            raise ValueError("The main model weight task must remain selected.")
        total_files = sum(len(x["files"]) for x in tasks)
        total_bytes = sum(int(f.get("size") or 0) for task in tasks for f in task["files"])
        if total_files > 600:
            raise ValueError("Resolved install contains more than 600 files; narrow the repository variant or manifest.")
        selected_path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(selected_path)
        if total_bytes and usage.free < int(total_bytes * 1.05):
            raise ValueError(f"Not enough disk space. Required about {total_bytes/1024**3:.2f} GiB plus 5% headroom; available {usage.free/1024**3:.2f} GiB.")
        summary = {"repo": repo_id, "revision": revision or "main", "variant": plan["variant"]["label"],
                   "createdAt": now_stamp(), "components": len(tasks) - 1}
        return self.downloads.start(tasks, selected_path, summary)

    def hf_start_download(self, repo_id: str, revision: str, files: list[str], destination: str) -> dict[str, Any]:
        """Manual file selection uses the same resumable engine as resolved packages."""
        repo_id = self._hf_validate_repo_id(repo_id)
        if not isinstance(files, list) or not files or len(files) > 500:
            raise ValueError("Select between 1 and 500 repository files")
        for name in files:
            self._hf_validate_file_path(str(name))
        if not str(destination or "").strip():
            raise ValueError("Choose a destination folder before downloading.")
        dest = pathlib.Path(destination).expanduser().resolve()
        # Size and SHA-256 come from the Hub's own listing, never from the browser, so every
        # file (resumed or not) is verified; names the repository does not have are refused.
        listing = {f["name"]: f for f in self._hf_repo_snapshot(repo_id, revision or "main", False).get("files", [])}
        unknown = [str(n) for n in files if str(n) not in listing]
        if unknown:
            raise ValueError("These files are not in the repository: " + ", ".join(unknown[:5]))
        dest.mkdir(parents=True, exist_ok=True)
        task = {"id": "main", "repo": repo_id, "revision": revision or "main", "prefix": "", "role": "main",
                "files": [{"name": str(n), "size": listing[str(n)].get("size"), "sha256": listing[str(n)].get("sha256") or None} for n in files]}
        summary = {"repo": repo_id, "revision": revision or "main", "variant": f"{len(files)} selected file(s)",
                   "createdAt": now_stamp(), "components": 0}
        return self.downloads.start([task], dest, summary)

    def _register_completed_download(self, job: dict[str, Any], base: pathlib.Path) -> None:
        """Called by ModelDownloads when a job finishes: index the folder and create a profile."""
        roots = self.state.setdefault("modelRoots", [])
        if str(base) not in roots:
            roots.append(str(base))
        self._save_state()
        self.scan_global_library()
        self._register_downloaded_pack(job, base)
        self._save_state()

    def _startup_recovery(self) -> None:
        """Resume work that a crash or force exit interrupted, and prepare Basalt dependencies."""
        # Each step runs on its own so one failure cannot skip the others.
        try:
            resumed = self.downloads.recover()
            if resumed:
                self._log(f"Startup recovery resumed {resumed} interrupted download(s)")
        except Exception as exc:
            self._log(f"StrataManager._startup_recovery: resuming downloads failed: {exc}\n{traceback.format_exc()}", "WARN")
        for runtime in list(self.state.get("runtimes", [])):
            try:
                if runtime.get("kind") == "basalt" and pathlib.Path(runtime.get("path", "")).is_file():
                    self._auto_prepare_basalt(runtime)
            except Exception as exc:
                self._log(f"StrataManager._startup_recovery: Basalt preparation for {runtime.get('path')} failed: {exc}", "WARN")

    def active_transfers(self) -> bool:
        """True while any download, runtime install or dependency setup is still working."""
        if self.downloads.any_running() or self.conversations.any_running() or self.performance_lab.is_running() or self.optimization.status().get("running"):
            return True
        with self.runtime_update_lock:
            if any(j.get("status") in {"queued", "running"} for j in self.runtime_update_jobs.values()):
                return True
        return self.basalt_setup.any_running()

    # WHY LONG: maps three job kinds onto one row shape; each block is the mapping for one kind
    def downloads_overview(self) -> dict[str, Any]:
        """One list for the Downloads page: model downloads, engine installs and Basalt setup."""
        items: list[dict[str, Any]] = []
        for job in self.downloads.public_jobs(50):
            if job.get("running"):
                actions = ["pause", "cancel"]
            else:
                actions = (["resume"] if job.get("resumable") else []) + ["remove"]
            items.append({"kind": "hf", "id": job["id"], "title": job.get("repo", ""), "subtitle": job.get("variant", ""),
                          "status": job.get("status"), "percent": job.get("percent", 0), "bytes": job.get("bytes", 0),
                          "totalBytes": job.get("totalBytes", 0), "speed": job.get("speedBytesPerSecond", 0),
                          "eta": job.get("etaSeconds"), "message": job.get("message", ""), "current": job.get("currentFile", ""),
                          "destination": job.get("destination", ""), "createdAt": job.get("createdAt", ""),
                          "partialBytes": job.get("partialBytes", 0), "running": job.get("running", False),
                          "completed": job.get("completed", 0), "total": job.get("total", 0),
                          "actions": actions, "files": (job.get("fileProgress") or [])[-6:],
                          "createdProfile": job.get("createdProfile"), "warning": job.get("registrationWarning", "")})
        for job in self.public_runtime_update_jobs(20):
            label = "Basalt" if job.get("project") == "basalt" else "Strata Q4-Lite"
            items.append({"kind": "runtime-update", "id": job["id"], "title": f"{label} {job.get('tag') or ''}".strip(),
                          "subtitle": job.get("asset", ""), "status": job.get("status"), "percent": job.get("percent", 0),
                          "bytes": job.get("bytes", 0), "totalBytes": job.get("totalBytes", 0), "speed": job.get("speedBytesPerSecond", 0),
                          "eta": job.get("etaSeconds"), "message": job.get("message", ""), "current": "",
                          "destination": job.get("path", ""), "createdAt": job.get("createdAt", ""),
                          "running": job.get("status") in {"queued", "running"},
                          "actions": ["retry"] if job.get("status") == "error" else []})
        for runtime in self.state.get("runtimes", []):
            if runtime.get("kind") != "basalt" or runtime.get("dependencyStatus") not in {"Preparing", "Failed"}:
                continue
            running = bool(self.runtime_setup_jobs.get(runtime.get("id"), {}).get("running"))
            status = "downloading" if running else ("error" if runtime.get("dependencyStatus") == "Failed" else "interrupted")
            items.append({"kind": "runtime-setup", "id": runtime.get("id"), "title": f"Basalt {runtime.get('version') or ''} dependencies".replace("  ", " "),
                          "subtitle": "Python environment, requirements and CUDA 13 libraries", "status": status,
                          "percent": runtime.get("setupProgress", 0), "bytes": 0, "totalBytes": 0, "speed": 0, "eta": None,
                          "message": runtime.get("setupMessage", ""), "current": "",
                          "destination": runtime.get("envPath") or runtime.get("root", ""), "createdAt": "",
                          "running": running, "actions": [] if running else ["retry"],
                          "log": [str(x) for x in (runtime.get("setupLog") or [])[-30:]]})
        items.sort(key=lambda x: (not x["running"], str(x.get("createdAt") or "")), reverse=False)
        return {"items": items, "partialBytes": self.downloads.partial_bytes(), "autoResume": True}

    def downloads_action(self, kind: str, item_id: str, action: str) -> dict[str, Any]:
        if kind == "hf":
            return {"job": self.downloads.control(item_id, action)}
        if kind == "all" and action == "clear-finished":
            self.downloads.clear_finished()
            return {"ok": True}
        if action != "retry":
            raise ValueError("Unknown download action")
        if kind == "runtime-setup":
            runtime = self.runtime_by_id(item_id)
            if runtime:
                runtime["dependencyStatus"] = "Not installed"
            return {"setup": self.start_runtime_setup(item_id)}
        if kind == "runtime-update":
            job = self.runtime_update_jobs.get(item_id)
            if not job:
                raise ValueError("Update job not found")
            return {"job": self.start_runtime_update(job.get("project", ""))}
        raise ValueError("Unknown download type")

    def _register_downloaded_pack(self, job: dict[str, Any], base: pathlib.Path) -> None:
        """Index a completed package and create a profile only for directly loadable packs."""
        curated = self.catalog.completed_profile(job, base)
        if curated:
            saved = self.save_profile(curated)
            job["createdProfile"] = {"id": saved["Id"], "name": saved["Name"], "runtimeKind": saved["RuntimeKind"], "model": saved["Model"]}
            return
        records = job.get("files", [])
        main = next((x for x in records if x.get("role") == "main" and runtime_for_model(x.get("path", ""))
                     and not re.search(r"(?i)(mtp|vision|loop)", pathlib.Path(x.get("path", "")).name)), None)
        if not main:
            return
        model_path = pathlib.Path(main["path"]).resolve()
        existing = {"Id": str(uuid.uuid4()), "Name": model_path.stem, "Model": str(model_path)}
        result = self.scan_model_folder(str(base), existing)
        profile = result["profile"]
        profile["Model"] = str(model_path)
        profile["Name"] = model_path.stem
        for record in records:
            if not record.get("role") or record.get("role") == "main":
                continue
            role = str(record.get("role", "")).lower()
            component_path = pathlib.Path(record.get("path", "")).resolve()
            if not component_path.is_file():
                continue
            if any(key in role for key in ("mtp", "draft", "speculative")): profile["Mtp"] = str(component_path)
            elif "vision" in role: profile["Vision"] = str(component_path)
            elif "loop" in role or "adapter" in role: profile["Loop"] = str(component_path)
            elif any(key in role for key in ("ple", "lookup", "ngram", "n-gram")): profile["Ple"] = str(component_path)
        saved = self.save_profile(profile)
        job["createdProfile"] = {"id": saved.get("Id"), "name": saved.get("Name"), "runtimeKind": saved.get("RuntimeKind"), "model": saved.get("Model")}

    def hf_set_token(self, token: str) -> dict[str, Any]:
        token=token.strip()
        if token:
            # Validate before accepting; never echo or log the secret.
            who=self.hf_request("https://huggingface.co/api/whoami-v2",token)
            self.hf_token=token
            self.state["hfTokenConfigured"]=True
            persisted=self._save_hf_token(token)
            self.state["hfAccount"]=(who.get("name") or who.get("fullname") or "Authenticated account")
        else:
            self.hf_token=""
            self._hf_token_path().unlink(missing_ok=True)
            persisted=False
            self.state["hfTokenConfigured"]=False
            self.state["hfAccount"]=""
        self._save_state()
        return {"configured":bool(self.hf_token),"account":self.state.get("hfAccount", ""),"persistence":"Encrypted with Windows DPAPI for this Windows account" if self.hf_token and os.name == "nt" and persisted else "Session only; re-enter after restarting the manager"}

    def _strata_cuda_preference(self) -> tuple[str, str]:
        """Choose the official Q4-Lite CUDA build from the installed NVIDIA driver."""
        tool = self._nvidia_smi()
        if not tool:
            return "cuda12", "NVIDIA driver version unavailable; choosing the broader CUDA 12 build"
        try:
            cp = subprocess.run([tool, "--query-gpu=driver_version", "--format=csv,noheader"],
                                capture_output=True, text=True, timeout=8,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            versions = [x.strip() for x in cp.stdout.splitlines() if re.match(r"^\d+\.", x.strip())]
            if not versions:
                return "cuda12", "NVIDIA driver version unavailable; choosing CUDA 12"
            numeric = max((tuple(int(v) for v in re.findall(r"\d+", x)[:3]) for x in versions), default=(0, 0, 0))
            if numeric >= (580, 0, 0):
                return "cuda13", f"Detected NVIDIA driver {'.'.join(map(str, numeric))}; selecting CUDA 13"
            return "cuda12", f"Detected NVIDIA driver {'.'.join(map(str, numeric))}; selecting CUDA 12"
        except Exception as exc:
            return "cuda12", f"Could not read NVIDIA driver version ({exc}); selecting CUDA 12"

    def _recommended_runtime_asset(self, project: str, assets: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
        if project in {"strata", "strata-nemochonk"}:
            preference, reason = self._strata_cuda_preference()
            prefix = "strata-q4-lite-" if project == "strata" else "strata-nemochonk-"
            candidates = [a for a in assets if str(a.get("name", "")).lower().startswith(prefix)
                          and "windows-x86_64" in str(a.get("name", "")).lower()
                          and str(a.get("name", "")).lower().endswith(".tar.gz")
                          and "cuda-" in str(a.get("name", "")).lower()]
            selected = next((a for a in candidates if preference in str(a.get("name", "")).lower()), None)
            if not selected and candidates:
                selected = next((a for a in candidates if "cuda12" in str(a.get("name", "")).lower()), candidates[0])
                reason += "; preferred CUDA variant was unavailable, using the available Windows build"
            if not selected:
                reason = f"No Windows x86-64 {prefix.rstrip('-')} CUDA archive was found in this release"
        elif project == "basalt":
            selected = next((a for a in assets if "windows-x64" in str(a.get("name", "")).lower()
                             and str(a.get("name", "")).lower().endswith(".zip")), None)
            reason = "Selected the official Windows x64 Basalt release archive" if selected else "No official Windows x64 Basalt archive was found in the latest release"
        elif project == "magnitude":
            selected = next((a for a in assets if a.get("name") == "magnitude-cli-only-windows-x64-msvc.tar.gz"), None)
            reason = "Official Magnitude Windows x64 CLI-only archive" if selected else "No Windows x64 CLI-only archive found"
        else:
            raise ValueError("Unknown runtime project")
        if selected:
            has_digest = bool(re.fullmatch(r"sha256:[a-fA-F0-9]{64}", str(selected.get("digest") or "")))
            has_sums = any(str(a.get("name", "")).lower() in {"sha256sums.txt", "sha256sum.txt", "checksums.txt"} for a in assets)
            if not (has_digest or has_sums):
                reason += "; publisher SHA-256 is not available, automatic installation will be blocked"
        return selected, reason

    @staticmethod
    def _has_publisher_digest(asset: dict[str, Any], assets: list[dict[str, Any]]) -> bool:
        return bool(re.fullmatch(r"sha256:[a-fA-F0-9]{64}", str(asset.get("digest") or ""))) or any(
            str(a.get("name", "")).lower() in {"sha256sums.txt", "sha256sum.txt", "checksums.txt"} for a in assets)

    @staticmethod
    def _strata_control_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Strata's server component for Windows x64, newest version (strata-control-<v>-windows-x86_64.zip)."""
        found = []
        for asset in assets:
            match = re.fullmatch(r"strata-control-(\d+(?:\.\d+)+)-windows-x86_64\.zip", str(asset.get("name", "")).lower())
            if match:
                found.append((tuple(int(x) for x in match.group(1).split(".")), asset))
        return max(found, key=lambda x: x[0])[1] if found else None

    def _github_json(self, url: str, timeout: int = 25) -> dict[str, Any]:
        """GitHub API request with GitHub-specific failure messages (not Hugging Face wording)."""
        req = urllib.request.Request(url, headers={"User-Agent": f"LocalInferenceManager/{APP_VERSION}",
                                                   "Accept": "application/vnd.github+json",
                                                   "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and str(exc.headers.get("X-RateLimit-Remaining", "")) == "0":
                reset = str(exc.headers.get("X-RateLimit-Reset", ""))
                when = time.strftime("%H:%M", time.localtime(int(reset))) if reset.isdigit() else "later"
                raise ValueError(f"GitHub's anonymous API limit was reached on this network. Try again after {when}, or open the official releases page directly.") from exc
            if exc.code == 404:
                raise ValueError("The official GitHub release repository could not be found.") from exc
            raise ValueError(f"GitHub returned HTTP {exc.code} while checking the official release.") from exc
        except urllib.error.URLError as exc:
            raise ValueError(f"Could not reach GitHub to check the official release: {exc.reason}") from exc

    def github_updates(self, force: bool = False) -> dict[str, Any]:
        projects = {"strata": "Niko1221/Strata", "strata-nemochonk": "Niko1221/Strata", "basalt": "jesdga95/basalt", "magnitude": "magnitudedev/magnitude"}
        result: dict[str, Any] = {}
        managed_root = self.root / "managed-runtimes"
        # Only an explicit "Check" re-probes every engine (3 subprocesses each); a plain read must not.
        if force:
            self.rescan_runtimes()
        for key, repo in projects.items():
            try:
                cached = self._release_cache.get(key)
                if cached and not force and time.monotonic() - cached[0] < self._release_cache_ttl:
                    data = cached[1]
                else:
                    release_url = "https://api.github.com/repos/" + repo + "/releases/"
                    if key == "magnitude":
                        data = self._github_json(release_url + "tags/" + urllib.parse.quote("@magnitudedev/cli@0.3.44", safe=""))
                    else:
                        data = self._github_json(release_url + "latest")
                    if key == "strata" and not any(str(a.get("name", "")).startswith("strata-q4-lite-") for a in data.get("assets", [])):
                        data = self._github_json(release_url + "tags/v0.2.34")
                    self._release_cache[key] = (time.monotonic(), data)
                assets = []
                for a in data.get("assets", []):
                    assets.append({"id": a.get("id"), "name": a.get("name"), "size": a.get("size"),
                                   "url": a.get("browser_download_url"), "contentType": a.get("content_type"),
                                   "digest": a.get("digest") or ""})
                recommended, reason = self._recommended_runtime_asset(key, assets)
                kind = "strata-q4-lite" if key == "strata" else key
                companion = self._strata_control_asset(assets) if kind in STRATA_KINDS else None
                installed = []
                for runtime in self.state.get("runtimes", []):
                    runtime_path = pathlib.Path(runtime.get("path", ""))
                    if runtime.get("kind") == kind and runtime_path.is_file():
                        installed.append({"version": runtime.get("version", "Unknown"), "path": str(runtime_path),
                                          "serverReady": kind not in STRATA_KINDS or StrataServer.find_control(str(runtime_path)) is not None,
                                          "managed": self._is_managed_runtime_path(str(runtime_path)),
                                          "active": runtime.get("id") == self.state.get("activeRuntimeId"),
                                          "ready": bool(runtime.get("ready")), "status": runtime.get("status", "Detected")})
                version_dir = managed_root / key / re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("tag_name") or "latest")).strip(".-_")
                if key == "magnitude":
                    version_match = re.search(r"(\d+\.\d+\.\d+)$", str(data.get("tag_name") or ""))
                    if version_match:
                        version_dir = managed_root / key / "cli" / version_match.group(1)
                managed_exes = find_executables(version_dir, kind + ".exe")
                # A managed Strata engine counts as installed only with its server component beside it.
                already_installed = bool(managed_exes) and (kind not in STRATA_KINDS or any(StrataServer.find_control(str(x)) for x in managed_exes))
                # Strata tags its repo (v0.2.29) differently from the engine it ships
                # (strata-q4-lite-0.1.77-...), so accept either version as "latest".
                latest_versions = {re.sub(r"^[vV]", "", str(data.get("tag_name") or ""))}
                asset_version = re.search(r"(\d+\.\d+\.\d+)", str((recommended or {}).get("name", "")))
                if asset_version:
                    latest_versions.add(asset_version.group(1))
                if key == "magnitude" and version_match:
                    latest_versions.add(version_match.group(1))
                latest_versions.discard("")
                up_to_date = any(re.sub(r"^[vV]", "", str(i.get("version", ""))) in latest_versions and i.get("ready") and i.get("serverReady") for i in installed)
                # A managed engine without its server component still needs the install step.
                up_to_date = up_to_date and not any(i.get("managed") and not i.get("serverReady") for i in installed)
                result[key] = {"repo": repo, "tag": data.get("tag_name"), "name": data.get("name"), "upToDate": up_to_date,
                               "publishedAt": data.get("published_at"), "url": data.get("html_url"),
                               "body": (data.get("body") or "")[:12000], "assets": assets,
                               "recommendedAsset": recommended, "selectionReason": reason,
                               "installed": installed, "alreadyInstalled": already_installed,
                               "canAutoInstall": bool(recommended and self._has_publisher_digest(recommended, assets) and (kind not in STRATA_KINDS or (companion and self._has_publisher_digest(companion, assets)))),
                               "companionAsset": companion,
                               "installRoot": str(managed_root / key), "ok": True}
            except Exception as exc:
                result[key] = {"repo": repo, "ok": False, "error": str(exc)}
                self._log(f"Update check failed for {repo}: {exc}", "WARN")
        return result

    def public_runtime_update_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.runtime_update_lock:
            jobs = list(self.runtime_update_jobs.values())[-limit:]
            fields = ("id", "project", "tag", "asset", "status", "stage", "message", "percent",
                      "bytes", "totalBytes", "speedBytesPerSecond", "etaSeconds", "path", "runtimeId",
                      "alreadyInstalled", "needsRestart", "createdAt", "updatedAt", "error")
            return [{k: v for k, v in job.items() if k in fields} for job in jobs]

    def update_all_runtimes(self) -> dict[str, Any]:
        """Install every runtime that is missing or outdated. No file selection is involved."""
        catalogue = self.github_updates()
        started, skipped = [], []
        for project in ("strata", "strata-nemochonk", "basalt", "magnitude"):
            info = catalogue.get(project, {})
            if not info.get("ok"):
                skipped.append({"project": project, "reason": info.get("error", "Release check failed")})
            elif info.get("alreadyInstalled") or info.get("upToDate"):
                skipped.append({"project": project, "reason": "Already up to date"})
            elif not info.get("canAutoInstall"):
                skipped.append({"project": project, "reason": "No verifiable SHA-256 from the publisher"})
            else:
                try:
                    started.append(self.start_runtime_update(project))
                except Exception as exc:
                    skipped.append({"project": project, "reason": str(exc)})
        return {"started": started, "skipped": skipped}

    def start_runtime_update(self, project: str) -> dict[str, Any]:
        project = str(project or "").lower()
        if project not in {"strata", "strata-nemochonk", "basalt", "magnitude"}:
            raise ValueError("Choose a supported runtime project")
        with self.runtime_update_lock:
            existing = next((j for j in self.runtime_update_jobs.values()
                             if j.get("project") == project and j.get("status") in {"queued", "running"}), None)
            if existing:
                return {k: v for k, v in existing.items() if not str(k).startswith("_")}
        release = self.github_updates().get(project, {})
        if not release.get("ok"):
            raise ValueError(release.get("error") or "Could not inspect the official GitHub release")
        asset = release.get("recommendedAsset")
        if not asset:
            raise ValueError(release.get("selectionReason") or "No compatible Windows runtime asset was found")
        if not release.get("canAutoInstall"):
            raise ValueError("The official release is missing a file Strata needs (its server component) or a verifiable SHA-256 digest. Automatic installation is blocked to protect the runtime directory.")
        job_id = uuid.uuid4().hex
        job = {"id": job_id, "project": project, "tag": release.get("tag"), "asset": asset.get("name"),
               "status": "queued", "stage": "queued", "message": "Preparing automatic runtime installation",
               "percent": 0.0, "bytes": 0, "totalBytes": int(asset.get("size") or 0),
               "speedBytesPerSecond": 0.0, "etaSeconds": None, "path": "", "runtimeId": "",
               "alreadyInstalled": False, "needsRestart": False, "createdAt": now_stamp(), "updatedAt": now_stamp(),
               "error": "", "_rateAt": time.monotonic(), "_rateBytes": 0}
        with self.runtime_update_lock:
            running = next((j for j in self.runtime_update_jobs.values()
                            if j.get("project") == project and j.get("status") in {"queued", "running"}), None)
            if running:  # a second click arrived while the release was being inspected
                return {k: v for k, v in running.items() if not str(k).startswith("_")}
            self.runtime_update_jobs[job_id] = job
        self._log(f"Automatic {project} update queued: release={job['tag']} asset={job['asset']}")
        thread = threading.Thread(target=self._runtime_update_worker, args=(job_id, release, asset), daemon=True, name=f"runtime-update-{project}")
        thread.start()
        return {k: v for k, v in job.items() if not str(k).startswith("_")}

    def _runtime_update_worker(self, job_id: str, release: dict[str, Any], asset: dict[str, Any]) -> None:
        job = self.runtime_update_jobs.get(job_id)
        if not job:
            return
        project = job["project"]
        kind = "strata-q4-lite" if project == "strata" else project
        old_active = self.runtime_by_id(self.state.get("activeRuntimeId"))
        old_active_id = old_active.get("id") if old_active and old_active.get("kind") == kind else ""
        def progress(update: dict[str, Any]) -> None:
            with self.runtime_update_lock:
                job.update(update)
                job["status"] = "running"
                job["message"] = str(update.get("message") or update.get("stage") or "Installing runtime")
                downloaded = int(update.get("bytes", job.get("bytes", 0)) or 0)
                now = time.monotonic(); prev_at = float(job.get("_rateAt", now)); prev_bytes = int(job.get("_rateBytes", downloaded))
                elapsed = now - prev_at
                if elapsed >= 0.75:
                    instant = max(0.0, (downloaded - prev_bytes) / elapsed)
                    old_rate = float(job.get("speedBytesPerSecond", 0) or 0)
                    job["speedBytesPerSecond"] = instant if not old_rate else old_rate * 0.6 + instant * 0.4
                    job["_rateAt"] = now; job["_rateBytes"] = downloaded
                total = int(job.get("totalBytes", 0) or 0); rate = float(job.get("speedBytesPerSecond", 0) or 0)
                if total and rate > 0: job["etaSeconds"] = max(0, int((total - downloaded) / rate))
                job["updatedAt"] = now_stamp()
                stage = str(update.get("stage") or "")
                bucket = int(float(job.get("percent", 0) or 0) // 10)
                if stage and stage != job.get("_lastLoggedStage"):
                    job["_lastLoggedStage"] = stage
                    detail = str(job.get('message', ''))
                    self._log(f"{project} updater [{job_id[:8]}]: {stage}" + (f" — {detail}" if detail and detail != stage else ""))
                elif bucket > int(job.get("_lastLoggedBucket", -1)):
                    job["_lastLoggedBucket"] = bucket
                    self._log(f"{project} updater [{job_id[:8]}]: {float(job.get('percent', 0)):.0f}% ({downloaded}/{total or 'unknown'} bytes)")
        try:
            managed_root = self.root / "managed-runtimes"
            progress({"stage": "downloading", "message": "Downloading the recommended Windows runtime"})
            result = install_runtime_release(project, release, asset, managed_root, progress)
            companion = release.get("companionAsset")
            control_dir = pathlib.Path(result["root"]) / "control"
            if kind in STRATA_KINDS and companion and not StrataServer.find_control(result["path"]):
                with self.runtime_update_lock:
                    job.update({"asset": f"{job.get('asset')} + {companion.get('name')}", "bytes": 0,
                                "totalBytes": int(companion.get("size") or 0), "percent": 0.0, "_rateBytes": 0})
                progress({"stage": "installing Strata's server component", "message": "Downloading Strata's server component"})
                install_runtime_release("strata-control", release, companion, managed_root, progress, destination=control_dir)
                self._log(f"Strata server component installed: {control_dir}")
            if self.state_path.is_file():
                self.backup_file(self.state_path, f"{project}-runtime-update")
            runtime = self.add_runtime(result["path"], kind, persist=False)
            runtime["managedByApp"] = True
            runtime["managedRoot"] = str(result["root"])
            runtime["releaseTag"] = str(release.get("tag") or release.get("tag_name") or "")
            runtime["verifiedSha256"] = result.get("sha256", "")
            runtime["version"] = runtime.get("version") if runtime.get("version") != "Unknown" else runtime["releaseTag"]
            was_running = bool(self.proc and self.proc.poll() is None)
            if not was_running:
                # Move only profiles pinned to the previous active version (or
                # profiles without an explicit runtime); external custom pins stay intact.
                for profile in self.state.get("profiles", []):
                    if profile.get("RuntimeKind") == kind and (profile.get("RuntimeId") in {"", old_active_id}):
                        profile["RuntimeId"] = runtime["id"]
                if not old_active or old_active.get("kind") == kind:
                    self.state["activeRuntimeId"] = runtime["id"]
                if kind == "strata-q4-lite" and self.state.get("activeRuntimeId") == runtime["id"]:
                    self.state["enginePath"] = runtime["path"]
                    self.inspect_engine()
            self._save_state()
            if kind == "basalt" and runtime.get("ready") and runtime.get("dependencyStatus") != "Installed":
                try:
                    setup = self.start_runtime_setup(runtime["id"])
                    self._log(f"Basalt dependency setup started for managed release {runtime.get('releaseTag')}: {setup.get('message')}")
                except Exception as exc:
                    runtime["setupMessage"] = f"Runtime installed; dependency setup needs attention: {exc}"
                    self._save_state()
            with self.runtime_update_lock:
                job.update({"status": "complete", "stage": "complete", "message": "Verified runtime installed and registered. Existing installations were left untouched.",
                            "percent": 100.0, "path": result["path"], "runtimeId": runtime["id"],
                            "alreadyInstalled": bool(result.get("alreadyInstalled")), "needsRestart": was_running,
                            "updatedAt": now_stamp()})
            self._log(f"Automatic {project} update complete: {result['path']} sha256={result.get('sha256', 'previously-installed')}")
        except Exception as exc:
            with self.runtime_update_lock:
                job.update({"status": "error", "stage": "failed", "message": str(exc), "error": str(exc), "updatedAt": now_stamp()})
            self._log(f"Automatic {project} update failed: {exc}\n{traceback.format_exc()}", "ERROR")

    def diagnostic_report(self) -> dict[str, Any]:
        """Support bundle with credentials, tokens and user-profile paths redacted."""
        state = self.app_state()
        try:
            log_lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
        except OSError:
            log_lines = []
        sections = {
            "runtimes": state.get("runtimes", []),
            "activeRuntimeId": state.get("activeRuntimeId", ""),
            "engine": state.get("engine", {}),
            "profiles": state.get("profiles", []),
            "server": state.get("server", {}),
            "integrations": state.get("integrations", {}),
            "apiRouter": state.get("apiRouter", {}),
            "hardware": state.get("hardware", {}),
            "backups": state.get("backups", []),
            "hfTokenConfigured": bool(state.get("hfTokenConfigured", False)),
        }
        return build_report({"name": APP_NAME, "version": APP_VERSION, "root": str(self.root)}, sections, log_lines)

    def start_performance_benchmark(self, options: dict[str, Any]) -> dict[str, Any]:
        status = self.server_status()
        if not status.get("running") or not status.get("ready"):
            raise ValueError("Start an inference model and wait until its API is ready before benchmarking")
        if status.get("paused"):
            raise ValueError("Resume the inference server before benchmarking")
        profile = self.active_runtime_profile() or {}
        runtime = self.runtime_by_id(profile.get("RuntimeId")) or self.runtime_by_id(self.state.get("activeRuntimeId")) or {}
        context = {
            "profileName": profile.get("Name") or status.get("profileName") or status.get("modelId"),
            "modelPath": profile.get("Model") or status.get("modelPath") or "",
            "runtimeKind": profile.get("RuntimeKind") or status.get("runtimeKind") or runtime.get("kind", "unknown"),
            "runtimeName": runtime.get("name", ""),
            "contextMax": safe_int(profile.get("ContextMax"), 0, 0, 2097152),
            "contextConfigured": safe_int(profile.get("Context"), 0, 0, 2097152),
            "configuration": {
                "context": profile.get("Context"), "contextMax": profile.get("ContextMax"),
                "kv": profile.get("Kv"), "mtp": bool(profile.get("Mtp")),
                "spec": profile.get("Spec"), "vision": bool(profile.get("Vision")),
                "loop": bool(profile.get("Loop")), "resourceMode": profile.get("ResourceMode", "balanced"),
                "trialCpuCap": (self.server_data or {}).get("trialCpuCap"),
            },
        }
        return self.performance_lab.start(status["baseUrl"], status["modelId"], context, options)

    def optimization_target(self) -> dict[str, Any]:
        data = self.server_data or {}
        if not self.proc or self.proc.poll() is not None or not data.get("ready") or not self.job.handle or data.get("runtimeKind") == "magnitude":
            return {}
        return {"generation": data.get("startEpoch"), "cpuCap": data.get("limits", {}).get("cpuCap"),
                "model": data.get("profileName"), "runtimeKind": data.get("runtimeKind")}

    def apply_trial_cpu(self, generation: float, cap: int) -> None:
        with self.lock:
            if self.optimization_target().get("generation") != generation:
                raise ValueError("The active engine changed during the comparison")
            message = self.job.update(cap)
            if not message.startswith("CPU hard cap"):
                raise RuntimeError(message)
            self.server_data["jobMessage"] = message
            self.server_data["trialCpuCap"] = cap
            self._refresh_caps()

    def app_state(self) -> dict[str, Any]:
        with self.lock:
            p = self.profile()
            if not self.state.get("modelRoots"):
                self.state["modelRoots"] = self.default_model_roots()
            runtimes = self.runtime_summaries()
            # The summary owns "launchReady"; reading it here keeps the badge and the list in agreement.
            active_runtime = next((r for r in runtimes if r.get("id") == self.state.get("activeRuntimeId", "")), None)
            return {"app": {"name": APP_NAME, "version": APP_VERSION, "root": str(self.root)}, "engine": self.engine_summary(), "runtimes": runtimes, "activeRuntimeId": self.state.get("activeRuntimeId", ""), "activeRuntime": {key: active_runtime.get(key) for key in ACTIVE_RUNTIME_FIELDS} if active_runtime else None, "profiles": self.state.get("profiles", []), "selectedProfileId": self.state.get("selectedProfileId", ""), "profile": p, "server": self.server_status(), "hardware": self.hardware(), "resourcePresets": RESOURCE_PRESETS, "integrations": self.integrations_status(), "apiRouter": self.router_status(), "backups": self.list_backups()[:30], "quickstartAvailable": bool(any(isinstance(x, dict) and x.get("Id") and x.get("Model") for x in self.state.get("profiles", []))), "capabilities": self.engine_info.get("flags", []), "modelRoots": self.state.get("modelRoots", []), "libraryModels": self.state.get("libraryCache", []), "libraryScannedAt": self.state.get("libraryScannedAt", ""), "libraryScanCount": self.state.get("libraryScanCount", 0), "restoreNotice": self.state.get("restoreNotice", ""), "hfTokenConfigured": bool(self.state.get("hfTokenConfigured", False)), "hfAccount": self.state.get("hfAccount", ""), "hfDownloadJobs": self.downloads.public_jobs(10), "runtimeUpdateJobs": self.public_runtime_update_jobs(10)}

    def select_profile(self, profile_id: str) -> dict[str, Any]:
        profile = self.profile(profile_id)
        if not profile:
            raise ValueError("Profile not found")
        runtime = self.runtime_by_id(profile.get("RuntimeId"))
        with self.lock:
            self.state["selectedProfileId"] = self.state["lastProfileId"] = profile["Id"]
            if runtime:
                self.state["activeRuntimeId"] = runtime["id"]
                if runtime.get("kind") == "strata-q4-lite":
                    self.state["enginePath"] = runtime["path"]
        if runtime and runtime.get("kind") == "strata-q4-lite":
            self.inspect_engine()
        self._save_state()
        return {"profile": profile, "state": self.app_state()}

    def delete_profile(self, profile_id: str) -> dict[str, Any]:
        with self.lock:
            self.state["profiles"] = [p for p in self.state.get("profiles", []) if p.get("Id") != profile_id]
            remaining = [p.get("Id") for p in self.state["profiles"] if p.get("Model")]
            last = self.state.get("lastProfileId")
            if self.state.get("selectedProfileId") == profile_id:
                self.state["selectedProfileId"] = last if last in remaining else (remaining[0] if remaining else "")
            if last == profile_id:
                self.state["lastProfileId"] = self.state.get("selectedProfileId", "")
        self._save_state()
        return {"state": self.app_state()}

    def quickstart_profile(self) -> dict[str, Any]:
        last = self.state.get("lastProfileId") or self.state.get("selectedProfileId")
        profile = (self.profile(last) if last else None) or next((x for x in self.state.get("profiles", []) if x.get("Model")), None)
        if not profile:
            raise ValueError("No last-used model profile is saved")
        self.state["selectedProfileId"] = profile["Id"]
        self._save_state()
        self._log(f"Quick start selected saved profile '{profile.get('Name')}' ({profile.get('Id')})")
        return {"profile": profile, "state": self.app_state()}

    def remove_runtime(self, runtime_id: str) -> dict[str, Any]:
        with self.lock:
            running = self.server_data and self.server_data.get("runtimeId") == runtime_id and self.proc and self.proc.poll() is None
            if running:
                raise ValueError("Stop the runtime before removing it")
            self.state["runtimes"] = [x for x in self.state.get("runtimes", []) if x.get("id") != runtime_id]
            if self.state.get("activeRuntimeId") == runtime_id:
                self.state["activeRuntimeId"] = ""
        self._save_state()
        return {"state": self.app_state()}

    def _openable_folders(self) -> list[pathlib.Path]:
        """Folders the UI may ask Explorer to open: app data, model folders and download destinations."""
        folders = [self.root] + [pathlib.Path(str(x)) for x in self.state.get("modelRoots", [])]
        for profile in self.state.get("profiles", []):
            if profile.get("Model"):
                folders.append(pathlib.Path(str(profile["Model"])).parent)
        folders += [pathlib.Path(str(x["destination"])) for x in self.downloads_overview()["items"] if x.get("destination")]
        return folders

    def open_folder(self, path: str) -> dict[str, Any]:
        """Open a folder in Explorer. A file path would be executed by startfile, so only known folders are allowed."""
        target = pathlib.Path(path or self.root).expanduser().resolve()
        if not target.is_dir():
            raise ValueError("Folder does not exist")
        allowed = []
        for folder in self._openable_folders():
            try:
                allowed.append(folder.resolve())
            except OSError:
                continue
        if not any(target == base or base in target.parents for base in allowed):
            raise ValueError("Only the manager's own folders, model folders and download destinations can be opened")
        if os.name == "nt":
            os.startfile(str(target))
        else:
            webbrowser.open(target.as_uri())
        return {"ok": True}

    def apply_integration(self, client: str, data: dict[str, Any]) -> dict[str, Any]:
        profile = self.active_runtime_profile()
        if not profile:
            raise ValueError("Select a model profile")
        if client == "omp": return self.apply_omp(profile)
        if client == "opencode": return self.apply_opencode(profile)
        if client == "claude": return self.apply_claude_bridge(profile, str(data.get("bridgeUrl", "")), str(data.get("token", "")))
        if client == "continue": return self.apply_continue(profile)
        if client == "aider": return self.apply_aider(profile)
        raise ValueError("Unknown integration target")

    def test_running_api(self) -> dict[str, Any]:
        status = self.server_status()
        if not status.get("running") or not status.get("ready"):
            raise ValueError("Server is not API-ready")
        return self.test_api(status["baseUrl"], status.get("modelId"), chat=True)

    def qualify_profile(self) -> dict[str, Any]:
        """Record a real API smoke check for the exact currently running profile and runtime."""
        status = self.server_status()
        if not status.get("ready") or not status.get("running"):
            raise ValueError("Start the exact model profile before validating it")
        generation = (self.server_data or {}).get("startEpoch")
        start = time.monotonic()
        result = self.test_api(status["baseUrl"], status.get("modelId"), chat=True)
        with self.lock:
            if generation != (self.server_data or {}).get("startEpoch"):
                raise ValueError("The engine changed during validation; retry the intended profile")
            profile = self.profile(status.get("profileId"))
            data = self.server_data or {}
            evidence = {"ok": bool(result.get("ok") and result.get("chatOk")), "time": now_stamp(),
                        "runtimeVersion": data.get("runtimeVersion"), "runtimeId": data.get("runtimeId"), "runtimeKind": status.get("runtimeKind"),
                        "modelId": status.get("modelId"), "context": (self.server_data or {}).get("profileSnapshot", {}).get("Context"),
                        "durationSeconds": round(time.monotonic() - start, 2), "message": result.get("message"),
                        "kind": "local API smoke check", "fingerprint": profile_fingerprint((self.server_data or {}).get("profileSnapshot", {}))}
            if profile and profile_fingerprint(profile) == evidence["fingerprint"]:
                profile["LastQualification"] = evidence
                self._save_state()
        return evidence

    def restore_backup(self, backup_path: str) -> dict[str, Any]:
        b = pathlib.Path(backup_path).resolve()
        if not b.is_file() or self.backup_root.resolve() not in b.parents: raise ValueError("Select a backup created by this manager")
        manifest = read_json(b.parent / "manifest.json", {})
        if not isinstance(manifest, dict): raise ValueError("Backup manifest is unreadable")
        declared = str(manifest.get("backup") or "")
        if not declared or pathlib.Path(declared).resolve() != b:
            raise ValueError("Selected file is not the original-file backup recorded in its manifest")
        recorded = str(manifest.get("source") or "")
        source = pathlib.Path(recorded)
        if not recorded or not source.is_absolute(): raise ValueError("Backup manifest does not identify its original file")
        if source.exists(): self.backup_file(source, "pre-restore")
        source.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(b, source)
        self._log(f"Restored {source} from {b}")
        self.detect_integrations()
        return {"ok": True, "restored": str(source), "message": "Backup restored. A backup of the pre-restore file was created."}




class LocalHttpServer(http.server.ThreadingHTTPServer):
    """Loopback HTTP server. It owns the session token, the route table and the Host allow-list,
    so the handler reads everything from `self.server` and no module-level state is needed."""
    daemon_threads = True
    allow_reuse_address = False  # on Windows SO_REUSEADDR lets a second process share a busy port

    def __init__(self, address: tuple[str, int], manager: "StrataManager", token: str, routes: dict[str, Any]):
        super().__init__(address, Handler)
        self.manager = manager
        self.token = token
        self.routes = routes
        self.last_heartbeat = time.monotonic()
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"LocalInferenceManager/{APP_VERSION}"
    timeout = HANDLER_TIMEOUT_SECONDS  # a stalled client must not hold a thread forever

    def log_message(self, fmt, *args):
        self.server.manager._log(TOKEN_IN_TEXT.sub("token=[hidden]", fmt % args), "HTTP")

    def log_request(self, code="-", size="-"):
        # The UI polls every second and the page URL carries the token: log only failures.
        if safe_int(code, 0) >= 400:
            super().log_request(code, size)

    def _send(self, code: int, payload: Any, content_type: str = "application/json; charset=utf-8") -> None:
        if isinstance(payload, bytes):
            raw = payload
        elif content_type.startswith("application/json"):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            raw = str(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", PAGE_CSP)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except ConnectionError:
            pass  # the browser closed the tab mid-reply

    def _trusted_origin(self) -> bool:
        """Loopback client addressed by one of our own host names: blocks DNS rebinding."""
        host = (self.headers.get("Host") or "").lower()
        return self.client_address[0] in LOOPBACK_ADDRESSES and host in self.server.allowed_hosts

    def _token_matches(self, supplied: str) -> bool:
        return hmac.compare_digest(supplied.encode("utf-8"), self.server.token.encode("utf-8"))

    def _serve_page(self, query: str) -> None:
        supplied = urllib.parse.parse_qs(query).get("token", [""])[0]
        if not self._trusted_origin() or not self._token_matches(supplied):
            return self._send(403, "Forbidden", "text/plain")
        self.server.last_heartbeat = time.monotonic()
        try:
            self._send(200, (UI_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        except OSError as exc:
            self.server.manager._log(f"UI file could not be read: {exc}", "ERROR")
            self._send(500, "The UI file could not be read", "text/plain")

    def _read_body(self) -> dict[str, Any]:
        text = self.headers.get("Content-Length") or "0"
        length = safe_int(text, -1)
        if length < 0:
            raise ValueError("Content-Length must be a number")
        if length > MAX_REQUEST_BYTES:
            raise OverflowError("Request body is too large")
        if not length:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("A JSON object is required")
        return data

    def _find_route(self, method: str, path: str, args: dict[str, Any]):
        key = f"{method} {path}"
        route = self.server.routes.get(key)
        if route:
            return route, args
        for prefix, candidate in self.server.routes.items():
            if prefix.endswith("/") and key.startswith(prefix):
                return candidate, {**args, "tail": key[len(prefix):]}
        return None, args

    def _run_route(self, method: str, path: str, args: dict[str, Any]) -> None:
        route, args = self._find_route(method, path, args)
        if route is None:
            return self._send(404, {"error": "Not found"})
        self.server.last_heartbeat = time.monotonic()
        try:
            result = route(args)
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            self.server.manager._log(f"API bug {method} {path}: {exc!r}\n{traceback.format_exc()}", "ERROR")
            return self._send(500, {"error": "Internal error. The details are in manager.log."})
        except LookupError as exc:
            return self._send(404, {"error": str(exc)})
        except CLIENT_ERRORS as exc:
            self.server.manager._log(f"API error {method} {path}: {exc}", "WARN")
            return self._send(400, {"error": str(exc)})
        except Exception as exc:  # last resort: report the failure without leaking a traceback to the page
            self.server.manager._log(f"API crash {method} {path}: {exc!r}\n{traceback.format_exc()}", "ERROR")
            return self._send(500, {"error": "Internal error. The details are in manager.log."})
        if isinstance(result, tuple):
            return self._send(200, result[0], result[1])
        self._send(200, result)

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/":
            return self._serve_page(parts.query)
        if not self._trusted_origin() or not self._token_matches(self.headers.get("X-Strata-Token", "")):
            return self._send(403, {"error": "Unauthorized local session"})
        args = {key: values[0] for key, values in urllib.parse.parse_qs(parts.query).items()}
        self._run_route("GET", parts.path, args)

    def do_POST(self):
        if not self._trusted_origin() or not self._token_matches(self.headers.get("X-Strata-Token", "")):
            return self._send(403, {"error": "Unauthorized local session"})
        try:
            data = self._read_body()
        except OverflowError as exc:
            return self._send(413, {"error": str(exc)})
        except ValueError as exc:  # includes JSON and UTF-8 decoding errors
            return self._send(400, {"error": f"Bad request body: {exc}"})
        self._run_route("POST", urllib.parse.urlsplit(self.path).path, data)


def launch_browser(url: str) -> None:
    # Prefer Edge app mode for a desktop-like window; fall back to the default browser.
    candidates = [
        pathlib.Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    edge = next((p for p in candidates if p.is_file()), None)
    if edge:
        try:
            subprocess.Popen([str(edge), f"--app={url}", "--no-first-run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return
        except OSError as exc:
            print(f"Edge app window could not start ({exc}); using the default browser", file=sys.stderr)
    webbrowser.open(url)


def _existing_gui_session() -> str:
    """Return the already-running local GUI URL when its tokenized page responds."""
    record = read_json(SESSION_FILE, {})
    if not isinstance(record, dict):
        return ""
    port = safe_int(record.get("port"), 0, 0, 65535)
    token = str(record.get("token") or "")
    if not safe_int(record.get("pid"), 0, 1) or not port or not re.fullmatch(r"[0-9a-f]{64}", token):
        return ""
    try:
        # The authenticated page response from our own server is a stronger check than PID alone.
        with LOCAL_OPENER.open(f"http://127.0.0.1:{port}/?token={token}", timeout=1.5) as response:
            ours = response.headers.get("Server", "").startswith("LocalInferenceManager")
            if response.status == 200 and ours and response.headers.get_content_type() == "text/html":
                return f"http://127.0.0.1:{port}/?token={token}"
    except (OSError, http.client.HTTPException):
        pass
    return ""


def _is_busy(manager: "StrataManager") -> bool:
    engine_running = bool(manager.proc and manager.proc.poll() is None)
    return (engine_running or bool(manager.api_router.status().get("running")) or bool(manager.performance_lab.is_running())
            or bool(manager.active_transfers()) or manager.agent.is_busy())


def _idle_shutdown_watch(httpd: LocalHttpServer) -> None:
    """Exit the hidden backend after the UI closes, but keep it alive for active inference.
    Two idle looks in a row are required, so a laptop waking from sleep (a stale heartbeat) does not end the session."""
    idle_looks = 0
    while True:
        time.sleep(IDLE_CHECK_SECONDS)
        idle = time.monotonic() - httpd.last_heartbeat >= IDLE_SHUTDOWN_SECONDS and not _is_busy(httpd.manager)
        idle_looks = idle_looks + 1 if idle else 0
        if idle_looks >= 2:
            httpd.manager._log(f"No UI heartbeat for {IDLE_SHUTDOWN_SECONDS} seconds, no active inference and no transfers; closing GUI backend")
            httpd.shutdown()
            return


def _port_argument(text: str) -> int:
    port = safe_int(text, -1)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=_port_argument, default=0)
    args = parser.parse_args()
    if os.name != "nt":
        print("This GUI is designed for Windows 10/11.", file=sys.stderr)
    # Reuse an existing backend instead of opening duplicate GUI processes. The manager is built
    # only after this check, because building it runs recovery, restores GPU limits and starts threads.
    existing = _existing_gui_session()
    if existing:
        if not args.no_browser:
            launch_browser(existing)
        return 0
    manager = StrataManager(APP_ROOT)
    token = uuid.uuid4().hex + uuid.uuid4().hex
    try:
        httpd = LocalHttpServer(("127.0.0.1", args.port), manager, token, ApiRoutes.build_routes(manager, FileDialogs))
    except OSError as exc:
        manager._log(f"HTTP server failed to start: {exc}", "ERROR")
        return 2
    return _serve(manager, httpd, token, args.no_browser)


def _serve(manager: "StrataManager", httpd: LocalHttpServer, token: str, no_browser: bool) -> int:
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/?token={token}"
    write_json_atomic(SESSION_FILE, {"pid": os.getpid(), "port": port, "token": token, "started": now_stamp()})
    manager._log(f"GUI server listening at http://127.0.0.1:{port} (loopback only)")
    if not no_browser:
        threading.Timer(0.8, launch_browser, args=(url,)).start()
    threading.Thread(target=_idle_shutdown_watch, args=(httpd,), daemon=True).start()
    manager.monitor.start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for shutdown_step in (manager.monitor.close, manager.agent.stop, manager.api_router.stop, manager.performance_lab.cancel):
            try:
                shutdown_step()
            except Exception as exc:  # one failing step must not skip the rest of the shutdown
                manager._log(f"Shutdown step failed: {exc}", "WARN")
        httpd.server_close()
        record = read_json(SESSION_FILE, {})
        if isinstance(record, dict) and record.get("pid") == os.getpid():
            SESSION_FILE.unlink(missing_ok=True)
        if manager.proc and manager.proc.poll() is None:
            manager._log("GUI backend closed while Strata was running; process left running. GPU restore record retained for recovery.", "WARN")
        else:
            manager._restore_gpu_power()
    return 0


# ===== 3. RUN: what executes when this file is used =====
if __name__ == "__main__":
    raise SystemExit(main())
