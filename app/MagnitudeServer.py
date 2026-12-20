# FILE: MagnitudeServer.py
# WHAT: Owns a private Magnitude CLI serving instance and validates the exact selected GGUF.
# ROLE: adapters
# TALKS TO: nothing
# ===== 1. SETUP =====
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request
from typing import Any

TIMEOUT = 1800
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ===== 2. FUNCTIONS =====
def build_command(runtime: dict[str, Any], profile: dict[str, Any], port: int, root: pathlib.Path, preview: bool = False) -> dict[str, Any]:
    engine = pathlib.Path(runtime["path"]).resolve()
    if engine.parent.parent.name != "cli" or not (engine.parent / "magnitude-service.exe").is_file():
        raise ValueError("Magnitude requires the verified standalone CLI archive under cli/<version>/")
    if not engine.is_relative_to((root / "managed-runtimes").resolve()):
        raise ValueError("Install Magnitude into the manager's own runtime folder to keep your other installation isolated")
    if profile.get("Lan"):
        raise ValueError("Magnitude currently exposes only its manager-owned loopback API")
    model = pathlib.Path(profile["Model"]).resolve()
    # One engine is active at a time. Share the private engine cache and keep Windows artifact paths short.
    data = root / "mag"
    ready = data / "lim-ready.json"
    if not preview:
        data.mkdir(parents=True, exist_ok=True)
        ready.unlink(missing_ok=True)
        (data / "lim-progress.json").unlink(missing_ok=True)
    args = [str(pathlib.Path(__file__).resolve()), "--runtime", str(engine), "--model", str(model), "--data", str(data),
            "--port", str(port), "--context", str(profile["Context"]), "--version", str(runtime["version"]),
            "--drafter", str(profile.get("MagnitudeDrafter") or ("built-in" if "nemochonk" in model.name.lower() else "none"))]
    return {"engine": sys.executable, "args": args, "command": [sys.executable, *args], "cwd": str(root),
            "runtime": runtime, "publicPort": port, "nativePort": port, "apiPath": "/inference/v1", "readyFile": str(ready)}


def own_windows_job() -> Any:
    """Honor Magnitude's Windows foreground launcher contract: a real kill-on-close job with no breakaway."""
    if os.name != "nt":
        raise RuntimeError("This adapter currently uses Magnitude's verified Windows CLI")
    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]
    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    handle = kernel.CreateJobObjectW(None, None)
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not handle or not kernel.SetInformationJobObject(ctypes.c_void_p(handle), 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise OSError(ctypes.get_last_error(), "Could not create Magnitude's owned process job")
    if not kernel.AssignProcessToJobObject(ctypes.c_void_p(handle), ctypes.c_void_p(kernel.GetCurrentProcess())):
        raise OSError(ctypes.get_last_error(), "Could not contain Magnitude's process tree")
    return handle  # Retained until this process exits; the OS closes this handle and ends all children.


def environment(data: pathlib.Path, port: int) -> dict[str, str]:
    env = os.environ.copy()
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port + 1 if port < 65535 else 0))
        except OSError:
            probe.bind(("127.0.0.1", 0))
        engine_port = probe.getsockname()[1]
    env.update({"MAGNITUDE_DEV_DATA_DIR": str(data), "MAGNITUDE_DESKTOP_STATE_DIR": str(data.with_name(data.name + "-owner")),
                "MAGNITUDE_DEV_PORT": str(port), "MAGNITUDE_PORT": str(port), "MAGNITUDE_ENGINE_PORT": str(engine_port),
                "MAGNITUDE_CLI_LAUNCHER_PROTOCOL": "1"})
    return env


def cli(runtime: pathlib.Path, env: dict[str, str], *args: str, timeout: int = 60) -> dict[str, Any]:
    result = subprocess.run([str(runtime), *args, "--json"], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), stdin=subprocess.DEVNULL)
    if result.returncode:
        raise RuntimeError("Magnitude " + " ".join(args[:2]) + " failed: " + (result.stderr or result.stdout)[-1000:])
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise RuntimeError("Magnitude returned unexpected CLI data")
    return payload


