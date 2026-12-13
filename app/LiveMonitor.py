# FILE: LiveMonitor.py
# WHAT: Samples the running engine once a second, keeps 15 minutes of history and an event log, and builds the Monitor page's snapshot.
# ROLE: services
# TALKS TO: nothing (the manager hands it status_fn, probe_fn, hardware_fn, log_tail_fn and log_fn)
# EDIT HERE: SAMPLE_SECONDS, SERIES_LIMIT, and build_hints for the plain-words advice shown on the page
"""The Monitor page's data, in one place.

While an engine process exists, a background thread asks it for its live numbers every second
(probe_fn), merges them with what the manager knows about the process (status_fn) and the machine
(hardware_fn), and keeps the last SERIES_LIMIT samples. Nothing is written to disk: prompts and
answers are only fetched on request (see EngineProbe.request_detail) and never copied here.
Idle cost: one status read per second and no engine calls.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import collections
import threading
import time
from typing import Any, Callable

SAMPLE_SECONDS = 1.0
IDLE_SAMPLE_SECONDS = 5.0     # nobody is looking: poll the engine less often, which also lets Strata's own sampler slow down
WATCHED_WITHIN_SECONDS = 20.0
LOW_EXPERT_HIT_PCT = 60
SERIES_LIMIT = 900            # 15 minutes at one sample a second
EVENT_LIMIT = 200
EVENTS_SHOWN = 40
REQUESTS_SHOWN = 30
ACTIVE_REQUEST_STATES = {"queued", "loading", "reading", "generating", "running"}
LOG_TAIL_BYTES = 16384
GIB = 2**30


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def _sum(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(sum(present), 1) if present else None


def merge_gpus(probe_hw: dict[str, Any] | None, machine: dict[str, Any]) -> list[dict[str, Any]]:
    """GPU rows from the engine when it reports them, otherwise from the manager's own nvidia-smi reading."""
    if probe_hw and probe_hw.get("gpus"):
        return probe_hw["gpus"]
    return [{"index": g.get("index"), "name": g.get("name"), "util": g.get("util"), "memUsedMiB": g.get("memoryUsedMiB"),
             "memTotalMiB": g.get("memoryTotalMiB"), "tempC": None, "powerW": g.get("powerDrawW"), "powerLimitW": g.get("powerLimitW"),
             "clockMHz": None} for g in machine.get("gpus", [])]


def build_hints(snap: dict[str, Any]) -> list[dict[str, str]]:
    """Facts worth a second look, each from a number on the page. No guesses about the model."""
    hints: list[dict[str, str]] = []
    hardware, engine = snap.get("hardware") or {}, snap.get("engine") or {}
    for gpu in hardware.get("gpus") or []:
        used, total = gpu.get("memUsedMiB"), gpu.get("memTotalMiB")
        if used and total and used / total >= 0.97:
            hints.append({"level": "warn", "text": f"GPU {gpu.get('index')} memory is {used / total:.0%} full. A bigger VRAM reserve or a smaller context leaves room for the desktop."})
        if (gpu.get("tempC") or 0) >= 85:
            hints.append({"level": "warn", "text": f"GPU {gpu.get('index')} is at {gpu['tempC']:.0f} °C."})
        power, limit = gpu.get("powerW"), gpu.get("powerLimitW")
        if power and limit and power >= 0.97 * limit and (gpu.get("util") or 0) >= 80:
            hints.append({"level": "info", "text": f"GPU {gpu.get('index')} is drawing {power:.0f} W of its {limit:.0f} W power limit, so the limit is what holds its speed."})
    free = None if hardware.get("ramTotalGiB") is None or hardware.get("ramUsedGiB") is None else hardware["ramTotalGiB"] - hardware["ramUsedGiB"]
    if free is not None and free < 2:
        hints.append({"level": "warn", "text": f"Only {free:.1f} GiB of system RAM is free."})
    hit = ((engine.get("extras") or {}).get("lastRequest") or {}).get("expertHitPct")
    if hit is not None and hit < LOW_EXPERT_HIT_PCT:
        hints.append({"level": "info", "text": f"The expert cache hit rate was {hit:.0f}% in the last request; reads that missed went over PCIe or to disk. "
                                               "A smaller VRAM reserve (Performance preset) or a smaller context gives the engine more room for experts."})
    warning = (engine.get("extras") or {}).get("commitWarning")
    if warning:
        hints.append({"level": "warn", "text": f"The engine reports a Windows commit-limit warning: {warning}"})
    if (engine.get("queued") or 0) > 0:
        hints.append({"level": "info", "text": f"{engine['queued']} request(s) are waiting for the engine."})
    return hints


