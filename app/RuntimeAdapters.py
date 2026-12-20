# FILE: RuntimeAdapters.py
# WHAT: Probes Strata Q4-Lite and Basalt executables, Python 3.12+ and CUDA 13 DLLs on this machine.
# ROLE: adapters
# TALKS TO: nothing
# EDIT HERE: probe_runtime for each engine's readiness rules
"""Runtime adapters for Local Inference Manager v5.

The adapters deliberately validate real executable interfaces and keep runtime
installations side-by-side. They do not download or overwrite engine binaries.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import os
import pathlib
import re
import shutil
import struct
import subprocess
from typing import Any, NamedTuple

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STRATA_KINDS = {"strata-q4-lite", "strata-nemochonk"}
RUNTIME_NAMES = {"strata-q4-lite": "Strata Q4-Lite", "strata-nemochonk": "Strata NemoChonk", "basalt": "Basalt", "magnitude": "Magnitude"}
MAGNITUDE_ARCHITECTURES = {"qwen35", "qwen35moe", "qwen4exp", "gemma4", "nemochonk", "mistral5", "nemotron_h_moe"}

if os.name == "nt":
    # Probing an engine whose DLLs are missing (for example cublas64_13.dll) would
    # otherwise raise a blocking "System Error" dialog. Child processes inherit
    # this mode, so the probe fails quietly and the manager reports it instead.
    try:
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)  # FAILCRITICALERRORS | NOGPFAULTERRORBOX
    except Exception:
        pass


_PYTHON_PROBE = "import sys; print(sys.executable); print(sys.version.split()[0])"
# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def is_nemochonk(path: str | pathlib.Path) -> bool:
    return bool(re.search(r"nemo[-_ ]?chonk|mistral[-_ ]?5[-_ ]?nano", pathlib.Path(path).name, re.IGNORECASE))


def runtime_for_model(path: str | pathlib.Path, requested: str = "") -> str:
    """Separate native Strata families; generic GGUF still requires an explicit adapter."""
    model = pathlib.Path(path)
    if model.suffix.lower() == ".strata":
        return "strata-nemochonk" if is_nemochonk(model) else "strata-q4-lite"
    if model.suffix.lower() == ".basalt":
        return "basalt"
    if model.suffix.lower() == ".gguf" and (requested == "magnitude" or gguf_architecture(model) in MAGNITUDE_ARCHITECTURES):
        return "magnitude"
    return ""


def gguf_architecture(path: pathlib.Path) -> str:
    """Read the architecture metadata only, never weights or remote code. Unrecognized files remain indexed."""
    max_header = 64 * 1024 * 1024
    widths = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    try:
        with path.open("rb") as stream:
            if stream.read(4) != b"GGUF" or struct.unpack("<I", stream.read(4))[0] not in {2, 3}:
                return ""
            _, count = struct.unpack("<QQ", stream.read(16))
            def length() -> int:
                return struct.unpack("<Q", stream.read(8))[0]
            def string() -> str:
                size = length()
                if size > max_header or stream.tell() + size > max_header:
                    raise ValueError("GGUF metadata exceeds inspection limit")
                return stream.read(size).decode("utf-8")
            def skip(kind: int, number: int = 1) -> None:
                if kind in widths:
                    stream.seek(number * widths[kind], 1)
                elif kind == 8 and number <= 500000:
                    for _ in range(number):
                        stream.seek(length(), 1)
                        if stream.tell() > max_header:
                            raise ValueError("GGUF metadata exceeds inspection limit")
                else:
                    raise ValueError("Unrecognized GGUF metadata type")
            for _ in range(min(count, 100000)):
                if stream.tell() >= max_header:
                    break
                name = string()
                kind = struct.unpack("<I", stream.read(4))[0]
                if name == "general.architecture" and kind == 8:
                    return string()
                if kind == 9:
                    child = struct.unpack("<I", stream.read(4))[0]
                    skip(child, length())
                else:
                    skip(kind)
    except (OSError, ValueError, UnicodeError, struct.error, OverflowError):
        pass
    return ""


def version_satisfies(version: str, minimum: str) -> bool:
    if not minimum:
        return True
    actual = re.search(r"(\d+)\.(\d+)\.(\d+)", str(version))
    required = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(minimum))
    return bool(actual and required and tuple(map(int, actual.groups())) >= tuple(map(int, required.groups())))

class ProbeResult(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def _run(path: str, args: list[str], timeout: int = 12, cwd: pathlib.Path | None = None,
         env: dict[str, str] | None = None) -> ProbeResult | None:
    """Run one probe; None when it could not start or timed out.

    stdin is closed so a probe that asks a question gets end-of-input instead of
    waiting on the manager's console.
    """
    try:
        done = subprocess.run(
            [path, *args], cwd=str(cwd or pathlib.Path(path).resolve().parent),
            capture_output=True, text=True, timeout=timeout, errors="replace",
            creationflags=CREATE_NO_WINDOW, env=env, stdin=subprocess.DEVNULL,
        )
    except Exception:
        return None
    return ProbeResult(done.returncode, done.stdout or "", done.stderr or "")


def _output_text(result: ProbeResult | None) -> str:
    """What a probe printed, stdout then stderr (help text often goes to stderr); empty when it never ran."""
    return f"{result.stdout}\n{result.stderr}".strip() if result else ""


def _version(text: str) -> str:
    for pattern in (
        r"(?i)\b(?:version|v)\s*[:=]?\s*(\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?)",
        r"\b(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)\b",
    ):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return "Unknown"

def _verify_python312(executable: str, prefix: list[str]) -> dict[str, Any] | None:
    """Execute one candidate and accept it only when it really reports Python 3.12+."""
    result = _run(executable, [*prefix, "-c", _PYTHON_PROBE], timeout=15)
    # stdout only, so stderr warnings are never mistaken for the version line.
    lines = [x.strip() for x in result.stdout.splitlines() if x.strip()] if result else []
    if len(lines) < 2:
        return None
    version = lines[-1]
    match = re.match(r"(\d+)\.(\d+)", version)
    if not match or not (3, 12) <= (int(match.group(1)), int(match.group(2))) <= (3, 14):
        return None
    display = " ".join([executable, *prefix]) + f" ({version})"
    return {"executable": executable, "args": list(prefix), "version": version,
            "pythonPath": lines[-2], "display": display}


def find_python312() -> dict[str, Any] | None:
    """Return a verified Python 3.12+ invocation, or None.

    Order: the Windows py launcher (3.13, then 3.12, then the newest "3"), PATH
    executables, then the standard per-user and machine-wide install folders.
    Every candidate is executed and its version confirmed; a name on PATH is
    never trusted on its own.
    """
    home = pathlib.Path.home()
    local = pathlib.Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    launcher = shutil.which("py.exe") or shutil.which("py")
    if not launcher and os.name == "nt":
        alias = local / "Microsoft" / "WindowsApps" / "py.exe"
        if alias.is_file():
            launcher = str(alias)
    if launcher:
        for prefix in (["-3.13"], ["-3.12"], ["-3.14"], ["-3"]):
            found = _verify_python312(launcher, prefix)
            if found:
                return found
    candidates = [shutil.which(name) for name in ("python3.13.exe", "python3.12.exe", "python.exe", "python3.exe", "python3")]
    if os.name == "nt":
        program_files = pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        candidates += [
            str(local / "Programs" / "Python" / "Python313" / "python.exe"),
            str(local / "Programs" / "Python" / "Python312" / "python.exe"),
            str(program_files / "Python313" / "python.exe"),
            str(program_files / "Python312" / "python.exe"),
        ]
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        key = os.path.normcase(os.path.abspath(candidate))
        if key in seen or not pathlib.Path(candidate).is_file():
            continue
        seen.add(key)
        found = _verify_python312(candidate, [])
        if found:
            return found
    return None


def find_cuda13_libraries(root: pathlib.Path | str | None = None) -> dict[str, Any]:
    """Locate CUDA 13 runtime DLLs and return directories to prepend to PATH.

    Searches, in order: the release's own isolated .venv (where the manager
    installs the NVIDIA runtime wheels), PATH, CUDA_PATH variables and the
    standard Toolkit folder.
    """
    names = {"cudart": "cudart64_13.dll", "cublas": "cublas64_13.dll"}
    dirs: list[pathlib.Path] = []
    if root:
        nvidia = pathlib.Path(root) / ".venv" / "Lib" / "site-packages" / "nvidia"
        if nvidia.is_dir():
            try:
                for filename in names.values():
                    dirs.extend(x.parent for x in nvidia.rglob(filename))
            except OSError:
                pass
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry.strip(): dirs.append(pathlib.Path(entry.strip().strip('"')))
    for variable in ("CUDA_PATH", "CUDA_PATH_V13_0", "CUDA_PATH_V13_1", "CUDA_PATH_V13_2"):
        value = os.environ.get(variable)
        if value:
            dirs.append(pathlib.Path(value) / "bin")
            dirs.append(pathlib.Path(value))
    program_files = pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    cuda_root = program_files / "NVIDIA GPU Computing Toolkit" / "CUDA"
    if cuda_root.is_dir():
        try: dirs.extend(x / "bin" for x in sorted(cuda_root.glob("v13*"), reverse=True))
        except OSError: pass
    unique: list[pathlib.Path] = []
    seen: set[str] = set()
    for directory in dirs:
        try:
            resolved = directory.resolve()
            key = os.path.normcase(str(resolved))
            if key not in seen and resolved.is_dir():
                seen.add(key); unique.append(resolved)
        except OSError: pass
    found = {key: "" for key in names}
    for directory in unique:
        for key, filename in names.items():
            candidate = directory / filename
            if candidate.is_file() and not found[key]: found[key] = str(directory)
    paths = sorted(set(value for value in found.values() if value))
    missing = [names[key] for key, value in found.items() if not value]
    return {"available": not missing, "libraries": found, "directories": paths, "missing": missing}


def _basalt_gpu_compatibility() -> dict[str, Any]:
    """Read nvidia-smi inventory; never infer Blackwell support from the GPU name."""
    tool = shutil.which("nvidia-smi.exe") or shutil.which("nvidia-smi")
    if not tool:
        return {"status": "Unknown", "supported": None, "gpus": [], "driver": "", "message": "nvidia-smi was not found; GPU compute capability could not be checked."}
    result = _run(tool, ["--query-gpu=name,compute_cap,driver_version", "--format=csv,noheader,nounits"], timeout=8)
    if result is None:
        return {"status": "Unknown", "supported": None, "gpus": [], "driver": "", "message": "nvidia-smi could not be run (blocked, broken or timed out)."}
    if result.returncode != 0:
        return {"status": "Unknown", "supported": None, "gpus": [], "driver": "", "message": (result.stderr or result.stdout or "nvidia-smi query failed").strip()}
    records = []
    for line in result.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3: continue
        try: cap = float(parts[1])
        except ValueError: cap = None
        records.append({"name": parts[0], "computeCapability": cap, "driver": parts[2], "supported": bool(cap is not None and cap >= 12.0)})
    if not records:
        return {"status": "Unknown", "supported": None, "gpus": [], "driver": "", "message": "No NVIDIA devices were returned by nvidia-smi."}
    supported = any(x["supported"] for x in records)
    drivers = sorted(set(x["driver"] for x in records if x.get("driver")))
    return {"status": "Compatible" if supported else "Unsupported", "supported": supported, "gpus": records, "driver": ", ".join(drivers), "message": "At least one Blackwell sm_120 GPU was detected." if supported else "Basalt's Windows x64 build requires a Blackwell sm_120 GPU; none was detected."}

def probe_runtime(path: str, kind: str) -> dict[str, Any]:
    p = pathlib.Path(path).expanduser().resolve()
    if not p.is_file():
        raise ValueError(f"Runtime executable does not exist: {p}")
    if p.suffix.lower() != ".exe" and os.name == "nt":
        raise ValueError("Select a Windows .exe runtime executable")

    if kind in {"strata-q4-lite", "strata-nemochonk"}:
        version_result, features_result, help_result = (_run(str(p), [flag]) for flag in ("--version", "--features", "--help"))
        version_text, features_text, help_text = map(_output_text, (version_result, features_result, help_result))
        family_version = re.search(rf"\b{re.escape(kind)}\s+v?(\d+\.\d+\.\d+)", version_text, re.IGNORECASE)
        flags = sorted(set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9-]*", help_text)))
        feature_map = {k.strip(): v.strip() for k, v in re.findall(r"([a-zA-Z][a-zA-Z0-9_-]*)\s*=\s*([^\s,]+)", features_text)}
        # --port is optional. Several Q4-Lite builds expose the OpenAI server on
        # their documented loopback default (8080) without a --port switch. The
        # manager can publish the requested endpoint through its own TCP relay.
        # The executable's presence is the availability signal. Some Q4-Lite
        # builds emit a reduced/empty --help response (or use a different help
        # layout), so parsed flag absence must never make a downloaded engine
        # appear unavailable. The adapter knows the documented serve contract;
        # optional switches remain capability-gated and the live API is tested.
        probe_failed = help_result is None and version_result is None
        has_serve = "--serve" in flags or feature_map.get("serve") == "1"
        has_model = "--model" in flags
        messages = []
        if kind == "strata-nemochonk":
            if not family_version:
                messages.append("NemoChonk version could not be verified; the Control adapter will validate the model on launch.")
        else:
            if not has_serve: messages.append("--serve was not parsed from --help; the Q4-Lite adapter will still try the documented server command.")
            if not has_model: messages.append("--model was not parsed from --help; the Q4-Lite adapter will still pass the selected .strata file.")
        if probe_failed: messages.append("CLI help/version probing was inconclusive; executable exists and launch will perform a live API readiness check.")
        return {
            "kind": kind, "path": str(p), "root": str(p.parent), "version": family_version.group(1) if family_version else _version(version_text),
            "features": feature_map, "flags": flags, "ready": True, "available": True,
            "compatible": True, "probeValidated": bool(has_serve and has_model),
            "portSupported": "--port" in flags, "serveSupported": has_serve, "modelSupported": has_model,
            "nativePort": 8080, "probeText": help_text[:12000],
            "status": "Ready" if has_serve and has_model else "Installed · adapter will validate on launch",
            "error": " ".join(messages),
        }

    if kind == "basalt":
        # Official Windows release archives place bin/basalt.exe beside serve/,
        # tools/, data/ and requirements.txt.
        root = p.parent.parent if p.parent.name.lower() == "bin" else p.parent
        cuda13 = find_cuda13_libraries(root)
        probe_env = os.environ.copy()
        if cuda13["directories"]:
            probe_env["PATH"] = os.pathsep.join(cuda13["directories"] + [probe_env.get("PATH", "")])
        version = _version(_output_text(_run(str(p), ["--version"], env=probe_env)))
        if version == "Unknown":
            # basalt.exe cannot start before its CUDA DLLs exist; the official
            # archive folder (basalt-v0.7.3-windows-x64) still names the release.
            folder = re.search(r"basalt-v?(\d+\.\d+\.\d+)", root.name, re.IGNORECASE)
            if folder:
                version = folder.group(1)
        version_match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
        version_tuple = tuple(int(x) for x in version_match.groups()) if version_match else None
        serve_dir = root / "serve"
        requirements = root / "requirements.txt"
        if not requirements.is_file() and (root / "uv.lock").is_file():
            requirements = root / "pyproject.toml"
        python = find_python312()
        serve_result = _run(str(p), ["serve", "--help"], timeout=18, env=probe_env)
        serve_help = _output_text(serve_result)
        lower_help = serve_help.lower()
        serve_supported = serve_result is not None and ("--config" in lower_help or ("usage" in lower_help and "serve" in lower_help))
        root_has_support = serve_dir.is_dir() and requirements.is_file()
        hardware = _basalt_gpu_compatibility()
        ready = root_has_support
        details: list[str] = []
        warnings: list[str] = []
        if not root_has_support:
            details.append("The complete Basalt release tree is required: bin/basalt.exe, serve/, and its dependency manifest must be from the same release archive.")
        if not python:
            warnings.append("Python 3.12+ is missing. The manager will attempt to install it automatically and create an isolated .venv on launch.")
        if not serve_supported:
            warnings.append("Basalt serve CLI probing was inconclusive. The complete release tree is present; the manager will prepare dependencies and validate the server when launched.")
        if not cuda13["available"]:
            warnings.append("CUDA 13 runtime libraries (" + ", ".join(cuda13["missing"]) + ") are not installed yet. The manager downloads them automatically into Basalt's isolated environment during setup.")
        if hardware["supported"] is False:
            warnings.append(hardware["message"])
        elif hardware["supported"] is None:
            warnings.append(hardware["message"])
        if hardware.get("driver"):
            warnings.append("Detected NVIDIA driver: " + hardware["driver"] + ". Basalt's Windows docs recommend a current driver.")
        if version_tuple and version_tuple < (0, 7, 0):
            warnings.append("Basalt GPU-share and pool-mode settings require the v0.7.0 feature set; this engine version will not expose them.")
        elif version_tuple is None:
            warnings.append("Basalt version could not be parsed; newer optional config features remain disabled until the runtime version is identifiable.")
        return {
            "kind": kind, "path": str(p), "root": str(root), "version": version,
            # These config capabilities were added/confirmed in the v0.7 line.
            # Unknown versions do not silently inherit newer configuration keys.
            "features": {
                "openai": version_tuple is not None,
                "anthropic": version_tuple is not None,
                "multiModelRouter": bool(version_tuple and version_tuple >= (0, 7, 0)),
                "gpuShare": bool(version_tuple and version_tuple >= (0, 7, 0)),
                "poolMode": bool(version_tuple and version_tuple >= (0, 7, 0)),
                "mistral5": bool(version_tuple and version_tuple >= (0, 9, 0)),
            },
            "flags": [], "ready": ready,
            "python": python, "pythonReady": bool(python), "python312": [python["display"]] if python else [],
            "serveDir": str(serve_dir) if serve_dir.is_dir() else "",
            "requirements": str(requirements) if requirements.is_file() else "",
            "cuda13": cuda13, "hardware": hardware, "warnings": warnings,
            "probeText": serve_help[:12000], "status": "Installed · dependency setup / launch validation pending" if ready else "Incomplete release tree",
            "error": " ".join(details),
        }

    if kind == "magnitude":
        version = _version(_output_text(_run(str(p), ["--version"])))
        help_text = _output_text(_run(str(p), ["--help"]))
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
        supported = bool(match and tuple(map(int, match.groups())) >= (0, 3, 41) and "serve" in help_text.lower())
        return {"kind": kind, "path": str(p), "root": str(p.parent), "version": version, "flags": [],
                "ready": supported, "compatible": supported, "serveSupported": supported, "features": {"openai": supported},
                "status": "Installed · local model validation pending" if supported else "Unsupported or inconclusive CLI version",
                "error": "" if supported else "Magnitude v0.3.41+ CLI with the serve command is required", "probeText": help_text[:12000]}

    raise ValueError(f"Unsupported runtime adapter: {kind}")


def runtime_identity(path: str, kind: str) -> str:
    import hashlib
    normalized = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(f"{kind}:{normalized}".encode("utf-8")).hexdigest()[:16]


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