def wait_for_api(port: int, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Magnitude exited before its API became available ({process.returncode})")
        try:
            with OPENER.open(f"http://127.0.0.1:{port}/inference/v1/models", timeout=3):
                return
        except OSError:
            time.sleep(1)
    raise TimeoutError("Magnitude did not start within 30 minutes")


def configure_folders(runtime: pathlib.Path, env: dict[str, str], model: pathlib.Path) -> None:
    """Scan only the chosen directory in the private instance, leaving other apps' files untouched."""
    locations = cli(runtime, env, "models", "folders", "list").get("locations", [])
    names = {"HuggingFaceCache": "huggingface-cache", "LmStudio": "lm-studio", "LlamaCpp": "llama-cpp", "Ollama": "ollama"}
    for location in locations:
        if location.get("enabled") and location.get("kind") in names:
            cli(runtime, env, "models", "folders", "disable", names[location["kind"]])
    existing = [pathlib.Path(item["path"]).resolve() for location in locations if not location.get("automatic") for item in location.get("paths", []) if item.get("path")]
    for folder in existing:
        if folder != model.parent:
            cli(runtime, env, "models", "folders", "remove", str(folder))
    if model.parent not in existing:
        cli(runtime, env, "models", "folders", "add", str(model.parent))


def select_model(runtime: pathlib.Path, env: dict[str, str], model: pathlib.Path, process: subprocess.Popen) -> str:
    size = model.stat().st_size
    same_size = [p for p in model.parent.rglob("*.gguf") if p.is_file() and p.stat().st_size == size]
    if len(same_size) != 1 or same_size[0].resolve() != model:
        raise ValueError("The selected directory contains ambiguous equal-size GGUF files. Put this pack in its own folder.")
    deadline = time.monotonic() + 180
    while process.poll() is None and time.monotonic() < deadline:
        catalog = cli(runtime, env, "models", "list")
        matched = [item for item in catalog.get("models", []) if item.get("storageBytes") == size and item.get("origin", {}).get("_tag") == "Found"]
        if len(matched) == 1 and not catalog.get("initializing", False):
            return str(matched[0]["modelId"])
        for item in catalog.get("unsupported", []):
            if item.get("path") and pathlib.Path(item["path"]).resolve() == model:
                raise ValueError("Magnitude cannot run this GGUF: " + str(item.get("detail", "Unsupported model")))
        time.sleep(2)
    raise RuntimeError("Magnitude could not uniquely identify the selected GGUF. Check its architecture and model folder.")


def write_status(data: pathlib.Path, name: str, payload: dict[str, Any]) -> None:
    path = data / name
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, path)


def await_residency(runtime: pathlib.Path, env: dict[str, str], model_id: str, process: subprocess.Popen, data: pathlib.Path) -> dict[str, Any]:
    """A CLI load request is asynchronous. Only a Ready residency proves the selected weights are loaded."""
    deadline = time.monotonic() + TIMEOUT
    while process.poll() is None and time.monotonic() < deadline:
        detail = cli(runtime, env, "models", "show", model_id).get("model", {})
        residency = detail.get("acquisitionState", {}).get("residencyState", {})
        phase = residency.get("_tag", "Pending")
        if phase == "Ready":
            return residency
        if phase == "Failed":
            raise RuntimeError("Magnitude model loading failed: " + json.dumps(residency.get("failure", {}))[:1000])
        stage = residency.get("stage", {})
        stage_name = stage.get("_tag", "") if isinstance(stage, dict) else str(stage or "")
        write_status(data, "lim-progress.json", {"phase": phase, "stage": stage_name})
        time.sleep(2)
    raise TimeoutError("Magnitude did not report a ready model within 30 minutes; check device memory and inference logs")


def run(options: argparse.Namespace) -> int:
    runtime, model, data = map(pathlib.Path, (options.runtime, options.model, options.data))
    data.mkdir(parents=True, exist_ok=True)
    configuration = data / "config.json"
    # This directory belongs solely to the manager's current profile.
    config = json.loads(configuration.read_text(encoding="utf-8")) if configuration.is_file() else {}
    config.update({"pinnedVersion": options.version, "autoDownloadUpdates": False, "network": {"enabled": False, "port": options.port}})
    configuration.write_text(json.dumps(config), encoding="utf-8")
    owner_job = own_windows_job()
    env = environment(data, options.port)
    process = subprocess.Popen([str(runtime), "serve"], env=env, stdin=subprocess.DEVNULL)
    try:
        write_status(data, "lim-progress.json", {"phase": "Starting private service"})
        wait_for_api(options.port, process)
        write_status(data, "lim-progress.json", {"phase": "Inspecting model folder"})
        print("Inspecting Magnitude model folder", flush=True)
        configure_folders(runtime, env, model)
        model_id = select_model(runtime, env, model, process)
        print("Configuring " + model_id, flush=True)
        write_status(data, "lim-progress.json", {"phase": "Configuring context"})
        cli(runtime, env, "models", "context", model_id, str(options.context), timeout=180)
        write_status(data, "lim-progress.json", {"phase": "Configuring drafter"})
        cli(runtime, env, "models", "drafter", model_id, options.drafter, timeout=180)
        write_status(data, "lim-progress.json", {"phase": "Loading weights"})
        print("Loading " + model_id, flush=True)
        cli(runtime, env, "models", "load", model_id, timeout=TIMEOUT)
        residency = await_residency(runtime, env, model_id, process, data)
        write_status(data, "lim-ready.json", {"modelId": model_id, "allocation": residency.get("allocation")})
        return process.wait()
    finally:
        if process.poll() is None:
            process.terminate()
        # Keep handle open for kill-on-close when this wrapper exits.
        _ = owner_job


# ===== 3. RUN =====
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("runtime", "model", "data", "version", "drafter"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--context", type=int, required=True)
    try:
        sys.exit(run(parser.parse_args()))
    except Exception as exc:
        print("Magnitude adapter: " + str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
