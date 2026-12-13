# FILE: tests/test_runtime_states.py
# WHAT: Proves runtime registration, discovery, Basalt setup re-detection and update checks.
# ROLE: tests
# TALKS TO: BasaltSetup.py, StrataManager.py
"""Runtime registration, recovery, discovery, setup re-detection and GitHub error handling.

Runs the real StrataManager against a throwaway LOCALAPPDATA. Engines are small
POSIX shell stand-ins that answer the same --version / --features / --help probes.
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

_SANDBOX = pathlib.Path(tempfile.mkdtemp(prefix="lm-states-"))
os.environ["LOCALAPPDATA"] = str(_SANDBOX / "local")
os.environ["LIM_AUTO_PREPARE"] = "0"  # tests drive setup explicitly; never pip-install real wheels
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import BasaltSetup as BS  # noqa: E402
import StrataManager as SM  # noqa: E402

STRATA_ENGINE = """#!/bin/sh
case "$1" in
  --version) echo "strata-q4-lite 0.1.78" ;;
  --features) echo "serve=1" ;;
  --help) echo "Usage: strata-q4-lite [--serve] [--model PATH] [--port N]" ;;
esac
"""
BASALT_ENGINE = """#!/bin/sh
case "$1" in
  --version) echo "basalt 0.7.3" ;;
  serve) echo "Usage: basalt serve [--config PATH]" ;;
