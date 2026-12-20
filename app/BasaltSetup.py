# FILE: BasaltSetup.py
# WHAT: Prepares a Basalt release so it can start: Python 3.12+, an isolated .venv, requirements.txt and CUDA 13 DLLs.
# ROLE: services
# TALKS TO: RuntimeAdapters.py
# EDIT HERE: CUDA_PACKAGES for the NVIDIA wheels; BasaltSetup._worker for the order of steps
# KEYS: gui-state.json -> runtimes[i].dependencyStatus / setupProgress / setupMessage / setupLog / envPath
"""Everything is installed inside the release folder's own .venv.

The system Python, the system CUDA Toolkit and the NVIDIA display driver are
never modified. CUDA 13 runtime DLLs come from NVIDIA's official PyPI wheels
(nvidia-cuda-runtime, nvidia-cublas), which place cudart64_13.dll and
cublas64_13.dll under .venv/Lib/site-packages/nvidia/. A hash of
requirements.txt is stored in the venv, so a second run skips work that is
already done and a new release with different requirements reinstalls.
"""
from __future__ import annotations

# ===== 1. SETUP: imports, settings, connections, tools =====
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
from typing import Any, Callable

from RuntimeAdapters import find_cuda13_libraries, find_python312

CUDA_PACKAGES = ["nvidia-cuda-runtime>=13,<14", "nvidia-cublas>=13,<14"]
REQUIREMENTS_MARKER = ".lim-requirements.sha256"
PYTHON_INSTALL_TIMEOUT_SECONDS = 1200
STEP_TIMEOUT_SECONDS = 1800  # venv and pip steps: a hung pip must fail, not hang the setup forever
LOG_LINES_KEPT = 120
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def release_root(runtime: dict[str, Any]) -> pathlib.Path:
    """The folder holding bin/, serve/ and requirements.txt."""
    return pathlib.Path(runtime.get("root") or pathlib.Path(runtime.get("path", "")).parent.parent)


def requirements_installed(root: pathlib.Path, requirements: pathlib.Path) -> bool:
    marker = root / ".venv" / REQUIREMENTS_MARKER
    try:
        return marker.is_file() and marker.read_text(encoding="utf-8").strip() == hashlib.sha256(requirements.read_bytes()).hexdigest()
    except OSError:
        return False


def dependency_manifest(root: pathlib.Path, runtime: dict[str, Any]) -> tuple[str, pathlib.Path, str]:
    """Resolve the release dependency source and its content hash."""
    requirements = pathlib.Path(runtime.get("requirements") or root / "requirements.txt")
    if requirements.name == "requirements.txt" and requirements.is_file():
        return "requirements", requirements, hashlib.sha256(requirements.read_bytes()).hexdigest()
    project = root / "pyproject.toml"
    lock = root / "uv.lock"
    if not project.is_file() or not lock.is_file():
        raise ValueError("Basalt dependency files are missing: expected requirements.txt or pyproject.toml with uv.lock.")
    digest = hashlib.sha256(project.read_bytes() + b"\0" + lock.read_bytes()).hexdigest()
    return "uv", project, digest


