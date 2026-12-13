# FILE: tests/test_engine_probe.py
# WHAT: Checks that EngineProbe turns Strata's and Basalt's live answers into the one shape the Monitor page reads.
# ROLE: tests
# TALKS TO: EngineProbe.py (against small fake engines on loopback)
# EDIT HERE: the STRATA_* and BASALT_* sample payloads, copied from the field names each engine documents
"""No real engine runs here: a fake server answers the same paths with the same field names."""
# ===== 1. SETUP: imports, settings, connections, tools =====
import http.server
import json
import pathlib
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import EngineProbe  # noqa: E402

GIB = 2**30
STRATA = {
    "/metrics": {"engine": {"model": "qwen4", "max_context": 524000, "commit_warning": "low pagefile"},
                 "live": {"state": "reading", "queued": 1, "prompt_tokens": 36591, "prompt_read": 2048, "prompt_total": 36591, "generated": None,
                          "elapsed_s": 9.5, "tok_s": None, "prefill_tok_s_mean": 210.0, "reused": 0},
                 "hardware": {"gpu_util": 93, "gpu_mem_used": 14 * GIB, "gpu_mem_total": 16 * GIB, "gpu_temp": 71, "gpu_power": 160, "gpu_power_limit": 180,
                              "cpu": 38.5, "ram_used": 20 * GIB, "ram_total": 32 * GIB}, "totals": {"requests": 4}},
    "/api/requests": {"requests": [{"id": "a1", "path": "/v1/chat/completions", "model": "qwen4", "started_at": 1000.0, "state": "completed", "first_token_s": 1.5,
                                    "wallclock_s": 4.0, "usage": {"prompt_tokens": 100, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 10}},
                                    "timings": {"prompt_per_second": 250.5, "predicted_per_second": 41.2}}]},
}
STRATA_DETAIL = {"id": "a1", "state": "completed", "input": {"system": "Be brief", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url"}]}],
                                                              "temperature": 0.2, "max_tokens": 64},
                 "output": "hello", "reasoning": "thinking", "usage": {"prompt_tokens": 5, "completion_tokens": 2}}
BASALT = {
    "/metrics": {"engine": {"model": "glm", "max_context": 131072},
                 "live": {"state": "generating", "queued": 0, "slots": {"total": 2, "active": 1, "queue_depth": 0}, "prompt_tokens": 500, "generated": 30, "tok_s": 55.5,
                          "load": None},
                 "hardware": {"gpus": [{"index": 0, "util": 88, "mem_used": 15 * GIB, "mem_total": 16 * GIB, "temp": 66, "power": 150, "power_limit": 180, "sm_clock": 2400}],
                              "cpu": 21.0, "ram_used": 10 * GIB, "ram_total": 32 * GIB}},
    "/slots": [{"id": 0, "n_ctx": 131072, "state": "decoding", "tok_s": 55.5, "generated": 30, "prompt_tokens": 500, "ctx_used": 530, "ttft_s": 0.8}],
    "/api/monitor": {"requests": [{"id": "r_0001", "state": "generating", "path": "/v1/chat/completions", "started_at": 5.0, "usage": {}, "timings": {}}]},
}
BASALT_LOADING_HEALTH = {"status": "loading", "loaded": False, "loading": True, "percent": 42}


class FakeEngine(http.server.BaseHTTPRequestHandler):
    routes: dict = {}

    def log_message(self, *args):
        return

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if query.startswith("id=") and "/api/" in path and "detail" in self.routes:
            body = self.routes["detail"]
        elif path in self.routes:
            body = self.routes[path]
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve(routes: dict) -> tuple[http.server.HTTPServer, int]:
    handler = type("Handler", (FakeEngine,), {"routes": routes})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def stop(server: http.server.HTTPServer) -> None:
    server.shutdown()
    server.server_close()


