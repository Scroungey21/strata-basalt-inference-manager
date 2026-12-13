# FILE: tests/test_performance_lab.py
# WHAT: Proves benchmarks stream without poisoned sockets, time out clearly, cancel quickly and survive a failed history save.
# ROLE: tests
# TALKS TO: PerformanceLab.py
"""A local fake engine speaks the OpenAI streaming format; nothing here needs a GPU or a model."""
import http.server
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import PerformanceLab as PL  # noqa: E402


class FakeEngine(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    pause = 0.0
    payloads: list[dict] = []

    def log_message(self, *args):
        pass

    def event(self, data):
        self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
        self.wfile.flush()

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeEngine.payloads.append(payload)
        try:
            self.answer(payload)
        except OSError:
            pass  # the benchmark closed the connection (cancel or timeout)

    def answer(self, payload):
        if FakeEngine.mode == "reject_usage" and "stream_options" in payload:
            body = b'{"error": "unknown field stream_options"}'
            self.send_response(400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.flush()
        if FakeEngine.mode in {"stall", "slow_first"}:
            time.sleep(FakeEngine.pause)
        self.event({"choices": [{"delta": {"content": "READY "}}]})
        if FakeEngine.mode == "gap":
            time.sleep(FakeEngine.pause)
        self.event({"choices": [{"delta": {"content": "now"}}]})
        self.event({"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5}})
        self.wfile.write(b"data: [DONE]\n\n")


class PerformanceLabTests(unittest.TestCase):
    def setUp(self):
        FakeEngine.mode, FakeEngine.pause, FakeEngine.payloads = "ok", 0.0, []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeEngine)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        self.logs, self.hardware_calls = [], []
        self.lab = PL.PerformanceLab(pathlib.Path(tempfile.mkdtemp(prefix="lm-pl-")), self.hardware, lambda: {}, lambda *a: self.logs.append(a))

    def hardware(self, **kwargs):
        self.hardware_calls.append(kwargs)
        return {"gpus": []}

    def run_to_the_end(self, timeout=30):
        self.lab.start(self.url, "model", {}, {"suite": "quick", "repeats": 1})
        deadline = time.monotonic() + timeout
        while self.lab.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.lab.status()

    def test_a_quick_run_completes_with_server_token_counts_and_is_saved(self):
        state = self.run_to_the_end()
        self.assertEqual(state["phase"], "complete", state.get("error"))
        self.assertEqual(state["result"]["summary"]["runCount"], 2)
        self.assertEqual(state["result"]["measurements"][0]["tokenCountSource"], "server usage")
        self.assertEqual(len(json.loads(self.lab.history_path.read_text(encoding="utf-8"))), 1)
        self.assertTrue(self.hardware_calls and all(call == {"force": True} for call in self.hardware_calls))

    def test_a_failed_history_save_does_not_turn_a_finished_benchmark_into_a_failure(self):
        with mock.patch.object(self.lab, "_save_history", side_effect=OSError("disk full")):
            state = self.run_to_the_end()
        self.assertEqual((state["phase"], state["error"]), ("complete", ""))
        self.assertIsNotNone(state["result"])
        self.assertTrue(any("could not be saved" in str(entry[0]) and entry[1:] == ("WARN",) for entry in self.logs), self.logs)

    def test_a_quiet_gap_inside_one_stream_does_not_break_the_next_read(self):
        # The old 3 s socket timeout turned a longer silence into a poisoned socket on the following read.
        FakeEngine.mode, FakeEngine.pause = "gap", 3.6
        result = self.lab._chat_stream(self.url, "model", "hello", 16, timeout=30)
        self.assertEqual(result["outputTokens"], 5)
        self.assertEqual(result["textCharacters"], len("READY now"))

    def test_a_server_that_goes_silent_is_a_failed_measurement_with_a_clear_message(self):
        FakeEngine.mode, FakeEngine.pause = "slow_first", 5.0
        with self.assertRaisesRegex(RuntimeError, "sent nothing for 1 s"):
            self.lab._chat_stream(self.url, "model", "hello", 16, timeout=1)

    def test_cancel_ends_a_request_that_is_still_waiting_for_its_first_token(self):
        FakeEngine.mode, FakeEngine.pause = "stall", 20.0
        self.lab.start(self.url, "model", {}, {"suite": "quick", "repeats": 1})
        time.sleep(1.0)
        started = time.monotonic()
        self.lab.cancel()
        while self.lab.is_running() and time.monotonic() - started < 8:
            time.sleep(0.05)
        self.assertEqual(self.lab.status()["phase"], "cancelled")
        self.assertLess(time.monotonic() - started, 4, "cancel must not wait for the server to answer")

    def test_a_server_without_stream_options_is_asked_again_without_them(self):
        FakeEngine.mode = "reject_usage"
        result = self.lab._chat_stream(self.url, "model", "hello", 16, timeout=30)
        self.assertEqual(["stream_options" in p for p in FakeEngine.payloads], [True, False])
        self.assertEqual(result["outputTokens"], 5)

    def test_a_late_write_from_a_finished_run_cannot_reach_the_next_run(self):
        self.lab.state = {"id": "second", "samples": []}
        self.lab._set("first", samples=["stale"], phase="complete")
        self.assertEqual(self.lab.state, {"id": "second", "samples": []})
        self.lab._set("second", samples=["fresh"])
        self.assertEqual(self.lab.state["samples"], ["fresh"])

    def test_the_context_suite_gets_more_time_than_the_others(self):
        seen = []
        with mock.patch.object(self.lab, "_run_cases", side_effect=lambda *args: seen.append(args[-1]) or []):
            for suite in ("quick", "context"):
                self.lab.start(self.url, "model", {}, {"suite": suite, "repeats": 1, "contextTargetTokens": 8192})
                while self.lab.is_running():
                    time.sleep(0.05)
        self.assertEqual(seen[0], PL.REQUEST_TIMEOUT_SECONDS)
        self.assertGreater(seen[1], PL.REQUEST_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