def pinned_dependencies(project: pathlib.Path, venv_python: pathlib.Path | None = None) -> list[str]:
    """Read exact direct dependency pins from the upstream project metadata."""
    try:
        import tomllib
        dependencies = tomllib.loads(project.read_text(encoding="utf-8")).get("project", {}).get("dependencies", [])
    except ModuleNotFoundError:
        # The manager supports Python 3.10. Basalt's own Python 3.12+
        # environment already includes the standard-library TOML parser.
        if venv_python is None:
            raise ValueError("Basalt's Python environment is required to read pyproject.toml") from None
        reader = "import json,pathlib,sys,tomllib; print(json.dumps(tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')).get('project',{}).get('dependencies',[])))"
        result = subprocess.run([str(venv_python), "-c", reader, str(project)], check=True, capture_output=True,
                                text=True, encoding="utf-8", timeout=30, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        dependencies = json.loads(result.stdout)
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("Basalt pyproject.toml has no project.dependencies list")
    for dependency in dependencies:
        if not isinstance(dependency, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+", dependency):
            raise ValueError(f"Basalt dependency is not exactly pinned: {dependency}")
    return dependencies


def is_prepared(runtime: dict[str, Any]) -> bool:
    """True when the venv, the current requirements and both CUDA 13 DLLs are all present."""
    root = release_root(runtime)
    try:
        _, requirements, digest = dependency_manifest(root, runtime)
    except (OSError, ValueError):
        return False
    return ((root / ".venv" / "Scripts" / "python.exe").is_file()
            and (root / ".venv" / REQUIREMENTS_MARKER).is_file()
            and (root / ".venv" / REQUIREMENTS_MARKER).read_text(encoding="utf-8").strip() == digest
            and find_cuda13_libraries(root)["available"])


def kill_process_tree(proc: subprocess.Popen) -> None:
    """pip and the installers start children; killing only the parent would leave them running."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30,
                       stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    proc.kill()


def run_logged(args: list[str], label: str, log: Callable[[str], None], timeout: int | None = None) -> int:
    """Run a command with hidden window, streaming every output line into the setup log."""
    log(f"{label}: {subprocess.list2cmdline(args)}")
    # DEVNULL: a child that asks a question must get end-of-input, not wait on the manager's console.
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)

    def copy_output() -> None:
        with proc.stdout:  # closed by the thread that reads it, so closing can never wait on that read
            for line in proc.stdout:
                if line.strip():
                    log(line.rstrip())

    reader = threading.Thread(target=copy_output, daemon=True, name="setup-output")
    reader.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc)
        proc.wait(timeout=10)
        raise RuntimeError(f"{label} timed out")
    finally:
        reader.join(timeout=5)
    return code


def bootstrap_python(log: Callable[[str], None]) -> dict[str, Any]:
    """Find Python 3.12+, or install it per-user with the official Windows installers."""
    current = find_python312()
    if current:
        log(f"Python {current.get('version')} detected: {current.get('display')}")
        return current
    if os.name != "nt":
        raise RuntimeError("Python 3.12+ is required to prepare Basalt. Install it, then retry.")
    winget = shutil.which("winget.exe") or shutil.which("winget")
    if not winget:
        raise RuntimeError("Python 3.12+ is missing and Windows Package Manager (winget) was not found. Install App Installer from the Microsoft Store, then retry.")
    agree = ["--accept-package-agreements", "--accept-source-agreements", "--silent"]
    launcher = shutil.which("py.exe") or shutil.which("py")
    if not launcher:
        run_logged([winget, "install", "--exact", "--id", "9NQ7512CXL7T", *agree], "Installing the Python Install Manager", log, 900)
        alias = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home() / "AppData/Local")) / "Microsoft/WindowsApps/py.exe"
        launcher = shutil.which("py.exe") or shutil.which("py") or (str(alias) if alias.is_file() else "")
    # The modern install manager accepts `py install 3.12`; the classic launcher does not,
    # in which case the per-user winget package below is the fallback.
    if launcher and run_logged([launcher, "install", "--yes", "3.12"], "Installing Python 3.12", log, PYTHON_INSTALL_TIMEOUT_SECONDS) == 0 and find_python312():
        return find_python312()
    run_logged([winget, "install", "--exact", "--id", "Python.Python.3.12", "--scope", "user", *agree],
               "Installing Python 3.12 for the current user", log, PYTHON_INSTALL_TIMEOUT_SECONDS)
    current = find_python312()
    if not current:
        raise RuntimeError("Automatic Python 3.12 installation did not produce a usable interpreter. See the setup log; the engine files were not changed.")
    log(f"Python {current.get('version')} installed and verified")
    return current


def launch_environment(runtime: dict[str, Any]) -> dict[str, str]:
    """Environment for basalt.exe: the venv's Scripts and the CUDA 13 DLL folders first on PATH."""
    root = release_root(runtime)
    env_root = pathlib.Path(runtime.get("envPath") or root / ".venv")
    scripts = env_root / "Scripts"
    if not (scripts / "python.exe").is_file():
        raise ValueError("Basalt's Python environment is not ready yet. It is prepared automatically; follow progress on the Downloads page.")
    cuda = find_cuda13_libraries(root)
    runtime["cuda13"] = cuda
    if not cuda["available"]:
        raise ValueError("Basalt needs CUDA 13 runtime libraries (" + ", ".join(cuda["missing"]) + "). They are downloaded automatically during setup; retry it from the Downloads page.")
    hardware = runtime.get("hardware") or {}
    if hardware.get("supported") is False:
        raise ValueError(hardware.get("message") or "Basalt requires a compatible Blackwell GPU")
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(dict.fromkeys([str(scripts), *cuda["directories"], env.get("PATH", "")]))
    env["VIRTUAL_ENV"] = str(env_root)
    env.pop("PYTHONHOME", None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


class BasaltSetup:
    """Owns the background setup job of each Basalt runtime."""

    def __init__(self, runtime_by_id: Callable[[str], dict[str, Any] | None],
                 save_state: Callable[[], None], log: Callable[..., None]):
        self._runtime_by_id, self._save_state, self._log = runtime_by_id, save_state, log
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def status(self, runtime_id: str) -> dict[str, Any]:
        runtime = self._runtime_by_id(runtime_id)
        if not runtime:
            raise ValueError("Runtime not found")
        return {"runtimeId": runtime_id, "status": runtime.get("dependencyStatus", "Not required"),
                "progress": runtime.get("setupProgress", 0), "message": runtime.get("setupMessage", ""),
                "log": runtime.get("setupLog", [])[-80:], "envPath": runtime.get("envPath", "")}

    def any_running(self) -> bool:
        return any(job.get("running") for job in self.jobs.values())

    def start(self, runtime_id: str) -> dict[str, Any]:
        """Start setup in the background unless it is already done or already running."""
        runtime = self._runtime_by_id(runtime_id)
        if not runtime or runtime.get("kind") != "basalt":
            raise ValueError("Dependency setup is available for Basalt runtimes only")
        if not runtime.get("ready"):
            raise ValueError("This Basalt folder is not a complete release: it needs bin/basalt.exe, serve/ and requirements.txt from the same official archive.")
        if is_prepared(runtime):
            root = release_root(runtime)
            runtime.update({"envPath": str(root / ".venv"), "cuda13": find_cuda13_libraries(root), "dependencyStatus": "Installed",
                            "setupProgress": 100, "setupMessage": "Python environment, requirements and CUDA 13 libraries are present"})
            self._save_state()
            return self.status(runtime_id)
        with self._lock:
            if self.jobs.get(runtime_id, {}).get("running"):
                return self.status(runtime_id)
            runtime.update({"dependencyStatus": "Preparing", "setupProgress": 1, "setupMessage": "Starting dependency setup", "setupLog": []})
            self._save_state()
            worker = threading.Thread(target=self._worker, args=(runtime_id,), daemon=True, name=f"basalt-setup-{runtime_id[:8]}")
            self.jobs[runtime_id] = {"running": True, "thread": worker}
            worker.start()
        return self.status(runtime_id)

    # WHY LONG: the setup steps must run in this order and share one log; splitting hides the sequence
    def _worker(self, runtime_id: str) -> None:
        runtime = self._runtime_by_id(runtime_id)
        if not runtime:
            return

        def log(line: str) -> None:
            lines = runtime.setdefault("setupLog", [])
            lines.append(str(line)[-1200:])
            del lines[:-LOG_LINES_KEPT]
            self._log(f"[Basalt setup {runtime_id[:8]}] {line}")

        def step(args: list[str], label: str, progress: int) -> None:
            runtime.update({"setupMessage": label, "setupProgress": progress})
            self._save_state()
            code = run_logged(args, label, log, STEP_TIMEOUT_SECONDS)
            if code != 0:
                raise RuntimeError(f"{label} failed with exit code {code}; see the setup log")

        try:
            root = release_root(runtime)
            manifest_kind, manifest, manifest_hash = dependency_manifest(root, runtime)
            python = self._python(runtime, log)
            env_root = root / ".venv"
            venv_python = env_root / "Scripts" / "python.exe"
            if not venv_python.is_file():
                step([python["executable"], *python.get("args", []), "-m", "venv", str(env_root)], "Creating the isolated Python environment", 15)
            if not venv_python.is_file():
                raise RuntimeError("The venv was created but Scripts/python.exe is missing")
            pip = [str(venv_python), "-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off"]
            marker = env_root / REQUIREMENTS_MARKER
            if marker.is_file() and marker.read_text(encoding="utf-8").strip() == manifest_hash:
                log("Requirements for this release are already installed; skipping.")
            else:
                step([*pip, "--upgrade", "pip"], "Updating pip", 25)
                install_args = (["-r", str(manifest)] if manifest_kind == "requirements"
                                else pinned_dependencies(manifest, venv_python))
                step([*pip, *install_args], "Installing Basalt requirements", 55)
                marker.write_text(manifest_hash, encoding="utf-8")
            if not find_cuda13_libraries(root)["available"]:
                step([*pip, "--upgrade", *CUDA_PACKAGES], "Downloading CUDA 13 runtime libraries (cudart, cublas)", 80)
            cuda = find_cuda13_libraries(root)
            if not cuda["available"]:
                raise RuntimeError("The CUDA 13 wheels installed, but " + ", ".join(cuda["missing"]) + " could not be found in the environment")
            log("CUDA 13 libraries found in: " + "; ".join(cuda["directories"]))
            step([str(venv_python), "-m", "pip", "check"], "Checking installed dependencies", 92)
            runtime.update({"cuda13": cuda, "envPath": str(env_root), "dependencyStatus": "Installed", "setupProgress": 100,
                            "setupMessage": "Python environment, requirements and CUDA 13 libraries are ready"})
            log("Setup completed successfully")
        except Exception as exc:
            runtime.update({"dependencyStatus": "Failed", "setupMessage": str(exc), "setupProgress": 0})
            log("ERROR: " + str(exc))
        finally:
            with self._lock:  # first: a failing save must not leave the job "running" and the status "Preparing" forever
                self.jobs[runtime_id] = {"running": False}
            try:
                self._save_state()
            except OSError as exc:
                log(f"WARNING: the setup result could not be saved to disk: {exc}")

    def _python(self, runtime: dict[str, Any], log: Callable[[str], None]) -> dict[str, Any]:
        """Python may have been installed after registration, so look again before installing it."""
        python = runtime.get("python") or {}
        if not python.get("executable"):
            python = find_python312() or {}
            if python:
                log(f"Using Python 3.12+ found at setup time: {python.get('display', '')}")
        if not python.get("executable"):
            runtime.update({"setupMessage": "Installing Python 3.12 automatically", "setupProgress": 5})
            self._save_state()
            python = bootstrap_python(log)
        runtime.update({"python": python, "pythonReady": True, "python312": [python.get("display", "")]})
        self._save_state()
        return python


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