class StrataProbeTests(unittest.TestCase):
    def test_reading_prompt_state_and_request_text_flag(self):
        server, port = serve(STRATA)
        self.addCleanup(stop, server)
        snap = EngineProbe.poll("strata-q4-lite", port)
        self.assertTrue(snap["reachable"])
        self.assertEqual(snap["state"], "reading")
        self.assertEqual((snap["live"]["promptRead"], snap["live"]["promptTotal"]), (2048, 36591))
        self.assertEqual(snap["queued"], 1)
        self.assertEqual(snap["hardware"]["gpus"][0]["memUsedMiB"], 14336)
        self.assertEqual(snap["hardware"]["ramUsedGiB"], 20.0)
        self.assertEqual(snap["extras"]["commitWarning"], "low pagefile")
        self.assertTrue(snap["requestText"])
        row = snap["requests"][0]
        self.assertEqual((row["promptTokens"], row["outputTokens"], row["cachedTokens"]), (100, 40, 10))
        self.assertEqual((row["prefillTokS"], row["decodeTokS"], row["ttftS"]), (250.5, 41.2, 1.5))

    def test_closed_port_reads_as_starting_with_the_log_stage(self):
        log = "[strata] starting the engine: reading the model's weights ...\n[strata] still starting (40 s) - please wait ...\n"
        snap = EngineProbe.poll("strata-q4-lite", 9, log)  # port 9 (discard) refuses connections
        self.assertFalse(snap["reachable"])
        self.assertEqual(snap["state"], "starting")
        self.assertEqual((snap["load"]["stage"], snap["load"]["waitedS"]), ("Reading the model's weights", 40))

    def test_metrics_without_request_monitor_says_so(self):
        server, port = serve({"/metrics": STRATA["/metrics"]})
        self.addCleanup(stop, server)
        snap = EngineProbe.poll("strata-q4-lite", port)
        self.assertFalse(snap["requestText"])
        self.assertEqual(snap["requests"], [])

    def test_request_detail_reads_prompt_answer_and_reasoning(self):
        server, port = serve({"detail": STRATA_DETAIL})
        self.addCleanup(stop, server)
        detail = EngineProbe.request_detail("strata-q4-lite", port, "a1")
        self.assertEqual([m["role"] for m in detail["messages"]], ["system", "user"])
        self.assertEqual(detail["messages"][1]["text"], "hi\n[image]")
        self.assertEqual((detail["output"], detail["reasoning"]), ("hello", "thinking"))
        self.assertEqual(detail["params"], {"temperature": 0.2, "max_tokens": 64})

    def test_basalt_style_request_body_sent_as_json_text_is_parsed(self):
        record = dict(STRATA_DETAIL, input=json.dumps(STRATA_DETAIL["input"]), usage={"completion_tokens_details": {"reasoning_tokens": 7}},
                      timings={"draft_n": 26, "draft_n_accepted": 18})
        server, port = serve({"detail": record})
        self.addCleanup(stop, server)
        detail = EngineProbe.request_detail("basalt", port, "a1")
        self.assertEqual([m["role"] for m in detail["messages"]], ["system", "user"])
        self.assertEqual((detail["reasoningTokens"], detail["draftTokens"], detail["draftAccepted"]), (7, 26, 18))

    def test_an_answer_of_the_wrong_shape_does_not_raise(self):
        server, port = serve({"/metrics": {"live": "not a dict", "engine": 7}})
        self.addCleanup(stop, server)
        self.assertEqual(EngineProbe.poll("strata-q4-lite", port)["state"], "starting")


class BasaltProbeTests(unittest.TestCase):
    def test_generating_state_slots_and_gpu_rows(self):
        server, port = serve(BASALT)
        self.addCleanup(stop, server)
        snap = EngineProbe.poll("basalt", port)
        self.assertEqual(snap["state"], "generating")
        self.assertEqual(snap["running"], 1)
        self.assertEqual(snap["slots"][0]["ctxUsed"], 530)
        self.assertEqual(snap["slots"][0]["ttftS"], 0.8)
        self.assertEqual(snap["hardware"]["gpus"][0]["clockMHz"], 2400.0)
        self.assertEqual(snap["requests"][0]["state"], "generating")

    def test_loading_progress_comes_from_health_when_metrics_is_missing(self):
        server, port = serve({"/health": BASALT_LOADING_HEALTH})
        self.addCleanup(stop, server)
        snap = EngineProbe.poll("basalt", port)
        self.assertEqual((snap["state"], snap["load"]["percent"]), ("loading", 42))


class LogStageTests(unittest.TestCase):
    def test_newest_marker_wins(self):
        text = "[strata] starting the engine: reading the model's weights ...\n[strata] filling the GPU's expert cache\n"
        self.assertEqual(EngineProbe.load_stage(text)["stage"], "Filling the GPU expert cache")

    def test_unknown_log_gives_the_generic_stage(self):
        self.assertEqual(EngineProbe.load_stage("nothing useful")["stage"], "Starting the engine")


# ===== 3. RUN: what executes when this file is used =====
if __name__ == "__main__":
    unittest.main()
