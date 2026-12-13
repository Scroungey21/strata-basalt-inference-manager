# FILE: tests/test_python_detection.py
# WHAT: Proves Python 3.12+ detection accepts new interpreters and rejects old ones.
# ROLE: tests
# TALKS TO: RuntimeAdapters.py
"""Python 3.12+ detection. Regression test for the child-probe SyntaxError that hid every PATH Python."""
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import RuntimeAdapters as RA  # noqa: E402


def fake_python(folder: pathlib.Path, name: str, version: str) -> pathlib.Path:
    path = folder / name
    path.write_text(f"#!/bin/sh\necho /fake/prefix/bin/python\necho {version}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class PythonDetectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lm-py-"))
        self._path = os.environ.get("PATH", "")

    def tearDown(self):
        os.environ["PATH"] = self._path

    @unittest.skipIf(os.name == "nt", "fixtures are /bin/sh scripts, which Windows cannot execute")
    def test_verifies_version_and_rejects_older_pythons(self):
        new = fake_python(self.tmp, "py312", "3.12.7")
        old_dir = self.tmp / "old"
        old_dir.mkdir()
        old = fake_python(old_dir, "py39", "3.9.1")
        self.assertIsNotNone(RA._verify_python312(str(new), []))
        self.assertIsNone(RA._verify_python312(str(old), []))

    @unittest.skipIf(os.name == "nt", "fixtures are /bin/sh scripts, which Windows cannot execute")
    def test_path_only_python_is_found_without_py_launcher(self):
        # Simulate a PATH-only machine: no py launcher, only a verified python3 on PATH.
        fake_python(self.tmp, "python3", "3.13.0")
        os.environ["PATH"] = str(self.tmp)
        found = RA.find_python312()
        self.assertIsNotNone(found, "a PATH python3.13 must be detected")
        self.assertEqual(found["version"], "3.13.0")

    def test_real_interpreter_detected_when_available(self):
        import shutil
        import subprocess
        python3 = shutil.which("python3")
        if not python3:
            self.skipTest("no python3 on PATH")
        probe = subprocess.run([python3, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                               capture_output=True, text=True, timeout=30)
        if tuple(int(x) for x in probe.stdout.strip().split(".")) < (3, 12):
            self.skipTest("PATH python3 is older than 3.12")
        found = RA.find_python312()
        self.assertIsNotNone(found, "a 3.12+ python3 is on PATH but was not detected")
        major, minor = (int(x) for x in found["version"].split(".")[:2])
        self.assertGreaterEqual((major, minor), (3, 12))


class ProbeTests(unittest.TestCase):
    """The probe helper reports failure as None, never as text the callers have to regex-parse."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lm-probe-"))

    def test_probe_gets_end_of_input_and_returns_exit_code_and_both_streams(self):
        code = "import sys; print('in=' + repr(sys.stdin.read())); print('warn', file=sys.stderr); sys.exit(3)"
        result = RA._run(sys.executable, ["-c", code], timeout=30)
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr.strip()), (3, "in=''", "warn"))
        self.assertEqual(RA._output_text(result).split(), ["in=''", "warn"])

    def test_probe_that_cannot_run_or_times_out_is_none(self):
        self.assertIsNone(RA._run(str(self.tmp / "missing.exe"), ["--version"]))
        self.assertIsNone(RA._run(sys.executable, ["-c", "import time; time.sleep(30)"], timeout=1))
        self.assertEqual(RA._output_text(None), "")

    def test_strata_engine_that_cannot_run_is_still_registered_with_an_inconclusive_note(self):
        engine = self.tmp / "strata-q4-lite.exe"
        engine.write_text("not an executable", encoding="utf-8")
        probe = RA.probe_runtime(str(engine), "strata-q4-lite")
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["version"], "Unknown")
        self.assertEqual(probe["probeText"], "")
        self.assertIn("inconclusive", probe["error"])

    def test_basalt_whose_serve_help_cannot_run_is_not_marked_serve_capable(self):
        root = self.tmp / "basalt-v0.7.3-windows-x64"
        (root / "bin").mkdir(parents=True)
        (root / "serve").mkdir()
        (root / "requirements.txt").write_text("numpy\n", encoding="utf-8")
        engine = root / "bin" / "basalt.exe"
        engine.write_text("not an executable", encoding="utf-8")
        probe = RA.probe_runtime(str(engine), "basalt")
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["version"], "0.7.3", "the release folder still names the version")
        self.assertTrue(any("serve CLI probing was inconclusive" in w for w in probe["warnings"]))


if __name__ == "__main__":
    unittest.main()
