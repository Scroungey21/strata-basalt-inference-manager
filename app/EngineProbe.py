# FILE: EngineProbe.py
# WHAT: Reads a running engine's own live endpoints (Strata or Basalt) and returns one common shape for the Monitor page.
# ROLE: adapters
# TALKS TO: the engine's HTTP port on 127.0.0.1 (/metrics, /slots, /api/requests, /api/monitor, /health); the engine's stdout log text it is handed
# EDIT HERE: LOAD_MARKERS for start-up wording, STATE_NAMES for engine state words
"""One engine, one answer. Strata and Basalt both publish live numbers, but under different
names and with different gaps (Strata's port stays closed until the model is loaded, Basalt answers
at once). This file hides that: poll() always returns the same keys, and a number the engine does
not give is None, never a guess.

Request text (the prompt and the answer) comes from each engine's own request monitor:
Basalt's /api/monitor is always on, Strata's /api/requests is on when its run config has
"api_monitor": true. Nothing is stored here.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROBE_TIMEOUT_SECONDS = 2.0
MAX_TEXT_CHARS = 262144
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STATE_NAMES = {"reading": "reading", "prefill": "reading", "generating": "generating", "decoding": "generating",
               "idle": "idle", "loading": "loading", "unloaded": "unloaded", "asleep": "asleep", "preempted": "waiting"}
# Newest line wins. Wording is Strata's own console narration (server.py narrate_start).
LOAD_MARKERS = (
    (re.compile(r"almost ready", re.I), "Almost ready"),
    (re.compile(r"filling the GPU'?s? expert cache", re.I), "Filling the GPU expert cache"),
    (re.compile(r"experts? loaded", re.I), "Loading experts"),
    (re.compile(r"reading the model'?s? weights", re.I), "Reading the model's weights"),
    (re.compile(r"loading the model", re.I), "Loading the model"),
)
STILL_STARTING = re.compile(r"still starting \((\d+) s\)")
GIB = re.compile(r"([\d.]+) GiB")


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def number(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def count(value: Any) -> int | None:
    parsed = number(value)
    return None if parsed is None else int(parsed)


def fetch_json(port: int, path: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> tuple[int, Any]:
    """(status, parsed JSON). Status 0 means nothing answered; a non-JSON body gives None data."""
    try:
        with NO_PROXY.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            return response.status, json.loads(response.read(8 * 1024 * 1024) or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return 0, None


def load_stage(log_text: str) -> dict[str, Any]:
    """What Strata's start-up narration says it is doing, from the tail of its stdout log."""
    stage, gib, waited = "Starting the engine", None, None
    for line in log_text.splitlines():
        found = STILL_STARTING.search(line)
        if found:
            waited = int(found.group(1))
        for pattern, label in LOAD_MARKERS:
            if pattern.search(line):
                stage = label
                size = GIB.search(line)
                gib = float(size.group(1)) if size else gib
                break
    return {"stage": stage, "gib": gib, "waitedS": waited}


def _gpu_row(index: Any, util: Any, used: Any, total: Any, temp: Any, power: Any, limit: Any, clock: Any = None) -> dict[str, Any]:
    mib = 1024 * 1024
    return {"index": count(index) or 0, "util": number(util), "memUsedMiB": None if number(used) is None else round(used / mib),
            "memTotalMiB": None if number(total) is None else round(total / mib), "tempC": number(temp),
            "powerW": number(power), "powerLimitW": number(limit), "clockMHz": number(clock)}


def strata_hardware(data: dict[str, Any]) -> dict[str, Any] | None:
    hw = data.get("hardware")
    if not isinstance(hw, dict) or not hw:
        return None
    rows = hw.get("gpus") if isinstance(hw.get("gpus"), list) and hw.get("gpus") else None
    gpus = [_gpu_row(g.get("index"), g.get("util"), g.get("mem_used"), g.get("mem_total"), g.get("temp"), g.get("power"), g.get("power_limit"))
            for g in rows] if rows else [_gpu_row(0, hw.get("gpu_util"), hw.get("gpu_mem_used"), hw.get("gpu_mem_total"), hw.get("gpu_temp"),
                                                   hw.get("gpu_power"), hw.get("gpu_power_limit"))]
    return {"gpus": gpus, "cpuPct": number(hw.get("cpu")), "ramUsedGiB": _gib(hw.get("ram_used")), "ramTotalGiB": _gib(hw.get("ram_total"))}


