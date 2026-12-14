# FILE: AgentRuntime.py
# WHAT: Runs the managed OMP agent: installs the pinned release, builds its private home folder and model list, starts and stops it.
# ROLE: services
# TALKS TO: AgentJournals.py (AgentBridge and RuntimeUpdater.install_single_file are injected)
# EDIT HERE: OMP_TAG and OMP_ASSET to move to another OMP release; build_command for launch flags; scrubbed_environment for what the agent may inherit
# KEYS: gui-state.json -> agent.workspace; files under <data folder>/agent/home and <data folder>/managed-runtimes/omp
"""Run OMP in the manager's private home and route workspace operations."""
from __future__ import annotations

# ===== 1. SETUP: imports, settings, connections, tools =====
import os
import pathlib
import re
import threading
from typing import Any, Callable, Mapping

from AgentJournals import SESSION_ID, history_messages, recorded_changes, session_header

OMP_REPO = "can1357/oh-my-pi"
OMP_TAG = "v19.6.0"
OMP_ASSET = "omp-windows-x64.exe"
PROVIDER_ID = "manager-engine"
APPROVAL_MODE = "always-ask"
SECRET_NAME = re.compile(r"(API_KEY|ACCESS_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)", re.I)
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
BLOCKED_WORKSPACES = ("windows", "program files", "program files (x86)", "programdata")
OMP_PROFILE_OVERRIDES = {"PI_CONFIG_DIR", "PI_CODING_AGENT_DIR", "OMP_PROFILE"}


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def yaml_text(value: Any) -> str:
    """A single-quoted YAML scalar with control characters removed, so engine names cannot add YAML lines."""
    return "'" + CONTROL_CHARACTERS.sub(" ", str(value)).replace("'", "''") + "'"


def models_yaml(engine: Mapping[str, Any]) -> str:
    """The whole models.yml for the managed home: one provider, the running engine, thinking probes switched off."""
    inputs = "text, image" if engine.get("vision") is True else "text"
    return "\n".join([
        "# Written by the Inference Manager every time the agent starts. Edits here are overwritten.",
        "providers:",
        f"  {PROVIDER_ID}:",
        f"    baseUrl: {yaml_text(engine['baseUrl'])}",
        "    api: openai-completions",
        "    auth: none",
        "    models:",
        f"      - id: {yaml_text(engine['modelId'])}",
        f"        name: {yaml_text(engine.get('name') or engine['modelId'])}",
        "        reasoning: false",  # an explicit value stops OMP sending 7 probe requests to the engine at startup
        f"        contextWindow: {int(engine.get('context') or 131072)}",
        f"        maxTokens: {int(engine.get('maxTokens') or 32768)}",
        f"        input: [{inputs}]",
        "        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }",
        "",
    ])


def scrubbed_environment(base: Mapping[str, str], home: pathlib.Path) -> dict[str, str]:
    """The agent's environment: the user's own, minus anything that looks like a secret, with HOME moved to the managed folder."""
    env = {key: value for key, value in base.items() if not SECRET_NAME.search(key) and key.upper() not in OMP_PROFILE_OVERRIDES}
    drive, tail = os.path.splitdrive(str(home))
    env.update({"USERPROFILE": str(home), "HOME": str(home), "HOMEDRIVE": drive, "HOMEPATH": tail, "PI_NO_TITLE": "1"})
    return env


def build_command(exe: pathlib.Path, model_id: str) -> list[str]:
    return [str(exe), "--mode", "rpc", "--approval-mode", APPROVAL_MODE, "--offline", "--model", f"{PROVIDER_ID}/{model_id}"]


