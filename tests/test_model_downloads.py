# FILE: tests/test_model_downloads.py
# WHAT: Proves Hugging Face downloads finish, verify, never overwrite, pause/resume and survive a force exit.
# ROLE: tests
# TALKS TO: ModelDownloads.py
"""A local HTTP server with byte-range support stands in for huggingface.co."""
import errno
import hashlib
import http.server
import pathlib
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ModelDownloads as MD  # noqa: E402

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB, distinct bytes so a wrong offset corrupts the hash
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


class RangeHandler(http.server.BaseHTTPRequestHandler):
    ranges: list[str] = []
    delay = 0.0
    wrong_offset = False  # answer a Range request with 206 but start the body at byte 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        header = self.headers.get("Range", "")
        RangeHandler.ranges.append(header)
        start = int(header.split("=")[1].split("-")[0]) if header else 0
        if RangeHandler.wrong_offset and header:
            start = 0
        body = PAYLOAD[start:]
        self.send_response(206 if header else 200)
        self.send_header("Content-Length", str(len(body)))
        if header:
            self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
        self.end_headers()
        try:
            for offset in range(0, len(body), 64 * 1024):
                self.wfile.write(body[offset:offset + 64 * 1024])
                self.wfile.flush()
                if RangeHandler.delay:
                    time.sleep(RangeHandler.delay)
        except (ConnectionError, OSError):
            pass  # the client paused or cancelled mid-transfer


class CdnHandler(RangeHandler):
    """The second host a Hub redirect points at; it remembers every Authorization header it receives."""
    authorizations: list[str | None] = []

    def do_GET(self):
        CdnHandler.authorizations.append(self.headers.get("Authorization"))
        super().do_GET()


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    """Stands in for huggingface.co: answers every file request with a 302 to another host."""
    authorizations: list[str | None] = []
    location = ""

    def log_message(self, *args):
        pass

    def do_GET(self):
        RedirectHandler.authorizations.append(self.headers.get("Authorization"))
        self.send_response(302)
        self.send_header("Location", RedirectHandler.location + self.path)
        self.send_header("Content-Length", "0")
        self.end_headers()


class ModelDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls._hub = MD.HUB_URL
        MD.HUB_URL = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        MD.HUB_URL = cls._hub
        cls.server.shutdown()

    def setUp(self):
        RangeHandler.ranges, RangeHandler.delay, RangeHandler.wrong_offset = [], 0.0, False
        self.dest = pathlib.Path(tempfile.mkdtemp(prefix="lm-dl-"))
        self.state = {"hfDownloadJobs": {}}
        self.completed = []

    def engine(self, token=""):
        return MD.ModelDownloads(lambda: self.state["hfDownloadJobs"], lambda: None, lambda *a: None,
                                 lambda: token, lambda job, base: self.completed.append(job["id"]), "test")

    def tasks(self, sha=DIGEST):
        return [{"id": "main", "repo": "org/model", "revision": "main", "prefix": "", "role": "main",
                 "files": [{"name": "weights/model.basalt", "size": len(PAYLOAD), "sha256": sha}]}]

    def wait(self, engine, job_id, timeout=20):
        deadline = time.monotonic() + timeout
        while engine.is_running(job_id) and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.state["hfDownloadJobs"][job_id]

    def test_download_verifies_and_places_the_file(self):
        engine = self.engine()
        job = self.wait(engine, engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"])
        target = self.dest / "weights" / "model.basalt"
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual(target.read_bytes(), PAYLOAD)
        self.assertFalse(list(self.dest.rglob("*.part")), "no partial file may remain after success")
        self.assertEqual(self.completed, [job["id"]])

    def test_force_exit_resumes_from_the_partial_file(self):
        # Simulate a crash: state says "downloading", half the bytes are in the .part file.
        (self.dest / "weights").mkdir()
        part = self.dest / "weights" / "model.basalt.part"
        part.write_bytes(PAYLOAD[: len(PAYLOAD) // 2])
        self.state["hfDownloadJobs"]["crashed"] = {
            "id": "crashed", "status": "downloading", "total": 1, "totalBytes": len(PAYLOAD), "files": [],
            "_spec": {"tasks": self.tasks(), "destination": str(self.dest)}, "_parts": [str(part)]}
        engine = self.engine()  # a fresh process after restart
        self.assertEqual(engine.recover(), 1)
        job = self.wait(engine, "crashed")
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual(RangeHandler.ranges, [f"bytes={len(PAYLOAD) // 2}-"], "must request only the missing bytes")
        self.assertEqual((self.dest / "weights" / "model.basalt").read_bytes(), PAYLOAD)

    def test_pause_keeps_partial_data_and_resume_finishes(self):
        RangeHandler.delay = 0.05
        engine = self.engine()
        job_id = engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"]
        time.sleep(0.3)
        engine.control(job_id, "pause")
        job = self.wait(engine, job_id)
        self.assertEqual(job["status"], "paused")
        kept = engine.partial_bytes(job)
        self.assertGreater(kept, 0, "pausing must keep the bytes already received")
        RangeHandler.delay = 0.0
        engine.control(job_id, "resume")
        job = self.wait(engine, job_id)
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertTrue(RangeHandler.ranges[-1].startswith("bytes="), "resume must use a Range request")
        self.assertEqual((self.dest / "weights" / "model.basalt").read_bytes(), PAYLOAD)

    def test_cancel_removes_partial_files(self):
        RangeHandler.delay = 0.05
        engine = self.engine()
        job_id = engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"]
        time.sleep(0.3)
        engine.control(job_id, "cancel")
        job = self.wait(engine, job_id)
        self.assertEqual(job["status"], "cancelled")
        self.assertFalse(list(self.dest.rglob("*.part")))

    def test_existing_user_file_is_never_overwritten(self):
        (self.dest / "weights").mkdir()
        mine = self.dest / "weights" / "model.basalt"
        mine.write_bytes(b"user data")
        engine = self.engine()
        job = self.wait(engine, engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"])
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual(mine.read_bytes(), b"user data")
        self.assertEqual((self.dest / "weights" / "model (download 2).basalt").read_bytes(), PAYLOAD)

    def test_hash_mismatch_fails_and_discards_the_corrupt_file(self):
        engine = self.engine()
        job = self.wait(engine, engine.start(self.tasks(sha="0" * 64), self.dest, {"repo": "org/model"})["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("SHA-256", job["message"])
        self.assertFalse(list(self.dest.rglob("*.part")))
        self.assertFalse((self.dest / "weights" / "model.basalt").exists())

    def test_path_traversal_in_saved_state_is_rejected(self):
        tasks = self.tasks()
        tasks[0]["files"][0]["name"] = "../escape.bin"
        engine = self.engine()
        job = self.wait(engine, engine.start(tasks, self.dest, {"repo": "org/model"})["id"])
        self.assertEqual(job["status"], "error")
        self.assertFalse((self.dest.parent / "escape.bin").exists())

    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_token_is_not_sent_to_the_host_a_redirect_points_at(self):
        CdnHandler.authorizations, RedirectHandler.authorizations = [], []
        RedirectHandler.location = self.serve(CdnHandler)
        self.addCleanup(setattr, MD, "HUB_URL", MD.HUB_URL)
        MD.HUB_URL = self.serve(RedirectHandler)
        engine = self.engine(token="hf_secret")
        job = self.wait(engine, engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"])
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual(RedirectHandler.authorizations, ["Bearer hf_secret"], "the Hub itself still gets the token")
        self.assertEqual(CdnHandler.authorizations, [None], "the second host must never see the token")

    def test_a_tls_reset_mid_transfer_is_retried(self):
        engine = self.engine()
        original, calls = engine._stream, []

        def reset_once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise ssl.SSLError("simulated TLS reset")
            return original(*args)

        engine._stream = reset_once
        job = self.wait(engine, engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"], timeout=30)
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual(len(calls), 2)

    def test_a_full_disk_fails_at_once_without_retrying(self):
        engine = self.engine()
        original, calls = engine._stream, []
        engine._stream = lambda *args: (calls.append(1), original(*args))[1]
        with mock.patch.object(MD.os, "fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            job = self.wait(engine, engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"])
        self.assertEqual(job["status"], "error")
        self.assertIn("disk", job["message"])
        self.assertEqual(len(calls), 1, "a disk error is not a network drop")

    def test_pause_and_cancel_leave_a_finished_job_alone(self):
        engine = self.engine()
        job_id = engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"]
        message = self.wait(engine, job_id)["message"]
        for action in ("pause", "cancel"):
            shown = engine.control(job_id, action)
            self.assertEqual((shown["status"], shown["message"]), ("complete", message))
        self.assertEqual((self.dest / "weights" / "model.basalt").read_bytes(), PAYLOAD)
        RangeHandler.delay = 0.05
        second = engine.start(self.tasks(), self.dest / "other", {"repo": "org/model"})["id"]
        time.sleep(0.3)
        engine.control(second, "cancel")
        cancelled = self.wait(engine, second)
        self.assertEqual(engine.control(second, "pause")["message"], cancelled["message"])
        self.assertEqual(engine.control(second, "pause")["status"], "cancelled")

    def test_hashing_a_large_file_can_be_stopped(self):
        big = self.dest / "big.bin"
        big.write_bytes(bytes(MD.HASH_CHUNK_BYTES * 2 + 1))
        calls = []

        def stop():
            calls.append(1)
            if len(calls) == 2:
                raise MD.DownloadStopped("pause")

        with self.assertRaises(MD.DownloadStopped):
            MD.sha256_of(big, stop)
        self.assertEqual(len(calls), 2, "the hash must stop between chunks, not run to the end")
        self.assertEqual(MD.sha256_of(big), hashlib.sha256(big.read_bytes()).hexdigest())

    def test_claiming_a_taken_name_picks_a_free_one(self):
        part, target = self.dest / "a.bin.part", self.dest / "a.bin"
        part.write_bytes(b"new")
        target.write_bytes(b"user")
        placed = MD.move_into_place(part, target)
        self.assertEqual(placed.name, "a (download 2).bin")
        self.assertEqual((target.read_bytes(), placed.read_bytes()), (b"user", b"new"))
        self.assertFalse(part.exists())

    def test_resuming_after_a_download_rename_keeps_one_partial_file(self):
        (self.dest / "weights").mkdir()
        mine = self.dest / "weights" / "model.basalt"
        mine.write_bytes(b"user data")
        RangeHandler.delay = 0.05
        engine = self.engine()
        job_id = engine.start(self.tasks(), self.dest, {"repo": "org/model"})["id"]
        time.sleep(0.3)
        engine.control(job_id, "pause")
        job = self.wait(engine, job_id)
        self.assertEqual(job["status"], "paused")
        self.assertEqual([p.name for p in self.dest.rglob("*.part")], ["model (download 2).basalt.part"])
        self.assertEqual(len(job["_parts"]), 1)
        RangeHandler.delay = 0.0
        engine.control(job_id, "resume")
        job = self.wait(engine, job_id)
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertTrue(RangeHandler.ranges[-1].startswith("bytes="), "resume must continue the renamed partial file")
        self.assertEqual(sorted(p.name for p in (self.dest / "weights").iterdir()), ["model (download 2).basalt", "model.basalt"])
        self.assertEqual(((self.dest / "weights" / "model (download 2).basalt").read_bytes(), mine.read_bytes()), (PAYLOAD, b"user data"))

    def test_a_server_that_resumes_at_the_wrong_byte_restarts_the_file(self):
        (self.dest / "weights").mkdir()
        part = self.dest / "weights" / "model.basalt.part"
        half = len(PAYLOAD) // 2
        part.write_bytes(PAYLOAD[:half])
        self.state["hfDownloadJobs"]["crashed"] = {
            "id": "crashed", "status": "downloading", "total": 1, "totalBytes": len(PAYLOAD), "files": [],
            "_spec": {"tasks": self.tasks(), "destination": str(self.dest)}, "_parts": [str(part)]}
        RangeHandler.wrong_offset = True
        engine = self.engine()
        engine.recover()
        job = self.wait(engine, "crashed", timeout=30)
        self.assertEqual(job["status"], "complete", job.get("message"))
        self.assertEqual((self.dest / "weights" / "model.basalt").read_bytes(), PAYLOAD)
        self.assertEqual(RangeHandler.ranges, [f"bytes={half}-", ""], "the stale partial must be dropped, then fetched whole")


if __name__ == "__main__":
    unittest.main()
