# FILE: StrataServer.py
# WHAT: Starts Strata's own OpenAI-compatible server (control component serve/server.py) for a .strata model.
# ROLE: adapters
# TALKS TO: nothing
# EDIT HERE: engine_arguments for profile -> engine flags; CLEARED_ENVIRONMENT for variables the child must not inherit
"""Why this exists.

`strata-q4-lite.exe` is not an HTTP server. It is an engine that Strata's
Python server drives over stdin/stdout: it prints `READY <context>` and stops
when its input closes. The OpenAI/Anthropic API comes from the control
component (`components/control/<version>/serve/server.py`), started with a
small JSON run config. This module finds that component, prepares the
tokenizer form `server.py` reads (with Strata's own `tools/strata_tokenizer.py`),
writes the run config into the manager's folder and returns the command.

Nothing is written into Strata's install, its settings or the model folder.
`strata launch` is deliberately not used: it registers custom builds, writes
profiles and can change Strata's data folder.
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
import tempfile
from typing import Any

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Variables a user sets for their own Strata clients. Inherited, they make the server
# require that key or refuse to start ("telemetry_read_key must differ ...").
CLEARED_ENVIRONMENT = ("STRATA_API_KEY", "STRATA_TELEMETRY_KEY", "STRATA_URL", "PYTHONHOME", "PYTHONPATH")
# The pre-tokenizer Strata's setup uses per family (setup.py: qwen4_family.TOKENIZER_PRE).
QWEN_TOKENIZER_PRE = "qwen35"
TOKENIZER_TIMEOUT_SECONDS = 300
VALID_KV = {"int8", "fp16", "q4_0", "k8v4", "fp8"}


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def _control_in(folder: pathlib.Path) -> dict[str, Any] | None:
    python, server = folder / "python" / "python.exe", folder / "serve" / "server.py"
    if not (python.is_file() and server.is_file()):
        return None
    return {"root": str(folder), "python": str(python), "server": str(server), "tools": str(folder / "tools"),
            "version": folder.name}


def find_control(engine_path: str) -> dict[str, Any] | None:
    """The control component for an engine: managed sibling `control/`, else the Strata install's active one."""
    engine = pathlib.Path(engine_path).resolve()
    managed = _control_in(engine.parent / "control")
    if managed:
        return managed
    for parent in engine.parents:
        if parent.name.lower() != "components":
            continue
        controls = parent / "control"
        try:
            active = json.loads((controls / "active.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            active = None
        folder = str(active.get("folder") or active.get("version") or "") if isinstance(active, dict) else ""
        found = _control_in(controls / folder) if folder else None
        if found:
            return found
        versions = sorted((p for p in controls.glob("*") if p.is_dir()), key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"\D+", p.name)], reverse=True)
        return next((c for c in map(_control_in, versions) if c), None)
    return None

