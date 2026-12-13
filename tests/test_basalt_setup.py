# FILE: tests/test_basalt_setup.py
# WHAT: Proves Basalt setup commands never wait on the console, time out cleanly, and a failed save cannot leave setup stuck.
# ROLE: tests
# TALKS TO: BasaltSetup.py
"""Real child processes (the running Python), no pip and no network."""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import BasaltSetup as BS  # noqa: E402


class RunLoggedTests(unittest.TestCase):
    def test_child_gets_end_of_input_instead_of_waiting_on_the_console(self):
        lines = []
        code = BS.run_logged([sys.executable, "-c", "import sys; print('stdin=' + repr(sys.stdin.read()))"],
                             "stdin probe", lines.append, timeout=30)
        self.assertEqual(code, 0)
        self.assertIn("stdin=''", lines)

    @unittest.skipUnless(os.name == "nt", "the process-tree kill is taskkill, which Windows has")
    def test_timeout_kills_the_children_of_the_command_too(self):
        pid_file = pathlib.Path(tempfile.mkdtemp(prefix="lm-bs-")) / "grandchild.pid"
        grandchild = "import os, time, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
        parent = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grandchild!r}, {str(pid_file)!r}]); "
                  "time.sleep(120)")
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            BS.run_logged([sys.executable, "-c", parent], "hung pip", lambda line: None, timeout=3)
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        pid = pid_file.read_text()
        time.sleep(1)
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
        self.assertNotIn(pid, listing, "the grandchild must not survive the timeout")


class WorkerTests(unittest.TestCase):
    def test_a_failing_state_save_cannot_leave_setup_stuck_in_preparing(self):
        runtime = {"id": "rt-1", "kind": "basalt", "root": tempfile.mkdtemp(prefix="lm-bs-root-"), "dependencyStatus": "Preparing"}

        def broken_save():
            raise OSError("disk full")

        setup = BS.BasaltSetup(lambda runtime_id: runtime, broken_save, lambda *args: None)
        setup.jobs["rt-1"] = {"running": True}
        setup._worker("rt-1")  # no requirements.txt in the root: fails before any command runs
        self.assertEqual(setup.jobs["rt-1"], {"running": False})
        self.assertEqual(runtime["dependencyStatus"], "Failed")
        self.assertIn("requirements.txt", runtime["setupMessage"])
        self.assertTrue(any("could not be saved" in line for line in runtime["setupLog"]))


if __name__ == "__main__":
    unittest.main()
