# FILE: HardwareCalibration.py
# WHAT: Short, explicitly initiated local storage throughput and hardware calibration sample.
# ROLE: services
# TALKS TO: nothing
# ===== 1. SETUP =====
from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile
import time
from typing import Any, Callable

SAMPLE_BYTES = 64 * 1024 * 1024


# ===== 2. FUNCTIONS =====
class HardwareCalibration:
    def __init__(self, root: pathlib.Path, hardware: Callable[..., dict[str, Any]]):
        self.path, self.hardware = root / "hardware-calibration.json", hardware

    def read(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def measure(self, folder: str) -> dict[str, Any]:
        root = pathlib.Path(folder).resolve()
        if not root.is_dir() or shutil.disk_usage(root).free < SAMPLE_BYTES * 2:
            raise ValueError("Choose a storage folder with at least 128 MiB free")
        block = os.urandom(1024 * 1024)
        handle, path = tempfile.mkstemp(prefix=".lim-calibration-", suffix=".tmp", dir=root)
        sample = pathlib.Path(path)
        try:
            with os.fdopen(handle, "wb") as stream:
                started = time.perf_counter()
                for _ in range(SAMPLE_BYTES // len(block)):
                    stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
                write_seconds = time.perf_counter() - started
            with sample.open("rb") as stream:
                started = time.perf_counter()
                while stream.read(len(block)):
                    pass
                read_seconds = time.perf_counter() - started
        finally:
            sample.unlink(missing_ok=True)
        result = {"folder": str(root), "sampleBytes": SAMPLE_BYTES, "writeMiBPerSecond": round(64 / max(write_seconds, .001), 1),
                  "bufferedReadMiBPerSecond": round(64 / max(read_seconds, .001), 1), "hardware": self.hardware(force=True),
                  "measuredAt": time.strftime("%Y-%m-%d %H:%M:%S"), "note": "Sequential flushed write; read may be served from OS cache. Inference SSD throughput depends on the engine's access pattern."}
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)
        return result


# ===== 3. RUN =====
# Only a deliberate calibration request writes the short-lived storage sample.