def child_environment() -> dict[str, str]:
    env = os.environ.copy()
    for name in CLEARED_ENVIRONMENT:
        env.pop(name, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # never write __pycache__ into Strata's install
    return env


def has_tokenizer_files(folder: pathlib.Path) -> bool:
    """server.py reads both files; a folder with only one of them is a half-finished conversion."""
    return (folder / "vocab.json").is_file() and (folder / "merges.txt").is_file()


def convert_tokenizer(raw: pathlib.Path, control: dict[str, Any], destination: pathlib.Path) -> None:
    """Run Strata's own converter (its python and tools) from `raw` into `destination`."""
    script = ("import sys; sys.path.insert(0, sys.argv[1]); import strata_tokenizer as t; "
              "c = t.extract_hf(sys.argv[2], sys.argv[3], pre=sys.argv[4]); print(c['vocab_size'], c['n_merges'])")
    done = subprocess.run([control["python"], "-c", script, control["tools"], str(raw), str(destination), QWEN_TOKENIZER_PRE],
                          capture_output=True, text=True, timeout=TOKENIZER_TIMEOUT_SECONDS, env=child_environment(),
                          cwd=control["root"], creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    if done.returncode != 0 or not has_tokenizer_files(destination / "tokenizer"):
        raise RuntimeError("Strata's tokenizer conversion failed: " + (done.stderr or done.stdout).strip()[-600:])


def prepare_tokenizer(model_path: str, control: dict[str, Any], cache_root: pathlib.Path) -> str:
    """Return a tokenizer folder server.py can read, converting the model's HF tokenizer once if needed."""
    model_dir = pathlib.Path(model_path).resolve().parent
    for ready in (model_dir / "tokenizer", model_dir):
        if has_tokenizer_files(ready):
            return str(ready)
    raw = next((d for d in (model_dir / "tokenizer", model_dir) if (d / "tokenizer.json").is_file()), None)
    if raw is None:
        raise ValueError(f"No tokenizer was found beside {pathlib.Path(model_path).name}. Strata needs the model's tokenizer folder (tokenizer.json) next to the .strata file.")
    if "qwen" not in pathlib.Path(model_path).name.lower() and "qwen" not in str(model_dir).lower():
        raise ValueError("The manager can prepare tokenizers for Qwen-family Strata models only. Start this model once in the Strata app so it prepares its own tokenizer pack.")
    key = hashlib.sha256((raw / "tokenizer.json").read_bytes()).hexdigest()[:16]
    cached = cache_root / key
    if has_tokenizer_files(cached / "tokenizer"):
        return str(cached / "tokenizer")
    # Convert beside the cache and rename into place: a crash mid-conversion can never look like a finished cache.
    cache_root.mkdir(parents=True, exist_ok=True)
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"{key}.", suffix=".tmp", dir=cache_root))
    try:
        convert_tokenizer(raw, control, work)
        shutil.rmtree(cached, ignore_errors=True)  # an older half-finished conversion
        os.replace(work, cached)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        if not has_tokenizer_files(cached / "tokenizer"):  # another manager may have finished it first
            raise
    return str(cached / "tokenizer")

def engine_arguments(profile: dict[str, Any], context: int) -> list[str]:
    """Engine flags for a profile, in the form Strata's own run configs use."""
    args = ["--model", str(profile["Model"]), "--max-ctx", str(context)]
    for field, flag in (("Ple", "--ple-gguf"), ("Vision", "--vision")):
        value = str(profile.get(field) or "")
        if value and pathlib.Path(value).is_file():
            args += [flag, value]
    if str(profile.get("Kv") or "") in VALID_KV:
        args += ["--kv", str(profile["Kv"])]
    return args


def mtp_settings(profile: dict[str, Any]) -> dict[str, Any]:
    """The MTP drafter as Strata's own run configs give it: server keys in auto mode, not raw engine flags.

    Forcing `--mtp` on the engine made it pin RAM it did not have and exit; in "auto"
    the server and engine decide at start whether the drafter fits and pays.
    """
    mtp = str(profile.get("Mtp") or "")
    if not mtp or not pathlib.Path(mtp).exists() or not profile.get("UseMtp", True):
        return {}
    settings: dict[str, Any] = {"qwen4_mtp": mtp, "qwen4_mtp_mode": "auto"}
    try:
        spec = int(profile.get("Spec") or 0)
    except (TypeError, ValueError):  # a hand-edited profile; no speculation is a safe default
        spec = 0
    if spec > 0:
        settings["qwen4_mtp_spec"] = spec
    return settings


