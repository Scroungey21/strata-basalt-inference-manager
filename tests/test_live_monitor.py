# FILE: tests/test_live_monitor.py
# WHAT: Checks LiveMonitor's samples, events, totals, rates and plain-words hints, and ResourceLimits' honest report of enforced limits.
# ROLE: tests
# TALKS TO: LiveMonitor.py, ResourceLimits.py
# EDIT HERE: status() and probe() below build the fake engine; change them to test a new case
"""The sampler thread is not started: each test calls _sample() by hand so timing never matters."""
# ===== 1. SETUP: imports, settings, connections, tools =====
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import LiveMonitor  # noqa: E402
import ResourceLimits  # noqa: E402

GPU = {"index": 0, "util": 90, "memUsedMiB": 15900, "memTotalMiB": 16300, "tempC": 70, "powerW": 178, "powerLimitW": 180, "clockMHz": 2400}


def status(**extra):
    base = {"running": True, "ready": True, "paused": False, "pid": 100, "port": 8081, "nativePort": 8081, "runtimeKind": "strata-q4-lite",
            "cpuPct": 12.0, "processRam": 4 * 2**30, "caps": []}
    base.update(extra)
    return base


def probe(state="idle", live=None, requests=None, **extra):
    base = {"kind": "strata-q4-lite", "reachable": True, "state": state, "live": live or {}, "requests": requests or [], "queued": 0, "running": 0,
            "hardware": {"gpus": [dict(GPU)], "cpuPct": 12.0}, "extras": {}, "slots": [], "requestText": True, "load": {}}
    base.update(extra)
    return base


def make_monitor(current_status, current_probe):
    box = {"status": current_status, "probe": current_probe}
    machine = {"ramTotal": 32 * 2**30, "ramAvailable": 20 * 2**30, "gpus": []}
    monitor = LiveMonitor.LiveMonitor(lambda: box["status"], lambda kind, port, log: box["probe"], lambda: machine, lambda n: "", lambda m, level="INFO": None)
    monitor.last_viewed = 2**40  # as if a page were open: snapshot() then never takes a sample of its own
    return monitor, box


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
class LiveMonitorTests(unittest.TestCase):
    def test_not_running_reads_as_stopped(self):
        monitor, _ = make_monitor({"running": False}, probe())
        monitor._sample()
        self.assertEqual(monitor.snapshot()["phase"], "stopped")

    def test_first_sample_logs_the_start_and_the_ready_event(self):
        monitor, _ = make_monitor(status(), probe())
        monitor._sample()
        snap = monitor.snapshot()
        texts = [e["text"] for e in snap["events"]]
        self.assertTrue(any("Engine process started" in t for t in texts))
        self.assertTrue(any("Model ready after" in t for t in texts))
        self.assertEqual(snap["phase"], "ready")

    def test_decode_rate_peak_and_mean_come_from_generating_samples(self):
        monitor, box = make_monitor(status(), probe("generating", {"tokS": 40.0}))
        monitor._sample()
        box["probe"] = probe("generating", {"tokS": 60.0})
        monitor._sample()
        rates = monitor.snapshot()["rates"]
        self.assertEqual((rates["decode"], rates["decodePeak"], rates["decodeMean"]), (60.0, 60.0, 50.0))
        self.assertEqual(monitor.snapshot()["phase"], "busy")

    def test_a_finished_request_is_counted_once_and_logged(self):
        row = {"id": "r1", "state": "completed", "path": "/v1/chat/completions", "promptTokens": 100, "outputTokens": 40, "decodeTokS": 41.2, "ttftS": 1.5}
        monitor, box = make_monitor(status(), probe(requests=[dict(row, state="generating")]))
        monitor._sample()
        box["probe"] = probe(requests=[row])
        monitor._sample()
        monitor._sample()
        snap = monitor.snapshot()
        self.assertEqual(snap["totals"], {"requests": 1, "errors": 0, "promptTokens": 100, "outputTokens": 40})
        self.assertTrue(any("finished: 100 in, 40 out, 41.2 tok/s" in e["text"] for e in snap["events"]))

    def test_a_failed_request_counts_as_an_error(self):
        monitor, _ = make_monitor(status(), probe(requests=[{"id": "r2", "state": "error", "error": "boom", "path": "/v1/messages"}]))
        monitor._sample()
        self.assertEqual(monitor.snapshot()["totals"]["errors"], 1)

    def test_prefill_rate_is_tokens_read_between_samples(self):
        monitor, box = make_monitor(status(), probe("reading", {"promptRead": 1000, "promptTokens": 5000}))
        monitor._sample()
        monitor.previous_read = (monitor.previous_read[0] - 2.0, 1000)  # pretend the last sample was two seconds ago
        box["probe"] = probe("reading", {"promptRead": 1500, "promptTokens": 5000})
        monitor._sample()
        self.assertAlmostEqual(monitor.series[-1]["prefill"], 250.0, delta=5)

    def test_a_new_process_starts_a_fresh_history(self):
        monitor, box = make_monitor(status(), probe())
        monitor._sample()
        box["status"] = status(pid=200)
        monitor._sample()
        self.assertEqual(monitor.history()["pid"], 200)
        self.assertEqual(len(monitor.history()["samples"]), 1)

    def test_stopping_keeps_the_last_numbers_and_logs_the_exit_code(self):
        monitor, box = make_monitor(status(), probe())
        monitor._sample()
        box["status"] = {"running": False, "exitCode": 3, "message": "Process exited (3)"}
        monitor._sample()
        snap = monitor.snapshot()
        self.assertEqual(snap["phase"], "stopped")
        self.assertTrue(any("exit code 3" in e["text"] for e in snap["events"]))
        self.assertTrue(snap["hardware"]["gpus"])

    def test_history_can_be_read_from_a_point_in_time(self):
        monitor, _ = make_monitor(status(), probe())
        monitor._sample()
        monitor._sample()
        self.assertEqual(monitor.history(since=monitor.series[-1]["t"])["samples"], [])


