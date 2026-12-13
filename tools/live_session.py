# FILE: tools/live_session.py
# WHAT: Starts the real backend on a throwaway data folder and gives scripts an authenticated API client.
# ROLE: tools
# TALKS TO: nothing
"""Used by manual end-to-end checks. Never touches the user's real manager data.

    from live_session import LiveSession
    with LiveSession(port=18790) as live:
        print(live.call("/api/state")[0])
"""
from __future__ import annotations

# ===== 1. SETUP: imports, settings, connections, tools =====
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PROJECT = pathlib.Path(__file__).resolve().parents[1]
START_TIMEOUT_SECONDS = 30


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
class LiveSession:
    """One sandboxed backend process; reuse `data` across sessions to test restarts."""

    def __init__(self, port: int, data: pathlib.Path | None = None, auto_prepare: bool = False, state: dict | None = None):
        self.port = port
        self.sandbox = data or pathlib.Path(tempfile.mkdtemp(prefix="lm-live-"))
        self.data = self.sandbox / "Strata-Q4-Lite-Launcher"
        self.auto_prepare = auto_prepare
        self.state = state
        self.proc: subprocess.Popen | None = None
        self.token = ""

    def __enter__(self) -> "LiveSession":
        self.data.mkdir(parents=True, exist_ok=True)
        if self.state is not None:
            (self.data / "gui-state.json").write_text(json.dumps(self.state), encoding="utf-8")
        (self.data / "gui-session.json").unlink(missing_ok=True)
        env = dict(os.environ, LOCALAPPDATA=str(self.sandbox), LIM_AUTO_PREPARE="1" if self.auto_prepare else "0")
        self.log_file = open(self.sandbox / f"backend-{self.port}.log", "a", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, str(PROJECT / "StrataManager.py"), "--no-browser", "--port", str(self.port)],
                                     cwd=str(PROJECT), env=env, stdout=self.log_file, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        session = self.data / "gui-session.json"
        while not session.is_file():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"backend did not start; see {self.log_file.name}")
            time.sleep(0.2)
        self.token = json.loads(session.read_text(encoding="utf-8"))["token"]
        return self

    def call(self, path: str, body: dict | None = None, timeout: int = 120) -> tuple[int, dict]:
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=None if body is None else json.dumps(body).encode(),
                                         headers={"X-Strata-Token": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def url(self, page: str = "") -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}" + (f"#{page}" if page else "")

    def kill(self) -> None:
        """Simulate a force exit: no shutdown handlers run."""
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)

    def manager_log(self) -> str:
        path = self.data / "manager.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.kill()
        self.log_file.close()


# ===== 3. RUN: what executes when this file is used =====
# (none: imported by manual end-to-end scripts)
