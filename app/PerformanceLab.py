#!/usr/bin/env python3
# FILE: PerformanceLab.py
# WHAT: Runs repeatable benchmarks against the live OpenAI-compatible endpoint and keeps their history.
# ROLE: services
# TALKS TO: nothing
# EDIT HERE: PerformanceLab._worker for the benchmark sequence
# WHY LONG: one owned thing (a benchmark run); the pure metric helpers sit above the class and are tested through it
"""Repeatable, API-driven benchmarks for Local Inference Manager.

Metrics deliberately distinguish server-reported token counts from estimates.
No external Python dependencies are required.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import ctypes
import datetime as dt
import http.client
import json
import os
import pathlib
import queue
import re
import socket
import statistics
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

# One generous limit for every request: a long prompt is read in full before the first token, with nothing on the wire.
REQUEST_TIMEOUT_SECONDS = 120
CONTEXT_EXTRA_SECONDS_PER_TOKEN = 0.02  # the context suite adds time for the prefill of its long prompt (about 50 tokens/s)
SAMPLE_INTERVAL_SECONDS = 1.5


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def stamp() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def median(values: list[float]) -> float | None:
    clean = [float(x) for x in values if isinstance(x, (int, float))]
    return round(statistics.median(clean), 3) if clean else None


def stream_metrics(prompt: str, text: str, usage: dict[str, Any] | None, started: float, first_token: float | None, ended: float) -> dict[str, Any]:
    """Turn one finished stream into the numbers a result row shows. Token counts come from the server when it reports them."""
    ttft = max(0.0, (first_token or ended) - started)
    completion_tokens = usage.get("completion_tokens") if usage else None
    prompt_tokens = usage.get("prompt_tokens") if usage else None
    token_source = "server usage" if completion_tokens is not None else "estimated (UTF-8 bytes / 4)"
    output_count = int(completion_tokens) if completion_tokens is not None else max(1, round(len(text.encode("utf-8")) / 4))
    input_count = int(prompt_tokens) if prompt_tokens is not None else max(1, round(len(prompt.encode("utf-8")) / 4))
    decode_window = max(0.001, ended - (first_token or ended))
    decode_tps = max(0.0, (output_count - 1) / decode_window) if output_count > 1 else 0.0
    return {"ttftSeconds": round(ttft, 4), "wallSeconds": round(max(0.001, ended - started), 4), "decodeTokensPerSecond": round(decode_tps, 2), "inputTokens": input_count, "outputTokens": output_count, "tokenCountSource": token_source, "inputTokensPerSecondProxy": round(input_count / max(ttft, 0.001), 2), "textCharacters": len(text)}


def benchmark_cases(options: dict[str, Any]) -> list[dict[str, Any]]:
    """The deterministic prompts of one suite. They contain no user data and are never stored."""
    suite, repeats = options["suite"], options["repeats"]
    if suite == "quick":
        return [{"name": "First-token latency", "prompt": "Reply with the single word READY.", "maxTokens": 24, "repeats": repeats}, {"name": "Decode throughput", "prompt": "Write a concise technical explanation of how a local language-model inference server handles token generation. Use numbered points, include useful details, and continue until you have fully explained the process.", "maxTokens": 128, "repeats": repeats}]
    if suite == "throughput":
        return [{"name": "Sustained decode throughput", "prompt": "Write a detailed, technically accurate explanation of local language-model inference. Cover tokenization, prefill, KV cache, autoregressive decoding, sampling and streaming. Use clear numbered sections and continue with useful detail.", "maxTokens": options["maxTokens"], "repeats": repeats}]
    target = options["contextTargetTokens"]
    if suite == "horizon":
        # A deterministic check of a dependency chain with relevant facts separated by long context.
        filler = "Archived record: routine status update; no changes to the active assignments. "
        padding = (filler * (target * 4 // len(filler) + 1))[:target * 4 - 384]
        prompt = ("Carry out the following assignment checks. The active item is ALPHA. ALPHA is assigned to group RIVER.\n"
                  + padding[:len(padding)//2] + "\nRIVER uses the key MAPLE. OAK maps to 73.\n"
                  + padding[len(padding)//2:] + "\nMAPLE maps to 52. Report only the numeric key for the active item.")
        return [{"name": "Long-context dependency chain", "prompt": prompt, "maxTokens": 256, "repeats": 1, "expected": "52"},
                {"name": "Sequential constraint check", "prompt": "Start with 17. Double it, add 8, then divide by 3. Output only the resulting integer.", "maxTokens": 256, "repeats": 1, "expected": "14"}]
    unit = "Local inference benchmark context marker. This sentence is deterministic test input and contains no private user data. "
    prompt = (unit * ((target * 4 // len(unit)) + 1))[:target * 4]
    prompt += "\n\nRead the entire context and reply with exactly: CONTEXT RECEIVED."
    return [{"name": f"Context load · ~{target:,} input tokens", "prompt": prompt, "maxTokens": 16, "repeats": 1, "targetInputTokens": target}]


def summarize(results: list[dict[str, Any]], samples: list[dict[str, Any]]) -> dict[str, Any]:
    ttfts = [x["ttftSeconds"] for x in results]
    tps = [x["decodeTokensPerSecond"] for x in results]
    wall = [x["wallSeconds"] for x in results]
    gpu_util = [float(g["utilPct"]) for s in samples for g in s.get("gpus", []) if isinstance(g.get("utilPct"), (int, float))]
    gpu_vram = [float(g["vramUsedMiB"]) for s in samples for g in s.get("gpus", []) if isinstance(g.get("vramUsedMiB"), (int, float))]
    cpu = [float(s["cpuPct"]) for s in samples if isinstance(s.get("cpuPct"), (int, float))]
    ram = [float(s["ramUsedPct"]) for s in samples if isinstance(s.get("ramUsedPct"), (int, float))]
    checks = [x["answerCheck"] for x in results if "answerCheck" in x]
    return {
        **({"checksPassed": sum(checks), "checksTotal": len(checks)} if checks else {}),
        "medianTtftSeconds": median(ttfts), "p95TtftSeconds": round(sorted(ttfts)[max(0, int((len(ttfts) - 1) * .95))], 3) if ttfts else None,
        "medianDecodeTokensPerSecond": median(tps), "meanDecodeTokensPerSecond": round(statistics.mean(tps), 2) if tps else None,
        "meanWallSeconds": round(statistics.mean(wall), 3) if wall else None, "totalOutputTokens": sum(x["outputTokens"] for x in results),
        "meanCpuPct": median(cpu), "peakCpuPct": max(cpu) if cpu else None,
        "meanRamUsedPct": median(ram), "peakRamUsedPct": max(ram) if ram else None,
        "peakGpuUtilPct": max(gpu_util) if gpu_util else None, "peakVramUsedMiB": max(gpu_vram) if gpu_vram else None,
        "telemetrySamples": len(samples), "runCount": len(results),
        "tokenCountSource": "server-reported where available; otherwise estimated per measurement",
    }


class PerformanceLab:
    """Runs one benchmark at a time and persists the last 100 results."""

    def __init__(self, root: pathlib.Path, hardware_fn: Callable[..., dict[str, Any]],
                 server_fn: Callable[[], dict[str, Any]], log_fn: Callable[..., None]):
        self.root = root
        self.history_path = root / "performance-history.json"
        self.hardware_fn = hardware_fn
        self.server_fn = server_fn
        self.log = log_fn
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.state: dict[str, Any] = {"running": False, "phase": "idle", "progress": 0, "message": "No benchmark run yet", "samples": [], "result": None, "error": ""}
        self._cpu_last: tuple[int, int] | None = None
        self._socket: socket.socket | None = None  # the connection of the request in flight; cancel() cuts it
        self._load_history()

    def _load_history(self) -> None:
        try:
            value = json.loads(self.history_path.read_text(encoding="utf-8"))
            self.history = value if isinstance(value, list) else []
        except Exception:
            self.history = []

    def _save_history(self) -> None:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.history_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.history[-100:], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.history_path)

    def is_running(self) -> bool:
        with self.lock:
            return bool(self.state.get("running"))

    def status(self) -> dict[str, Any]:
        with self.lock:
            # A response without prompt/completion text is intentionally returned as
            # metadata only; prompts are deterministic and never stored in history.
            return json.loads(json.dumps(self.state))

    def list_history(self) -> dict[str, Any]:
        with self.lock:
            return {"runs": json.loads(json.dumps(list(reversed(self.history[-50:]))))}

    def start(self, base_url: str, model_id: str, context: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        parsed = urllib.parse.urlsplit(str(base_url).strip())
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Performance tests only target a local loopback inference API")
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path.rstrip("/").endswith("/v1"):
            raise ValueError("The API URL must be a local /v1 endpoint without credentials or query strings")
        model_id = str(model_id or "").strip()
        if not model_id:
            raise ValueError("The running server did not report an exact model ID")
        suite = str(options.get("suite", "quick"))
        if suite not in {"quick", "throughput", "context", "horizon"}:
            raise ValueError("Choose quick, throughput, context or long-context task benchmark")
        repeats = max(1, min(10, int(options.get("repeats", 3))))
        max_tokens = max(16, min(1024, int(options.get("maxTokens", 128))))
        context_target = max(1024, min(65536, int(options.get("contextTargetTokens", 8192))))
        context_max = int(context.get("contextConfigured") or context.get("contextMax") or 0)
        if suite in {"context", "horizon"} and context_max and context_target + 512 > context_max:
            raise ValueError(f"Context test target ({context_target:,}) plus output reserve exceeds this profile's configured context ({context_max:,})")
        with self.lock:
            if self.state.get("running"):
                raise ValueError("A benchmark is already running")
            self.cancel_event.clear()
            run_id = str(uuid.uuid4())
            self.state = {
                "id": run_id, "running": True, "phase": "starting", "progress": 0,
                "message": "Preparing benchmark", "startedAt": stamp(), "samples": [],
                "result": None, "error": "", "suite": suite, "repeats": repeats,
                "modelId": model_id, "profileName": str(context.get("profileName") or model_id),
                "runtimeKind": str(context.get("runtimeKind") or "unknown"),
                "baseUrl": base_url.rstrip("/"),
            }
            self.worker = threading.Thread(target=self._worker, args=(run_id, base_url.rstrip("/"), model_id, context, {"suite": suite, "repeats": repeats, "maxTokens": max_tokens, "contextTargetTokens": context_target}), daemon=True, name="PerformanceLab")
            self.worker.start()
            return self.status()

    def cancel(self) -> dict[str, Any]:
        self.cancel_event.set()
        with self.lock:
            if self.state.get("running"):
                self.state["message"] = "Cancellation requested"
            connection_socket = self._socket
        if connection_socket is not None:
            try:
                connection_socket.shutdown(socket.SHUT_RDWR)  # wakes a read that is still waiting for the first token; close() would not
            except OSError:
                pass
        return self.status()

    @staticmethod
    def _cpu_times() -> tuple[int, int] | None:
        if os.name == "nt":
            try:
                class FT(ctypes.Structure):
                    _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]
                idle, kernel, user = FT(), FT(), FT()
                if not ctypes.WinDLL("kernel32", use_last_error=True).GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                    return None
                def val(x: Any) -> int: return (x.hi << 32) | x.lo
                return val(idle), val(kernel) + val(user)
            except Exception:
                return None
        try:
            for line in pathlib.Path("/proc/stat").read_text().splitlines():
                if line.startswith("cpu "):
                    values = [int(x) for x in line.split()[1:]]
                    idle = values[3] + (values[4] if len(values) > 4 else 0)
                    return idle, sum(values)
        except Exception:
            return None
        return None

    @staticmethod
    def _memory() -> dict[str, int | float | None]:
        if os.name == "nt":
            try:
                class MSEX(ctypes.Structure):
                    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
                m = MSEX(); m.dwLength = ctypes.sizeof(m)
                if ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(m)):
                    return {"ramTotalBytes": int(m.ullTotalPhys), "ramAvailableBytes": int(m.ullAvailPhys), "ramUsedPct": float(m.dwMemoryLoad)}
            except Exception:
                pass
        try:
            pages = os.sysconf("SC_PHYS_PAGES"); avail = os.sysconf("SC_AVPHYS_PAGES"); page_size = os.sysconf("SC_PAGE_SIZE")
            total, free = int(pages * page_size), int(avail * page_size)
            return {"ramTotalBytes": total, "ramAvailableBytes": free, "ramUsedPct": round((total - free) * 100 / total, 2) if total else None}
        except Exception:
            return {"ramTotalBytes": 0, "ramAvailableBytes": 0, "ramUsedPct": None}

    def _sample_hardware(self) -> dict[str, Any]:
        now = time.monotonic()
        cpu = self._cpu_times()
        cpu_pct = None
        if cpu and self._cpu_last:
            idle_delta = cpu[0] - self._cpu_last[0]
            total_delta = cpu[1] - self._cpu_last[1]
            if total_delta > 0:
                cpu_pct = round(max(0.0, min(100.0, 100.0 * (1 - idle_delta / total_delta))), 2)
        if cpu:
            self._cpu_last = cpu
        memory = self._memory()
        try:
            hw = self.hardware_fn(force=True)  # a fresh nvidia-smi query: GPU load and VRAM go stale in the 5 s cache
        except Exception:
            hw = {}
        try:
            server = self.server_fn()
        except Exception:
            server = {}
        gpus = hw.get("gpus", []) if isinstance(hw, dict) else []
        return {
            "at": time.time(), "cpuPct": cpu_pct, "ramUsedPct": memory.get("ramUsedPct"),
            "ramUsedBytes": max(0, int(memory.get("ramTotalBytes") or 0) - int(memory.get("ramAvailableBytes") or 0)),
            "ramTotalBytes": int(memory.get("ramTotalBytes") or 0),
            "gpus": [{"index": g.get("index"), "name": g.get("name"), "utilPct": g.get("util"), "vramUsedMiB": g.get("memoryUsedMiB"), "vramTotalMiB": g.get("memoryTotalMiB"), "powerDrawW": g.get("powerDrawW"), "powerLimitW": g.get("powerLimitW")} for g in gpus],
            "processRamBytes": int(server.get("processRam") or 0), "processCpuPct": server.get("cpuPct"),
        }

    def _set(self, run_id: str, **values: Any) -> None:
        """Update the shown state, but only for the run that is current: a late write from a finished run is dropped."""
        with self.lock:
            if self.state.get("id") == run_id:
                self.state.update(values)

    def _open_stream(self, base_url: str, payload: dict[str, Any], timeout: int) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """POST the streaming request. The socket is registered before the wait, so cancel() can cut it while it waits."""
        parts = urllib.parse.urlsplit(base_url)
        for _ in range(2):
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
            try:
                connection.connect()
                with self.lock:  # kept apart from the connection: an HTTP/1.0 answer hands the socket to the response and clears connection.sock
                    self._socket = connection.sock
                if self.cancel_event.is_set():
                    raise InterruptedError("Benchmark cancelled")
                connection.request("POST", parts.path.rstrip("/") + "/chat/completions", body=json.dumps(payload).encode("utf-8"),
                                   headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
                response = connection.getresponse()
            except Exception as exc:
                connection.close()
                if self.cancel_event.is_set():
                    raise InterruptedError("Benchmark cancelled") from exc
                if isinstance(exc, TimeoutError):
                    raise RuntimeError(f"The inference API gave no answer within {timeout} s; the measurement failed") from exc
                raise RuntimeError(f"Could not connect to the inference API: {exc}") from exc
            if response.status < 300:
                return connection, response
            body = response.read(2048).decode("utf-8", "replace")
            connection.close()
            # Some OpenAI-compatible servers do not implement stream_options.include_usage: ask once more without it.
            if response.status in {400, 404, 422} and "stream_options" in body.lower() and payload.pop("stream_options", None):
                continue
            raise RuntimeError(f"Inference API returned HTTP {response.status}: {body[:500]}")

    def _read_lines(self, connection: http.client.HTTPConnection, response: http.client.HTTPResponse, timeout: int):
        """Yield the response's raw lines. A reader thread does the blocking reads and closes the connection when it ends.

        The caller waits on a queue, so a cancel is noticed within half a second while the server is still on its first
        token. A blocked read cannot be woken from another thread on Windows, and closing the response from there would wait for it.
        """
        lines: queue.Queue = queue.Queue()

        def read_all() -> None:
            try:
                for raw in response:
                    lines.put(raw)
            except Exception as exc:  # includes the socket timeout of a server that went silent
                lines.put(exc)
            finally:
                response.close()
                connection.close()
                lines.put(None)

        threading.Thread(target=read_all, daemon=True, name="PerformanceStreamReader").start()
        while (item := self._next_line(lines, timeout)) is not None:
            yield item

    def _next_line(self, lines: queue.Queue, timeout: int) -> bytes | None:
        """The next queued line; None at the end of the stream. Waits in half-second steps so cancel() is heard."""
        while True:
            try:
                item = lines.get(timeout=0.5)
            except queue.Empty:
                if self.cancel_event.is_set():
                    raise InterruptedError("Benchmark cancelled")
                continue
            if isinstance(item, TimeoutError):
                raise RuntimeError(f"The inference API sent nothing for {timeout} s; the measurement failed") from item
            if isinstance(item, Exception):
                raise item
            return item

    def _stream_events(self, connection: http.client.HTTPConnection, response: http.client.HTTPResponse, timeout: int):
        """Yield each streamed JSON event until [DONE]."""
        for raw in self._read_lines(connection, response, timeout):
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            if line[5:].strip() == "[DONE]":
                return
            try:
                event = json.loads(line[5:])
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                yield event

    def _chat_stream(self, base_url: str, model_id: str, prompt: str, max_tokens: int, timeout: int, expected: str | None = None) -> dict[str, Any]:
        payload = {"model": model_id, "messages": [{"role": "user", "content": prompt}], "stream": True, "stream_options": {"include_usage": True}, "temperature": 0, "max_tokens": max_tokens}
        if self.cancel_event.is_set():
            raise InterruptedError("Benchmark cancelled")
        started = time.perf_counter(); first_token = None; chunks: list[str] = []; usage = None
        connection, response = self._open_stream(base_url, payload, timeout)
        try:
            for event in self._stream_events(connection, response, timeout):
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                content = ((event.get("choices") or [{}])[0].get("delta") or {}).get("content")
                if isinstance(content, str) and content:
                    first_token = first_token or time.perf_counter()
                    chunks.append(content)
        finally:
            with self.lock:
                self._socket = None
        if self.cancel_event.is_set():
            raise InterruptedError("Benchmark cancelled")
        if not chunks:
            raise RuntimeError("The server completed the stream without returning text content")
        text = "".join(chunks)
        result = stream_metrics(prompt, text, usage, started, first_token, time.perf_counter())
        if expected is not None:
            result["answerCheck"] = text.strip() == expected
        return result
    def _run_cases(self, run_id: str, base_url: str, model_id: str, cases: list[dict[str, Any]], timeout: int) -> list[dict[str, Any]]:
        """One warm-up request, then the measured repeats, for every case."""
        results: list[dict[str, Any]] = []
        total = sum(c["repeats"] + 1 for c in cases)
        done = 0
        for case in cases:
            self._set(run_id, phase="warmup", message=f"Warming up · {case['name']}", progress=int(done / total * 100))
            self._chat_stream(base_url, model_id, "Reply with READY only.", 8, timeout)
            done += 1
            for index in range(case["repeats"]):
                self._set(run_id, phase="measuring", message=f"{case['name']} · run {index + 1}/{case['repeats']}", progress=int(done / total * 100))
                measurement = self._chat_stream(base_url, model_id, case["prompt"], case["maxTokens"], timeout, case.get("expected"))
                results.append({"case": case["name"], "iteration": index + 1, **measurement})
                done += 1
                self._set(run_id, progress=int(done / total * 100))
        return results

    def _start_sampler(self, run_id: str, samples: list[dict[str, Any]]) -> tuple[threading.Event, threading.Thread]:
        """Sample CPU, RAM and GPU in the background; the writes carry the run id, so a straggler cannot reach the next run."""
        stop = threading.Event()

        def sample_loop() -> None:
            while not stop.is_set():
                try:
                    samples.append(self._sample_hardware())
                    self._set(run_id, samples=samples[-240:])
                except Exception as exc:
                    self.log(f"Performance telemetry sample failed: {exc}", "WARN")
                stop.wait(SAMPLE_INTERVAL_SECONDS)

        sampler = threading.Thread(target=sample_loop, daemon=True, name="PerformanceTelemetry")
        sampler.start()
        return stop, sampler

    # WHY LONG: one run from start to its three endings (done, cancelled, failed); the order of steps is the point
    def _worker(self, run_id: str, base_url: str, model_id: str, context: dict[str, Any], options: dict[str, Any]) -> None:
        started = time.time()
        samples: list[dict[str, Any]] = []
        self._cpu_last = None
        sampler_stop, sampler = self._start_sampler(run_id, samples)
        try:
            timeout = REQUEST_TIMEOUT_SECONDS + (int(options["contextTargetTokens"] * CONTEXT_EXTRA_SECONDS_PER_TOKEN) if options["suite"] in {"context", "horizon"} else 0)
            results = self._run_cases(run_id, base_url, model_id, benchmark_cases(options), timeout)
            summary = summarize(results, samples)
            record = {
                "id": run_id, "startedAt": stamp(), "durationSeconds": round(time.time() - started, 2),
                "suite": options["suite"], "modelId": model_id, "profileName": context.get("profileName") or model_id,
                "modelPath": context.get("modelPath", ""), "runtimeKind": context.get("runtimeKind", "unknown"),
                "runtimeName": context.get("runtimeName", ""), "configuration": context.get("configuration", {}),
                "summary": summary, "measurements": results, "telemetry": samples[-240:],
                "notes": ["TTFT is measured from request send to first non-empty streamed content.", "Decode tokens/s uses server-reported completion_tokens when available; otherwise UTF-8 byte length / 4 is an estimate.", "Input tokens/s is a TTFT-based proxy, not a server-side prefill metric."],
            }
            with self.lock:
                self.history = [*self.history, record][-100:]
                try:
                    self._save_history()
                except OSError as exc:  # the measurements are good; only the saved history is missing this run
                    self.log(f"Performance history could not be saved: {exc}", "WARN")
            self._set(run_id, running=False, phase="complete", progress=100, message="Benchmark completed", endedAt=stamp(), result=record, error="", samples=samples[-240:])
            self.log(f"Performance benchmark completed: {context.get('profileName') or model_id} · {summary.get('medianDecodeTokensPerSecond')} decode tok/s")
        except InterruptedError as exc:
            self._set(run_id, running=False, phase="cancelled", message=str(exc), endedAt=stamp(), error="", samples=samples[-240:])
            self.log(f"Performance benchmark cancelled: {run_id}", "WARN")
        except Exception as exc:
            self._set(run_id, running=False, phase="error", message="Benchmark failed", endedAt=stamp(), error=str(exc), samples=samples[-240:])
            self.log(f"Performance benchmark failed: {exc}", "ERROR")
        finally:
            sampler_stop.set(); sampler.join(timeout=2)
    def export_csv(self) -> str:
        import csv
        import io
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["run_id", "started_at", "suite", "profile", "runtime", "model_id", "ttft_median_s", "decode_median_tok_s", "cpu_peak_pct", "ram_peak_pct", "gpu_peak_pct", "vram_peak_mib"])
        with self.lock:
            rows = list(self.history)
        for run in rows:
            summary = run.get("summary", {})
            writer.writerow([run.get("id"), run.get("startedAt"), run.get("suite"), run.get("profileName"), run.get("runtimeKind"), run.get("modelId"), summary.get("medianTtftSeconds"), summary.get("medianDecodeTokensPerSecond"), summary.get("peakCpuPct"), summary.get("peakRamUsedPct"), summary.get("peakGpuUtilPct"), summary.get("peakVramUsedMiB")])
        return output.getvalue()


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