def basalt_hardware(data: dict[str, Any]) -> dict[str, Any] | None:
    hw = data.get("hardware")
    if not isinstance(hw, dict) or not isinstance(hw.get("gpus"), list):
        return None
    gpus = [_gpu_row(g.get("index"), g.get("util"), g.get("mem_used"), g.get("mem_total"), g.get("temp"), g.get("power"), g.get("power_limit"),
                     g.get("sm_clock")) for g in hw["gpus"] if isinstance(g, dict)]
    return {"gpus": gpus, "cpuPct": number(hw.get("cpu")), "ramUsedGiB": _gib(hw.get("ram_used")), "ramTotalGiB": _gib(hw.get("ram_total"))}


def _gib(value: Any) -> float | None:
    parsed = number(value)
    return None if parsed is None else round(parsed / 2**30, 2)


def request_row(raw: dict[str, Any]) -> dict[str, Any]:
    """One line of the engine's request monitor, in the Monitor page's words."""
    usage, timings = raw.get("usage") or {}, raw.get("timings") or {}
    return {"id": str(raw.get("id", "")), "startedAt": number(raw.get("started_at")), "path": raw.get("path"), "model": raw.get("model"),
            "state": raw.get("state"), "stream": raw.get("stream"), "promptTokens": count(usage.get("prompt_tokens")),
            "outputTokens": count(usage.get("completion_tokens")), "cachedTokens": count((usage.get("prompt_tokens_details") or {}).get("cached_tokens")),
            "ttftS": number(raw.get("first_token_s")), "queueS": number(raw.get("queue_s")), "loadS": number(raw.get("load_s")),
            "wallS": number(raw.get("wallclock_s")), "prefillTokS": number(timings.get("prompt_per_second")),
            "decodeTokS": number(timings.get("predicted_per_second")), "httpStatus": count(raw.get("http_status")), "error": raw.get("error"),
            "reasoningTokens": count((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")),
            "draftTokens": count(timings.get("draft_n")), "draftAccepted": count(timings.get("draft_n_accepted"))}


def message_text(content: Any) -> str:
    """The readable text of a chat message body; pictures and tool traffic become short labels."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else json.dumps(content, ensure_ascii=False)
    parts = []
    for part in content:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind in ("text", "input_text", "output_text"):
            parts.append(str(part.get("text", "")))
        elif kind in ("image_url", "image", "input_image"):
            parts.append("[image]")
        elif kind == "tool_use":
            parts.append(f"[tool call {part.get('name')}] {json.dumps(part.get('input'), ensure_ascii=False)}")
        elif kind == "tool_result":
            parts.append("[tool result] " + message_text(part.get("content")))
        else:
            parts.append(str(part) if not isinstance(part, dict) else json.dumps(part, ensure_ascii=False))
    return "\n".join(parts)


def input_messages(request: Any) -> list[dict[str, str]]:
    """The prompt of any of the four API dialects as [{role, text}]."""
    if not isinstance(request, dict):
        return []
    rows: list[dict[str, str]] = []
    if request.get("system"):
        rows.append({"role": "system", "text": message_text(request["system"])})
    items = request.get("messages") if isinstance(request.get("messages"), list) else request.get("input")
    if isinstance(items, str):
        rows.append({"role": "user", "text": items})
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        text = message_text(item.get("content"))
        for call in item.get("tool_calls") or []:
            text += f"\n[tool call {(call.get('function') or {}).get('name')}] {(call.get('function') or {}).get('arguments')}"
        rows.append({"role": str(item.get("role") or item.get("type") or "user"), "text": text})
    if isinstance(request.get("prompt"), str):
        rows.append({"role": "user", "text": request["prompt"]})
    return rows


def request_detail(kind: str, port: int, request_id: str) -> dict[str, Any] | None:
    """The full record of one request: prompt, answer, reasoning, tool calls. None when the engine does not keep it."""
    if kind == "magnitude":
        return None
    path = "/api/monitor" if kind == "basalt" else "/api/requests"
    status, data = fetch_json(port, f"{path}?id={urllib.parse.quote(request_id)}", timeout=4)
    if status != 200 or not isinstance(data, dict):
        return None
    record = data.get("request") if isinstance(data.get("request"), dict) else data
    sent = record.get("input")
    if isinstance(sent, str):  # Basalt keeps the request body as the JSON text it received
        try:
            sent = json.loads(sent)
        except ValueError:
            sent = {"prompt": sent}  # cut off at the engine's size cap: still show what there is
    row = request_row(record)
    row.update({"messages": input_messages(sent), "output": str(record.get("output") or "")[:MAX_TEXT_CHARS],
                "reasoning": str(record.get("reasoning") or "")[:MAX_TEXT_CHARS], "toolCalls": record.get("tool_calls") or [],
                "truncated": bool(record.get("input_truncated") or record.get("output_truncated") or record.get("reasoning_truncated")),
                "params": {k: v for k, v in sent.items() if k in PARAM_KEYS} if isinstance(sent, dict) else {}})
    return row


PARAM_KEYS = ("temperature", "top_p", "top_k", "max_tokens", "max_completion_tokens", "stream", "stop", "seed", "frequency_penalty",
              "presence_penalty", "repeat_penalty", "reasoning_effort", "enable_thinking")


def _live(raw: dict[str, Any]) -> dict[str, Any]:
    return {"phase": raw.get("phase"), "promptTokens": count(raw.get("prompt_tokens")), "promptRead": count(raw.get("prompt_read", raw.get("prefill_done"))),
            "promptTotal": count(raw.get("prompt_total", raw.get("prompt_tokens"))), "generated": count(raw.get("generated")),
            "maxTokens": count(raw.get("max_tokens")), "elapsedS": number(raw.get("elapsed_s")), "tokS": number(raw.get("tok_s")),
            "tokSMean": number(raw.get("tok_s_mean")), "prefillTokSMean": number(raw.get("prefill_tok_s_mean")), "reused": count(raw.get("reused"))}


def _slot(raw: dict[str, Any], context: int | None) -> dict[str, Any]:
    state = STATE_NAMES.get(str(raw.get("state")), str(raw.get("state")))
    used = count(raw.get("ctx_used", raw.get("held_tokens")))
    if used is None and state in ("reading", "generating"):
        used = (count(raw.get("prompt_tokens")) or 0) + (count(raw.get("generated")) or 0)
    return {"id": raw.get("slot", raw.get("id")), "state": state, "promptTokens": count(raw.get("prompt_tokens")),
            "promptRead": count(raw.get("prompt_read", raw.get("prefill_done"))), "generated": count(raw.get("generated")),
            "elapsedS": number(raw.get("elapsed_s")), "tokS": number(raw.get("tok_s")), "ctxUsed": used,
            "ctxMax": count(raw.get("n_ctx")) or context, "ttftS": number(raw.get("ttft_s"))}


def last_request(raw: Any) -> dict[str, Any] | None:
    """The speed diagnostics of the newest finished request: how often an expert was found in VRAM, and the drafter's hit count."""
    if not isinstance(raw, dict):
        return None
    hit = number(raw.get("hit_rate"))
    return {"id": str(raw.get("id", "")), "expertHitPct": None if hit is None else round(hit * 100 if hit <= 1 else hit, 1),
            "pcieShare": number(raw.get("pcie_share")), "ssdShare": number(raw.get("ssd_share")), "draftsOffered": count(raw.get("drafts_offered")),
            "draftsAccepted": count(raw.get("drafts_accepted")), "promptMs": number(raw.get("prompt_ms")), "decodeTokS": number(raw.get("decode_tok_s"))}


def _base(kind: str) -> dict[str, Any]:
    return {"kind": kind, "reachable": False, "state": "starting", "load": {"percent": None, "stage": "Starting the engine", "gib": None, "waitedS": None},
            "model": "", "contextMax": None, "queued": 0, "running": 0, "live": None, "slots": [], "requests": [], "requestText": False,
            "hardware": None, "extras": {}}


def poll_strata(port: int, log_text: str = "") -> dict[str, Any]:
    out = _base("strata-q4-lite")
    status, data = fetch_json(port, "/metrics")
    if status != 200 or not isinstance(data, dict):
        out["load"].update(load_stage(log_text))
        return out
    live, engine = data.get("live") or {}, data.get("engine") or {}
    out.update(reachable=True, model=str(engine.get("model") or ""), contextMax=count(engine.get("max_context")),
               state=STATE_NAMES.get(str(live.get("state")), "idle"), queued=(count(live.get("queued")) or 0) + (count(live.get("waiting")) or 0),
               running=count(live.get("running")) or (1 if live.get("state") in ("reading", "generating") else 0), live=_live(live),
               hardware=strata_hardware(data), load={"percent": None, "stage": "Ready", "gib": None, "waitedS": None})
    out["slots"] = [_slot(s, out["contextMax"]) for s in live.get("slots") or [] if isinstance(s, dict)]
    out["extras"] = {"totals": data.get("totals"), "conversationCache": data.get("conversation_cache"), "lastRequest": last_request((data.get("requests") or [None])[0]),
                     "commitWarning": (engine.get("commit_warning") or None), "draftingNote": engine.get("drafting_note")}
    code, listing = fetch_json(port, "/api/requests")
    if code == 200 and isinstance(listing, dict):
        out["requestText"] = True
        out["requests"] = [request_row(r) for r in listing.get("requests") or [] if isinstance(r, dict)]
    return out


def poll_basalt(port: int) -> dict[str, Any]:
    out = _base("basalt")
    status, data = fetch_json(port, "/metrics")
    if status != 200 or not isinstance(data, dict):
        code, health = fetch_json(port, "/health")
        if code in (200, 503) and isinstance(health, dict):
            out.update(reachable=True, state="loading" if health.get("loading") or health.get("status") == "loading" else "starting")
            out["load"].update(percent=count(health.get("percent")), stage=str(health.get("message") or "Loading the model"))
        return out
    live, engine = data.get("live") or {}, data.get("engine") or {}
    load = live.get("load") or {}
    slots = live.get("slots") if isinstance(live.get("slots"), dict) else {}
    out.update(reachable=True, model=str(engine.get("model") or ""), contextMax=count(engine.get("max_context")),
               state=STATE_NAMES.get(str(live.get("state")), "idle"), queued=count(live.get("queued")) or 0, running=count(slots.get("active")) or 0,
               live=_live(live), hardware=basalt_hardware(data))
    out["load"] = {"percent": count(load.get("percent")), "stage": "Loading weights" if load.get("kind") == "weights" else ("Waking the model" if load else "Ready"),
                   "gib": number(load.get("gib")), "waitedS": None}
    code, table = fetch_json(port, "/slots")
    out["slots"] = [_slot(s, out["contextMax"]) for s in table or [] if isinstance(s, dict)] if code == 200 and isinstance(table, list) else []
    out["extras"] = {"totals": data.get("totals"), "best": data.get("best"), "conversation": data.get("conversation"), "lastRequest": last_request((data.get("requests") or [None])[0]),
                     "vramParts": ((basalt_gpu0(data) or {}).get("vram_parts"))}
    code, listing = fetch_json(port, "/api/monitor")
    if code == 200 and isinstance(listing, dict):
        out["requestText"] = True
        out["requests"] = [request_row(r) for r in listing.get("requests") or [] if isinstance(r, dict)]
    return out


def basalt_gpu0(data: dict[str, Any]) -> dict[str, Any] | None:
    gpus = (data.get("hardware") or {}).get("gpus")
    return gpus[0] if isinstance(gpus, list) and gpus and isinstance(gpus[0], dict) else None


def poll(kind: str, port: int, log_text: str = "") -> dict[str, Any]:
    """The engine's live state in the common shape. Never raises: an unreachable engine reads as 'starting'."""
    if kind == "magnitude":
        return _base(kind)
    try:
        return poll_basalt(port) if kind == "basalt" else poll_strata(port, log_text)
    except (KeyError, TypeError, ValueError, AttributeError):
        return _base(kind)  # an engine build whose answer has a different shape must not stop the page


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