def nemochonk_tokenizer(model_path: str, control: dict[str, Any], cache_root: pathlib.Path) -> str:
    """Convert the pack's original Tekken tokenizer in a manager-owned directory."""
    raw = pathlib.Path(model_path).resolve().parent / "tokenizer"
    files = [raw / name for name in ("tokenizer.json", "chat_template.jinja")]
    if not all(path.is_file() for path in files):
        raise ValueError("Mistral 5 Nano requires tokenizer/tokenizer.json and chat_template.jinja from the same pack")
    key = "nemo-" + hashlib.sha256(b"\0".join(path.read_bytes() for path in files)).hexdigest()[:24]
    target = cache_root / key
    expected = ("vocab.json", "merges.txt", "token_type.json", "tokenizer.json", "chat_template.jinja")
    if all((target / name).is_file() for name in expected):
        return str(target)
    cache_root.mkdir(parents=True, exist_ok=True)
    work = pathlib.Path(tempfile.mkdtemp(prefix=key + ".", dir=cache_root))
    try:
        script = "import sys; sys.path.insert(0,sys.argv[1]); import nemochonk_tokenizer as t; t.convert_files(sys.argv[2],sys.argv[3],sys.argv[4])"
        result = subprocess.run([control["python"], "-c", script, control["tools"], *map(str, files), str(work)],
                                capture_output=True, text=True, timeout=TOKENIZER_TIMEOUT_SECONDS, env=child_environment(),
                                cwd=control["root"], creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
        if result.returncode or not all((work / name).is_file() for name in expected):
            raise RuntimeError("NemoChonk tokenizer conversion failed: " + (result.stderr or result.stdout)[-600:])
        if target.exists():
            shutil.rmtree(target)
        os.replace(work, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return str(target)


def nemochonk_configuration(profile: dict[str, Any], context: int, control: dict[str, Any], cache_root: pathlib.Path, preview: bool = False) -> dict[str, Any]:
    """NemoChonk's separate protocol and tokenizer; Qwen flags have no meaning here."""
    config = {"arch": "nemochonk", "args": ["--model", str(profile["Model"]), "--ctx", str(context)],
              "tokenizer": "(prepared on launch)" if preview else nemochonk_tokenizer(str(profile["Model"]), control, cache_root)}
    for field, key in (("Mtp", "nemochonk_dmtp5"), ("Vision", "nemochonk_vision")):
        path = str(profile.get(field) or "")
        if path and pathlib.Path(path).is_file() and (field != "Mtp" or profile.get("UseMtp", False)):
            config[key] = str(pathlib.Path(path).resolve())
    return config


def build_command(engine_path: str, profile: dict[str, Any], port: int, context: int,
                  config_dir: pathlib.Path, tokenizer_cache: pathlib.Path, log_path: pathlib.Path,
                  vram_reserve_mib: int = 0, api_monitor: bool = False, preview: bool = False) -> dict[str, Any]:
    """Everything needed to start the server: executable, arguments, cwd, environment and file paths.

    `api_monitor` turns on the server's request monitor (prompts and answers kept in memory, last 100) that the
    Monitor page reads. `vram_reserve_mib` is video memory the engine keeps free for other programs."""
    control = find_control(engine_path)
    if not control:
        raise ValueError("Strata's server component (components\\control) was not found for this engine. Run Install / update everything to add it beside the engine.")
    raw_id = str(profile.get("Id") or "profile")
    # The hash keeps ids that differ only in characters the readable part drops ("a b" and "a/b") from sharing files.
    profile_id = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_id) + "-" + hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
    nemo = profile.get("RuntimeKind") == "strata-nemochonk"
    family = (nemochonk_configuration(profile, context, control, tokenizer_cache, preview) if nemo else
              {"args": engine_arguments(profile, context), "tokenizer": "(prepared on launch)" if preview else prepare_tokenizer(str(profile["Model"]), control, tokenizer_cache),
               "arch": "qwen4exp_q4_lite", **mtp_settings(profile)})
    config = {"exe": str(pathlib.Path(engine_path).resolve()), "cwd": control["root"],
              "model_name": str(profile.get("Name") or pathlib.Path(str(profile["Model"])).stem), "log": str(log_path), **family}
    if vram_reserve_mib > 0:
        if nemo:
            config["vram_reserve_mib"] = vram_reserve_mib
        else:
            config["args"] += ["--vram-reserve-mib", str(vram_reserve_mib)]
    if api_monitor:
        config["api_monitor"] = True
    config_path = config_dir / f"strata-{profile_id}.json"
    ready_file = config_dir / f"strata-{profile_id}.ready.json"
    if not preview:
        config_dir.mkdir(parents=True, exist_ok=True)
        ready_file.unlink(missing_ok=True)
        config_path.write_text(json.dumps(config, indent=1), encoding="utf-8")
    args = [control["server"], "--engine", "strata", "--config", str(config_path), "--host", "127.0.0.1",
            "--port", str(port), "--no-api-key", "--ready-file", str(ready_file)]
    return {"executable": control["python"], "args": args, "cwd": control["root"], "env": child_environment(),
            "config": config, "configPath": str(config_path), "readyFile": str(ready_file), "control": control}


# ===== 3. RUN: what executes when this file is used =====
# (none: imported by StrataManager.py)
