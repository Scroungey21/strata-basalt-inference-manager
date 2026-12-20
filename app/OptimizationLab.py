# FILE: OptimizationLab.py
# WHAT: Runs a bounded comparison of live CPU budgets using the existing Performance Lab.
# ROLE: services
# TALKS TO: nothing (process and performance operations are injected)
# ===== 1. SETUP =====
from __future__ import annotations

import json
import pathlib
import threading
from typing import Any, Callable


# ===== 2. FUNCTIONS =====
class OptimizationLab:
    def __init__(self, root: pathlib.Path, active: Callable[[], dict[str, Any]], apply_cpu: Callable[..., None],
                 start_benchmark: Callable[..., dict[str, Any]], benchmark_status: Callable[[], dict[str, Any]], cancel_benchmark: Callable[[], dict[str, Any]]):
        self.path = root / "optimization-history.json"
        self.active, self.apply_cpu = active, apply_cpu
        self.start_benchmark, self.benchmark_status, self.cancel_benchmark = start_benchmark, benchmark_status, cancel_benchmark
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.job = {"running": False, "phase": "idle", "trials": [], "message": "No comparison yet"}
        try:
            previous = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(previous, dict) and not previous.get("running"):
                self.job.update(previous)
        except (OSError, ValueError):
            pass

    def status(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.job))

    def start(self) -> dict[str, Any]:
        with self.lock:
            if self.job["running"] or self.benchmark_status().get("running"):
                raise ValueError("Wait for the active performance test")
            initial = self.active()
            if not initial.get("generation") or initial.get("cpuCap") is None:
                raise ValueError("CPU comparisons require a ready engine with an applied Windows CPU limit")
            self.stop.clear()
            self.job = {"running": True, "phase": "starting", "trials": [], "message": "Preparing CPU comparisons"}
            threading.Thread(target=self._worker, args=(initial,), daemon=True, name="OptimizationLab").start()
            return self.status()

    def cancel(self) -> dict[str, Any]:
        self.stop.set()
        if self.job.get("running"):
            self.cancel_benchmark()
        return self.status()

    def _trial(self, generation: Any, cap: int) -> dict[str, Any]:
        self.apply_cpu(generation, cap)
        run = self.start_benchmark({"suite": "quick", "repeats": 2, "maxTokens": 64})
        while True:
            if self.stop.wait(.5) or self.active().get("generation") != generation:
                self.cancel_benchmark()
                raise InterruptedError("Comparison cancelled or active engine changed")
            status = self.benchmark_status()
            if status.get("id") != run.get("id"):
                raise RuntimeError("Performance run changed during comparison")
            if not status.get("running"):
                if status.get("phase") != "complete":
                    raise RuntimeError(status.get("error") or "Benchmark did not complete")
                return {"cpuCap": cap, "runId": run["id"], "summary": status["result"]["summary"]}

    # WHY LONG: the original CPU limit must be restored on success, cancellation and failure.
    def _worker(self, initial: dict[str, Any]) -> None:
        generation, original_cap = initial["generation"], initial["cpuCap"]
        try:
            for cap in (65, 80, 95):
                if self.stop.is_set():
                    raise InterruptedError("Comparison cancelled")
                with self.lock:
                    self.job.update(phase="benchmarking", message=f"Benchmarking {cap}% CPU budget")
                result = self._trial(generation, cap)
                with self.lock:
                    self.job["trials"].append(result)
            with self.lock:
                measured = [trial for trial in self.job["trials"] if trial["summary"].get("medianDecodeTokensPerSecond") is not None]
                winner = max(measured, key=lambda trial: trial["summary"]["medianDecodeTokensPerSecond"]) if measured else None
                self.job.update(phase="complete", message="Comparison complete; original CPU budget restored", recommendation=winner)
        except InterruptedError as exc:
            with self.lock:
                self.job.update(phase="cancelled", message=str(exc))
        except Exception as exc:
            with self.lock:
                self.job.update(phase="error", message=str(exc))
        finally:
            try:
                if self.active().get("generation") == generation:
                    self.apply_cpu(generation, original_cap)
            except Exception as exc:
                with self.lock:
                    self.job.update(phase="error", message="CPU limit restoration failed: " + str(exc))
            with self.lock:
                self.job["running"] = False
                try:
                    pending = self.path.with_suffix(".tmp")
                    pending.write_text(json.dumps({**self.job, "initial": initial}, indent=2), encoding="utf-8")
                    pending.replace(self.path)
                except OSError:
                    self.job["message"] += " · Comparison history could not be saved"


# ===== 3. RUN =====
# Imported by StrataManager; comparisons run only from an explicit request.