class HintTests(unittest.TestCase):
    def test_full_vram_hot_gpu_and_power_limit_each_get_a_hint(self):
        hot = dict(GPU, tempC=88)
        snap = {"hardware": {"gpus": [hot], "ramTotalGiB": 32, "ramUsedGiB": 31.5}, "engine": {"queued": 2, "extras": {"commitWarning": "low pagefile"}}}
        text = " ".join(h["text"] for h in LiveMonitor.build_hints(snap))
        for expected in ("memory is 98% full", "88 °C", "power limit", "RAM is free", "commit-limit", "2 request(s) are waiting"):
            self.assertIn(expected, text)

    def test_a_calm_machine_gets_no_hints(self):
        calm = dict(GPU, memUsedMiB=8000, tempC=60, powerW=100)
        self.assertEqual(LiveMonitor.build_hints({"hardware": {"gpus": [calm], "ramTotalGiB": 32, "ramUsedGiB": 10}, "engine": {}}), [])


class ResourceLimitsTests(unittest.TestCase):
    BALANCED = {"cpu": 80, "gpu": 80, "ram": 70, "vramReserve": 15}
    PERFORMANCE = {"cpu": 98, "gpu": 98, "ram": 90, "vramReserve": 2}

    def test_balanced_reserves_follow_the_preset(self):
        limits = ResourceLimits.derive(self.BALANCED, 32.0, 16384, {"RuntimeKind": "strata-q4-lite"}, 4.0)
        self.assertEqual((limits["cpuCap"], limits["gpuPercent"], limits["ramKeepGiB"]), (80, 80, 9.6))
        self.assertEqual(limits["vramReserveMiB"], 2458)

    def test_performance_asks_for_no_cpu_or_gpu_limit_and_never_goes_below_the_display_floor(self):
        limits = ResourceLimits.derive(self.PERFORMANCE, 32.0, 16384, {"RuntimeKind": "strata-q4-lite"}, 4.0)
        self.assertEqual((limits["cpuCap"], limits["gpuPercent"]), (None, None))
        self.assertEqual(limits["vramReserveMiB"], 1536)

    def test_a_basalt_profile_number_beats_the_preset_but_the_default_does_not(self):
        default = ResourceLimits.derive(self.BALANCED, 32.0, 16384, {"RuntimeKind": "basalt", "BasaltVramReserveMiB": 700, "BasaltRamReserveMiB": 4096}, 4.0)
        typed = ResourceLimits.derive(self.BALANCED, 32.0, 16384, {"RuntimeKind": "basalt", "BasaltVramReserveMiB": 900, "BasaltRamReserveMiB": 8192}, 4.0)
        self.assertEqual((default["vramReserveMiB"], default["ramReserveMiB"]), (2458, 9830))
        self.assertEqual((typed["vramReserveMiB"], typed["ramReserveMiB"]), (900, 8192))

    def test_gpu_power_cap_is_reported_unavailable_without_administrator_rights(self):
        limits = ResourceLimits.derive(self.BALANCED, 32.0, 16384, {"RuntimeKind": "strata-q4-lite"}, 4.0)
        rows = {r["key"]: r for r in ResourceLimits.caps_rows(limits, limits, "strata-q4-lite", False, "CPU hard cap 80%", "")}
        self.assertEqual(rows["gpu"]["state"], "unavailable")
        self.assertIn("administrator", rows["gpu"]["detail"])
        self.assertEqual((rows["cpu"]["state"], rows["ram"]["state"], rows["vram"]["state"]), ("applied", "applied", "applied"))

    def test_a_changed_reserve_is_marked_as_applying_at_the_next_start(self):
        launched = ResourceLimits.derive(self.BALANCED, 32.0, 16384, {"RuntimeKind": "strata-q4-lite"}, 4.0)
        now = ResourceLimits.derive(self.PERFORMANCE, 32.0, 16384, {"RuntimeKind": "strata-q4-lite"}, 4.0)
        rows = {r["key"]: r for r in ResourceLimits.caps_rows(now, launched, "strata-q4-lite", True, "", "")}
        self.assertEqual((rows["ram"]["state"], rows["vram"]["state"]), ("restart", "restart"))
        self.assertEqual(rows["cpu"]["state"], "inactive")


# ===== 3. RUN: what executes when this file is used =====
if __name__ == "__main__":
    unittest.main()