def valid_workspace(text: Any) -> pathlib.Path:
    """The folder the agent works in. It must exist and must not be a drive root or a Windows system folder."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("Choose the folder the agent should work in")
    path = pathlib.Path(raw).expanduser()
    if not path.is_dir():
        raise ValueError("That workspace folder does not exist")
    path = path.resolve()
    if path == pathlib.Path(path.anchor) or any(part.lower() in BLOCKED_WORKSPACES for part in path.parts[1:2]):
        raise ValueError("Choose a project folder, not a drive root or a Windows system folder")
    return path


class AgentRuntime:
    """Owns the managed OMP install and its running process. One instance per manager."""

    def __init__(self, root: pathlib.Path, bridge: Any, engine: Callable[[], dict[str, Any]],
                 github_json: Callable[[str], dict[str, Any]], install_file: Callable[..., dict[str, Any]],
                 settings: Callable[[], dict[str, Any]], save_settings: Callable[[], None], log: Callable[..., None]):
        """`bridge` is an AgentBridge; `install_file` is RuntimeUpdater.install_single_file. Both come from the manager."""
        self.managed_root = root / "managed-runtimes"
        self.home = root / "agent" / "home"
        self.bridge = bridge
        self._engine, self._github_json, self._install_file = engine, github_json, install_file
        self._settings, self._save, self._log = settings, save_settings, log
        self._job: dict[str, Any] = {"status": "idle"}
        self._job_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._launched: tuple[str, str, bool] | None = None

    # --- install ---

    def exe_path(self) -> pathlib.Path:
        return self.managed_root / "omp" / OMP_TAG / OMP_ASSET

    def installed(self) -> bool:
        return self.exe_path().is_file()

    def start_install(self) -> dict[str, Any]:
        """Download the pinned OMP release, check its SHA-256 and register it. Returns at once; poll `status`."""
        with self._job_lock:
            if self._job.get("status") == "running":
                return dict(self._job)
            self._job = {"status": "running", "stage": "checking the official release", "percent": 0.0, "bytes": 0, "totalBytes": 0, "error": ""}
        threading.Thread(target=self._install_worker, daemon=True, name="agent-install").start()
        return dict(self._job)

    def _install_worker(self) -> None:
        try:
            data = self._github_json(f"https://api.github.com/repos/{OMP_REPO}/releases/tags/{OMP_TAG}")
            assets = [{"name": a.get("name"), "size": a.get("size"), "url": a.get("browser_download_url"), "digest": a.get("digest") or ""}
                      for a in data.get("assets", [])]
            asset = next((a for a in assets if a["name"] == OMP_ASSET), None)
            if asset is None:
                raise ValueError(f"The official OMP release has no {OMP_ASSET} file")
            self._update_job(totalBytes=int(asset["size"] or 0))
            self._install_file("omp", {"tag": data.get("tag_name") or OMP_TAG, "assets": assets}, asset, self.managed_root, self._on_progress)
            self._update_job(status="done", stage="installed", percent=100.0)
            self._log(f"OMP {OMP_TAG} installed for the Agent page")
        except Exception as exc:  # shown to the user as the job's error; the worker must never die silently
            self._update_job(status="error", error=str(exc))
            self._log(f"OMP install failed: {exc}", "ERROR")

    def _on_progress(self, update: dict[str, Any]) -> None:
        self._update_job(**{key: update[key] for key in ("stage", "percent", "bytes") if key in update})

    def _update_job(self, **fields: Any) -> None:
        with self._job_lock:
            for key in ("stage", "percent", "bytes", "totalBytes", "status", "error"):
                if key in fields:
                    self._job[key] = fields[key]

    # --- start and stop ---

    def start(self, workspace_text: Any) -> dict[str, Any]:
        """Start the agent in the chosen folder, connected to the running engine."""
        with self._session_lock:
            return self._start(workspace_text)

    def _start(self, workspace_text: Any) -> dict[str, Any]:
        if self.bridge.running():
            raise ValueError("The agent is already running")
        if not self.installed():
            raise ValueError("Install OMP first")
        engine = self._engine()
        if not engine.get("ready"):
            raise ValueError("Start a model first: the agent talks to the engine the manager runs")
        workspace = valid_workspace(workspace_text or self._settings().get("workspace"))
        self._write_models(engine)
        self.bridge.start(build_command(self.exe_path(), engine["modelId"]), str(workspace), scrubbed_environment(os.environ, self.home))
        self._launched = self._engine_identity(engine)
        self._settings()["workspace"] = str(workspace)
        self._save()
        self._log(f"Agent started in {workspace} on {engine['modelId']}")
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._session_lock:
            self.bridge.stop()
            self._launched = None
            return self.status()

    def _workspace(self) -> pathlib.Path:
        return valid_workspace(self._settings().get("workspace"))

    def _saved_sessions(self, workspace: pathlib.Path):
        root = (self.home / ".omp" / "agent" / "sessions").resolve()
        for candidate in root.glob("*/*.jsonl"):
            try:
                path = candidate.resolve(strict=True)
                if path != candidate or not path.is_relative_to(root) or not path.is_file():
                    continue
                metadata = session_header(path, workspace)
                if metadata:
                    yield metadata, path
            except (OSError, RuntimeError):
                continue

    def sessions(self) -> dict[str, Any]:
        items = (metadata for metadata, _ in self._saved_sessions(self._workspace()))
        return {"sessions": sorted(items, key=lambda item: item["updatedAt"], reverse=True)[:100]}

    def changes(self) -> dict[str, Any]:
        workspace = self._workspace()
        state = self.bridge.request("get_state").get("data") or {}
        session = next((path for item, path in self._saved_sessions(workspace) if item["id"] == state.get("sessionId")), None)
        if session is None:
            return {"changes": []}
        journal = session.with_suffix("") / "changes.jsonl"
        if journal != journal.resolve():
            return {"changes": []}
        changes = recorded_changes(journal, workspace) or recorded_changes(session, workspace, tool_results=True)
        return {"changes": changes}

    def mention_file(self, choose_path: Callable[..., str]) -> dict[str, Any]:
        workspace = self._workspace()
        picked = choose_path("file", initial_dir=str(workspace))
        if not picked:
            return {"path": ""}
        path = pathlib.Path(picked).resolve()
        if workspace != self._workspace() or not path.is_file() or not path.is_relative_to(workspace):
            raise ValueError("Choose a file inside the current workspace")
        return {"path": path.relative_to(workspace).as_posix()}

    def request(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve user-facing session ids and keep model selection on the launched provider."""
        message = payload.get("message")
        if kind == "prompt" and set(payload) == {"message"} and isinstance(message, str):
            transition = {"/new": "new_session", "/clear": "clear_context"}.get(message.strip())
            if transition:
                outcome = self.request(transition, {}).get("data") or {}
                if outcome.get("cancelled"):
                    raise ValueError("The agent cancelled the session change")
                return {"data": {"agentInvoked": False}}
        if kind in {"switch_session", "navigate_tree", "new_session", "clear_context"}:
            with self._session_lock:
                return self._change_session(kind, payload)
        if kind == "set_model":
            model = self._launched[1] if self._launched else None
            if payload.get("provider") != PROVIDER_ID or payload.get("modelId") != model:
                raise ValueError("Choose the model running in Serve")
        if kind in {"prompt", "steer", "follow_up", "abort_and_prompt"}:
            with self._session_lock:
                if "images" in payload:
                    engine = self._engine()
                    if not engine.get("ready") or engine.get("vision") is not True or self._launched != self._engine_identity(engine):
                        raise ValueError("Start Agent with an active model that advertises image input")
                return self.bridge.request(kind, payload)
        return self.bridge.request(kind, payload)

    def _change_session(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.bridge.is_busy():
            raise ValueError("Wait for the current turn to finish")
        if kind == "switch_session":
            sid = payload.get("id")
            if set(payload) != {"id"} or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                raise ValueError("Choose a saved session from this workspace")
            if not self._launched:
                raise ValueError("Start the agent first")
            path = next((path for item, path in self._saved_sessions(self._workspace()) if item["id"] == sid), None)
            if path is None:
                raise LookupError("That session is unavailable in this workspace")
            payload = {"sessionPath": str(path), "provider": PROVIDER_ID, "modelId": self._launched[1]}
        result = self.bridge.request(kind, payload)
        outcome = result.get("data") or {}
        if kind in {"switch_session", "navigate_tree"} and not (outcome.get("cancelled") or outcome.get("aborted")):
            try:
                history = self.bridge.request("get_messages").get("data")
            except ValueError:
                self.bridge.publish_history([], unavailable=True)
            else:
                self.bridge.publish_history(history_messages(history))
        return result

    def _write_models(self, engine: Mapping[str, Any]) -> None:
        path = self.home / ".omp" / "agent" / "models.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".yml.part")
        part.write_text(models_yaml(engine), encoding="utf-8")
        os.replace(part, path)

    # --- reporting ---

    def is_busy(self) -> bool:
        return self.bridge.is_busy() or self._job.get("status") == "running"

    @staticmethod
    def _engine_identity(engine: Mapping[str, Any]) -> tuple[str, str, bool]:
        return engine.get("baseUrl") or "", engine.get("modelId") or "", engine.get("vision") is True

    def status(self) -> dict[str, Any]:
        engine = self._engine()
        session = self.bridge.status()
        changed = bool(session["running"] and self._launched and self._launched != self._engine_identity(engine))
        return {"pinnedVersion": OMP_TAG, "installed": self.installed(), "install": dict(self._job),
                "engine": {"ready": bool(engine.get("ready")), "modelId": engine.get("modelId") or "", "baseUrl": engine.get("baseUrl") or "",
                           "vision": engine.get("vision") is True},
                "engineChanged": changed, "workspace": str(self._settings().get("workspace") or ""),
                "approvalMode": APPROVAL_MODE, "offline": True, "session": session, "blocker": self._blocker(engine, session)}

    def _blocker(self, engine: Mapping[str, Any], session: Mapping[str, Any]) -> str:
        if session.get("running"):
            return ""
        if not self.installed():
            return "Install OMP to use the agent"
        if not engine.get("ready"):
            return "Start a model first"
        return ""


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