class LiveMonitor:
    def __init__(self, status_fn: Callable[[], dict[str, Any]], probe_fn: Callable[[str, int, str], dict[str, Any]],
                 hardware_fn: Callable[[], dict[str, Any]], log_tail_fn: Callable[[int], str], log_fn: Callable[[str, str], None]):
        self.status_fn, self.probe_fn, self.hardware_fn, self.log_tail_fn, self.log_fn = status_fn, probe_fn, hardware_fn, log_tail_fn, log_fn
        self.lock = threading.Lock()
        self.halt = threading.Event()
        self.thread: threading.Thread | None = None
        self.last_error = ""
        self.last_viewed = 0.0
        self._reset(None)

    # --- state of one engine process ---
    def _reset(self, pid: int | None) -> None:
        self.pid = pid
        self.started = time.time()
        self.ready_at: float | None = None
        self.series: collections.deque = collections.deque(maxlen=SERIES_LIMIT)
        self.events: collections.deque = collections.deque(maxlen=EVENT_LIMIT)
        self.seen: dict[str, str] = {}
        self.totals = {"requests": 0, "errors": 0, "promptTokens": 0, "outputTokens": 0}
        self.peaks = {"decode": 0.0, "prefill": 0.0}
        self.decode_sum, self.decode_count = 0.0, 0
        self.previous_read: tuple[float, int] | None = None
        self.latest: dict[str, Any] = {}
        self.active = False

    def _event(self, text: str, level: str = "info") -> None:
        self.events.append({"t": time.time(), "level": level, "text": text})

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="live-monitor", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.halt.set()

    def _loop(self) -> None:
        while not self.halt.wait(SAMPLE_SECONDS if time.time() - self.last_viewed < WATCHED_WITHIN_SECONDS else IDLE_SAMPLE_SECONDS):
            try:
                self._sample()
            except Exception as exc:  # the monitor must never take the manager down; the reason is logged once per kind
                if str(exc) != self.last_error:
                    self.last_error = str(exc)
                    self.log_fn(f"Live monitor sample failed: {exc!r}", "WARN")

    # --- one sample ---
    def _sample(self) -> None:
        status = self.status_fn()
        if not status.get("running"):
            return self._note_stopped(status)
        with self.lock:
            if status.get("pid") != self.pid:
                self._reset(status.get("pid"))
                self._event(f"Engine process started (PID {status.get('pid')}, {status.get('runtimeName') or status.get('runtimeKind')})")
            self.active = True
        if status.get("paused"):
            return
        probe = self.probe_fn(status.get("runtimeKind") or "strata-q4-lite", int(status.get("nativePort") or status.get("port") or 0), self.log_tail_fn(LOG_TAIL_BYTES))
        machine = self.hardware_fn()
        with self.lock:
            self._record(status, probe, machine)

    def _note_stopped(self, status: dict[str, Any]) -> None:
        with self.lock:
            if self.active:
                self.active = False
                code = status.get("exitCode")
                self._event("Engine stopped" + (f" (exit code {code})" if code not in (None, 0) else ""), "warn" if code not in (None, 0) else "info")
            if status.get("message") and self.latest:
                self.latest["status"] = status

    def _record(self, status: dict[str, Any], probe: dict[str, Any], machine: dict[str, Any]) -> None:
        now = time.time()
        gpus = merge_gpus(probe.get("hardware"), machine)
        live = probe.get("live") or {}
        if probe.get("reachable") and probe.get("state") not in ("starting", "loading") and self.ready_at is None:
            self.ready_at = now
            self._event(f"Model ready after {now - self.started:.0f} s", "good")
        sample = {"t": round(now, 2), "state": probe.get("state"), "decode": live.get("tokS") if probe.get("state") == "generating" else None,
                  "prefill": self._prefill_rate(now, live), "queued": probe.get("queued"), "gpuUtil": gpus[0].get("util") if gpus else None,
                  "vramMiB": _sum([g.get("memUsedMiB") for g in gpus]), "vramTotalMiB": _sum([g.get("memTotalMiB") for g in gpus]),
                  "powerW": _sum([g.get("powerW") for g in gpus]), "tempC": max([g.get("tempC") or 0 for g in gpus], default=None) or None,
                  "cpuPct": status.get("cpuPct"), "procRamGiB": round(status["processRam"] / GIB, 2) if status.get("processRam") else None,
                  "sysRamUsedGiB": round((machine.get("ramTotal", 0) - machine.get("ramAvailable", 0)) / GIB, 2) if machine.get("ramTotal") else None,
                  "ctxUsed": ((live.get("promptTokens") or 0) + (live.get("generated") or 0)) if probe.get("state") in ("reading", "generating") else None}
        self._track_rates(sample)
        self._track_requests(probe.get("requests") or [])
        self.series.append(sample)
        self.latest = {"status": status, "probe": probe, "gpus": gpus, "machine": machine, "sample": sample}

    def _prefill_rate(self, now: float, live: dict[str, Any]) -> float | None:
        """Tokens read per second since the last sample, while a prompt is being read."""
        read = live.get("promptRead")
        previous, self.previous_read = self.previous_read, ((now, read) if read is not None else None)
        if read is None or previous is None or now <= previous[0] or read < previous[1]:
            return None
        return round((read - previous[1]) / (now - previous[0]), 1)

    def _track_rates(self, sample: dict[str, Any]) -> None:
        if sample["decode"]:
            self.peaks["decode"] = max(self.peaks["decode"], sample["decode"])
            self.decode_sum += sample["decode"]
            self.decode_count += 1
        if sample["prefill"]:
            self.peaks["prefill"] = max(self.peaks["prefill"], sample["prefill"])

    def _track_requests(self, rows: list[dict[str, Any]]) -> None:
        for row in reversed(rows):
            previous, state = self.seen.get(row["id"]), str(row.get("state"))
            if previous == state:
                continue
            self.seen[row["id"]] = state
            if previous is None and state in ACTIVE_REQUEST_STATES:
                self._event(f"Request {row['id']} started ({row.get('path') or 'api'})")
            if state not in ACTIVE_REQUEST_STATES:
                self._finish_request(row)

    def _finish_request(self, row: dict[str, Any]) -> None:
        failed = row.get("state") == "error" or bool(row.get("error"))
        self.totals["requests"] += 1
        self.totals["errors"] += 1 if failed else 0
        self.totals["promptTokens"] += row.get("promptTokens") or 0
        self.totals["outputTokens"] += row.get("outputTokens") or 0
        speed = f", {row['decodeTokS']:.1f} tok/s" if row.get("decodeTokS") else ""
        first = f", first token after {row['ttftS']:.1f} s" if row.get("ttftS") else ""
        self._event(f"Request {row['id']} {'failed' if failed else 'finished'}: {row.get('promptTokens') or 0} in, {row.get('outputTokens') or 0} out{speed}{first}",
                    "bad" if failed else "good")

    # --- what the page reads ---
    def snapshot(self) -> dict[str, Any]:
        if time.time() - self.last_viewed >= WATCHED_WITHIN_SECONDS:
            self.last_viewed = time.time()  # a page just opened: the slow idle sample may be seconds old, so take one now
            try:
                self._sample()
            except Exception as exc:
                self.log_fn(f"Live monitor sample failed: {exc!r}", "WARN")
        with self.lock:
            self.last_viewed = time.time()
            latest = self.latest
            status, probe = latest.get("status") or {}, latest.get("probe") or {}
            sample = latest.get("sample") or {}
            hardware = {"gpus": latest.get("gpus") or [], "cpuPct": (probe.get("hardware") or {}).get("cpuPct"),
                        "ramUsedGiB": sample.get("sysRamUsedGiB"), "ramTotalGiB": round((latest.get("machine") or {}).get("ramTotal", 0) / GIB, 1) or None}
            engine = {k: probe.get(k) for k in ("kind", "reachable", "state", "model", "contextMax", "queued", "running", "live", "slots", "extras", "requestText", "load")}
            snap = {"now": time.time(), "active": self.active, "phase": self._phase(status, probe),
                    "server": {k: status.get(k) for k in ("running", "ready", "paused", "pid", "port", "uptime", "modelId", "profileName", "runtimeName",
                                                          "runtimeKind", "exitCode", "message", "lastError", "lanReady")},
                    "loadSeconds": round(self.ready_at - self.started, 1) if self.ready_at else None, "engine": engine, "hardware": hardware,
                    "process": {"cpuPct": status.get("cpuPct"), "ramGiB": sample.get("procRamGiB")}, "caps": status.get("caps") or [],
                    "rates": {"decode": sample.get("decode"), "prefill": sample.get("prefill"), "decodePeak": round(self.peaks["decode"], 1) or None,
                              "prefillPeak": round(self.peaks["prefill"], 1) or None, "decodeMean": round(self.decode_sum / self.decode_count, 1) if self.decode_count else None},
                    "totals": dict(self.totals), "requests": (probe.get("requests") or [])[:REQUESTS_SHOWN],
                    "events": list(self.events)[-EVENTS_SHOWN:], "sampleCount": len(self.series)}
            snap["hints"] = build_hints(snap)
            return snap

    def _phase(self, status: dict[str, Any], probe: dict[str, Any]) -> str:
        if not self.latest and not self.active:
            return "stopped"
        if not self.active:
            return "stopped"
        if status.get("paused"):
            return "paused"
        state = probe.get("state")
        return {"starting": "starting", "loading": "loading", "reading": "busy", "generating": "busy"}.get(state, "ready" if probe.get("reachable") else "starting")

    def history(self, since: float = 0.0) -> dict[str, Any]:
        with self.lock:
            self.last_viewed = time.time()
            return {"now": time.time(), "pid": self.pid, "samples": [s for s in self.series if s["t"] > since]}


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