esac
"""


def write_exe(path: pathlib.Path, body: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class RuntimeStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = SM.StrataManager(SM.APP_ROOT)
        cls.work = pathlib.Path(tempfile.mkdtemp(prefix="lm-work-"))

    def test_strata_engine_without_server_component_is_not_launch_ready(self):
        # strata-q4-lite.exe only speaks stdin/stdout; the HTTP API comes from Strata's control component.
        exe = write_exe(self.work / "strata-bare" / "strata-q4-lite.exe", STRATA_ENGINE)
        runtime = self.m.add_runtime(str(exe), "strata-q4-lite", persist=True)
        summary = next(r for r in self.m.runtime_summaries() if r["id"] == runtime["id"])
        self.assertTrue(summary["exists"])
        self.assertFalse(summary["serverReady"])
        self.assertFalse(summary["launchReady"])

    def test_strata_engine_is_ready_and_survives_being_moved_back(self):
        exe = write_exe(self.work / "strata-a" / "strata-q4-lite.exe", STRATA_ENGINE)
        write_exe(self.work / "strata-a" / "control" / "python" / "python.exe", "#!/bin/sh\n")
        write_exe(self.work / "strata-a" / "control" / "serve" / "server.py", "")
        runtime = self.m.add_runtime(str(exe), "strata-q4-lite", persist=True)
        summary = next(r for r in self.m.runtime_summaries() if r["id"] == runtime["id"])
        self.assertTrue(summary["exists"])
        self.assertTrue(summary["serverReady"])
        self.assertTrue(summary["launchReady"])
        exe.rename(exe.with_name("moved.exe"))
        summary = next(r for r in self.m.runtime_summaries() if r["id"] == runtime["id"])
        self.assertFalse(summary["exists"], "a missing executable must be reported as missing")
        self.assertFalse(summary["launchReady"])
        exe.with_name("moved.exe").rename(exe)
        summary = next(r for r in self.m.runtime_summaries() if r["id"] == runtime["id"])
        self.assertTrue(summary["launchReady"])

    def test_manager_managed_copy_is_discovered_without_registration(self):
        write_exe(self.m.root / "managed-runtimes" / "strata-q4-lite" / "v9.9" / "strata-q4-lite.exe", STRATA_ENGINE)
        found = [c["path"] for c in self.m.runtime_candidates(include_registered=False)]
        self.assertTrue(any("v9.9" in p and p.endswith("strata-q4-lite.exe") for p in found))

    def test_basalt_version_comes_from_release_folder_when_the_exe_cannot_start(self):
        # Before CUDA 13 DLLs exist basalt.exe fails to start, so --version prints nothing.
        root = self.work / "basalt-v0.7.3-windows-x64"
        write_exe(root / "bin" / "basalt.exe", "#!/bin/sh\nexit 1\n")
        (root / "serve").mkdir(exist_ok=True)
        (root / "requirements.txt").write_text("numpy==2.5.3\n", encoding="utf-8")
        runtime = self.m.add_runtime(str(root / "bin" / "basalt.exe"), "basalt", persist=True)
        self.assertEqual(runtime["version"], "0.7.3")
        self.assertTrue(runtime["features"]["multiModelRouter"])

    @unittest.skipIf(os.name == "nt", "needs the /bin/sh engine stand-in to report its version")
    def test_installed_strata_matches_latest_by_asset_version(self):
        exe = write_exe(self.work / "strata-asset" / "strata-q4-lite.exe", STRATA_ENGINE)
        self.m.add_runtime(str(exe), "strata-q4-lite", persist=True)
        release = {"tag_name": "v0.2.29", "assets": [{"name": "strata-q4-lite-0.1.78-windows-x86_64-cuda-cuda12.tar.gz",
                   "size": 1, "browser_download_url": "https://example.invalid/a", "digest": "sha256:" + "a" * 64}]}
        self.m._github_json = lambda url, timeout=25: release if "Strata" in url else {"tag_name": "v0", "assets": []}
        self.m._release_cache.clear()
        try:
            result = self.m.github_updates(force=True)
        finally:
            del self.m._github_json
        self.assertTrue(result["strata"]["upToDate"], "engine 0.1.78 is the build shipped by release v0.2.29")

    def test_basalt_tree_is_ready_once_the_release_files_are_present(self):
        root = self.work / "basalt-tree"
        write_exe(root / "bin" / "basalt.exe", BASALT_ENGINE)
        (root / "serve").mkdir(exist_ok=True)
        (root / "requirements.txt").write_text("numpy==2.5.3\n", encoding="utf-8")
        runtime = self.m.add_runtime(str(root / "bin" / "basalt.exe"), "basalt", persist=True)
        self.assertTrue(runtime["ready"], "a complete release tree must not be reported unavailable")

    def test_setup_redetects_python_that_was_missing_at_registration(self):
        # Basalt registered before Python existed: the stored interpreter record is empty.
        root = self.work / "basalt-setup"
        write_exe(root / "bin" / "basalt.exe", BASALT_ENGINE)
        (root / "serve").mkdir(exist_ok=True)
        (root / "requirements.txt").write_text("numpy==2.5.3\n", encoding="utf-8")
        runtime = self.m.add_runtime(str(root / "bin" / "basalt.exe"), "basalt", persist=True)
        runtime["python"] = {}
        fake_py = write_exe(self.work / "fakepy" / "python", "#!/bin/sh\nexit 0\n")
        original = BS.find_python312
        BS.find_python312 = lambda: {"executable": str(fake_py), "args": [], "version": "3.12.7",
                                     "pythonPath": str(fake_py), "display": "fake python 3.12.7"}
        try:
            self.m.start_runtime_setup(runtime["id"])
            job = self.m.runtime_setup_jobs.get(runtime["id"], {})
            thread = job.get("thread")
            if isinstance(thread, threading.Thread):
                thread.join(timeout=60)
        finally:
            BS.find_python312 = original
        self.assertEqual(runtime["python"].get("executable"), str(fake_py), "setup must re-detect Python")
        self.assertNotIn("no longer available", runtime.get("setupMessage", ""))

    def test_concurrent_state_saves_never_fail_or_corrupt_the_file(self):
        # Download workers, setup workers and HTTP handlers save at the same moment (WinError 32 before the fix).
        errors = []

        def hammer(n):
            try:
                for i in range(40):
                    self.m.state.setdefault("stressTest", {})[f"{n}-{i}"] = i
                    self.m._save_state()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        saved = json.loads(self.m.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["stressTest"]), 8 * 40)
        self.assertEqual(list(self.m.state_path.parent.glob("gui-state.json.*.tmp")), [], "no temp files left behind")
        self.m.state.pop("stressTest", None)
        self.m._save_state()

    def test_github_rate_limit_is_reported_as_github_not_huggingface(self):
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1767225600"}

        def rate_limited(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "rate limit", headers, None)

        original = urllib.request.urlopen
        urllib.request.urlopen = rate_limited
        self.m._release_cache.clear()
        try:
            result = self.m.github_updates(force=True)
        finally:
            urllib.request.urlopen = original
        message = result["strata"]["error"]
        self.assertIn("anonymous API limit", message)
        self.assertNotIn("Hugging Face", message)

    def test_release_metadata_is_cached_until_forced(self):
        calls = []

        def fake_github(url, timeout=25):
            calls.append(url)
            return {"tag_name": "v1.0.0", "assets": []}

        self.m._github_json = fake_github
        self.m._release_cache.clear()
        try:
            self.m.github_updates()
            first = len(calls)
            self.m.github_updates()
            self.assertEqual(len(calls), first, "second check inside the TTL must use the cache")
            self.m.github_updates(force=True)
            self.assertEqual(len(calls), first * 2, "forced refresh must hit GitHub again")
        finally:
            del self.m._github_json


if __name__ == "__main__":
    unittest.main()
