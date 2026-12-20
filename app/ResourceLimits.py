# FILE: ResourceLimits.py
# WHAT: Turns a resource preset (CPU, GPU, RAM, VRAM reserve) into the limits a launch can really enforce, and reports honestly which ones are in force.
# ROLE: services
# TALKS TO: nothing (pure functions; the manager passes in numbers and applies the result)
# EDIT HERE: NO_LIMIT_FROM_PERCENT and the *_DEFAULT_* values at the top
"""Why this exists: a limit shown on screen that nothing enforces is worse than no limit.

What each setting does on this machine:
  CPU    Windows job hard cap on the engine process, plus below-normal priority so the desktop stays smooth.
  GPU    The board's power limit, through nvidia-smi. Windows only allows that to an administrator.
  RAM    The engine keeps this much memory free (Strata: STRATA_RAM_KEEP_GIB, Basalt: ram-reserve-mib).
  VRAM   The engine keeps this much video memory free (both engines: --vram-reserve-mib / vram-reserve-mib).
RAM and VRAM are read by the engine at start, so a change while it runs applies at the next start.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import ctypes
from typing import Any

NO_LIMIT_FROM_PERCENT = 95  # a CPU or GPU share this high only adds throttling (and an administrator prompt) for no gain
# Below these the Windows display driver starts paging GPU memory to system RAM, and a number given on the engine's
# command line switches the engine's own floor rule off. 1536 is Strata's own rule for a display card; 700 is Basalt's default.
MIN_VRAM_RESERVE_MIB = {"strata-q4-lite": 1536, "basalt": 700}
BASALT_DEFAULT_RAM_RESERVE_MIB = 4096    # what a Basalt profile holds until the user types a number; then the user's number wins
BASALT_DEFAULT_VRAM_RESERVE_MIB = 700


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _chosen(profile_value: Any, default: int, derived: int) -> int:
    """The preset sets the reserve until the profile holds a number of its own."""
    try:
        value = int(profile_value)
    except (TypeError, ValueError):
        return derived
    return derived if value == default else value


def derive(preset: dict[str, Any], ram_total_gib: float, gpu_total_mib: float, profile: dict[str, Any], min_keep_gib: float) -> dict[str, Any]:
    """The limits one launch will ask for, from the preset and this machine's totals."""
    keep_gib = max(min_keep_gib, round(ram_total_gib * (100 - preset["ram"]) / 100, 1)) if ram_total_gib > 0 else 0.0
    floor = MIN_VRAM_RESERVE_MIB.get(str(profile.get("RuntimeKind") or "strata-q4-lite"), 1536)
    vram = max(floor, round(gpu_total_mib * preset["vramReserve"] / 100)) if gpu_total_mib > 0 else 0
    return {
        "cpuCap": preset["cpu"] if preset["cpu"] < NO_LIMIT_FROM_PERCENT else None,
        "gpuPercent": preset["gpu"] if preset["gpu"] < NO_LIMIT_FROM_PERCENT else None,
        "ramKeepGiB": keep_gib,
        "ramReserveMiB": _chosen(profile.get("BasaltRamReserveMiB"), BASALT_DEFAULT_RAM_RESERVE_MIB, round(keep_gib * 1024)) if keep_gib else BASALT_DEFAULT_RAM_RESERVE_MIB,
        "vramReserveMiB": _chosen(profile.get("BasaltVramReserveMiB"), BASALT_DEFAULT_VRAM_RESERVE_MIB, vram if gpu_total_mib > 0 else BASALT_DEFAULT_VRAM_RESERVE_MIB) if profile.get("RuntimeKind") == "basalt" else vram,
    }


def _row(key: str, label: str, requested: str, state: str, detail: str) -> dict[str, str]:
    return {"key": key, "label": label, "requested": requested, "state": state, "detail": detail}


def _cpu_row(now: dict[str, Any], launched: dict[str, Any], job_message: str) -> dict[str, str]:
    cap = now["cpuCap"]
    if cap is None:
        return _row("cpu", "CPU", "No limit", "inactive", "This setting leaves the CPU alone.")
    if not job_message.startswith("CPU hard cap"):
        return _row("cpu", "CPU", f"{cap}%", "unavailable", job_message or "Not applied")
    return _row("cpu", "CPU", f"{cap}%", "applied", f"Hard cap at {cap}% of all cores; the engine runs at below-normal priority so the desktop stays smooth.")


def _gpu_row(now: dict[str, Any], elevated: bool, gpu_message: str) -> dict[str, str]:
    percent = now["gpuPercent"]
    if percent is None:
        return _row("gpu", "GPU power", "No limit", "inactive", "This setting leaves the GPU's power limit alone.")
    requested = f"{percent}% of default"
    if not elevated:
        return _row("gpu", "GPU power", requested, "unavailable", "Windows only lets an administrator change a GPU's power limit. Start the manager as administrator to enable it.")
    if gpu_message.startswith("Not applied"):
        return _row("gpu", "GPU power", requested, "unavailable", gpu_message)
    return _row("gpu", "GPU power", requested, "applied", gpu_message or "Applied")


def _memory_row(key: str, label: str, now_value: float, launched_value: float, unit: str, kind: str) -> dict[str, str]:
    if not now_value:
        return _row(key, label, "No reserve", "inactive", "The engine uses its own default.")
    requested = f"{now_value:g} {unit} kept free"
    if now_value != launched_value:
        return _row(key, label, requested, "restart", f"Applies at the next start (this run keeps {launched_value:g} {unit} free).")
    return _row(key, label, requested, "applied", f"The engine reads this at start and keeps that much {label.split()[0]} free ({kind}).")


def caps_rows(now: dict[str, Any], launched: dict[str, Any], kind: str, elevated: bool, job_message: str, gpu_message: str) -> list[dict[str, str]]:
    """One row per limit for the Monitor and Serve pages: what was asked, whether it is in force, and why not."""
    if kind == "magnitude":
        return [_row("cpu", "CPU", "Engine managed", "inactive", "Magnitude owns the process tree."),
                _row("gpu", "GPU power", "Unchanged", "inactive", "Magnitude uses the device's current power configuration."),
                _row("ram", "RAM placement", "Automatic", "inactive", "Magnitude assesses host RAM and streams eligible weights."),
                _row("vram", "VRAM placement", "Automatic", "inactive", "Magnitude assesses device memory for the chosen context.")]
    engine = "Basalt" if kind == "basalt" else "Strata"
    ram_now = now["ramReserveMiB"] / 1024 if kind == "basalt" else now["ramKeepGiB"]
    ram_then = launched["ramReserveMiB"] / 1024 if kind == "basalt" else launched["ramKeepGiB"]
    return [_cpu_row(now, launched, job_message), _gpu_row(now, elevated, gpu_message),
            _memory_row("ram", "RAM reserve", round(ram_now, 1), round(ram_then, 1), "GiB", engine),
            _memory_row("vram", "VRAM reserve", now["vramReserveMiB"], launched["vramReserveMiB"], "MiB", engine)]


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
