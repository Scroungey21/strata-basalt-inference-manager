# FILE: tests/live_release_check.py
# WHAT: Optional live check: downloads the real Windows archives and runs the installer.
# ROLE: tests
# TALKS TO: RuntimeUpdater.py
"""Optional live check: downloads the published Windows archives and runs the real installer.

Usage:  python tests/live_release_check.py        (about 150 MB of downloads, needs internet)
These values were taken from the public GitHub release pages and their SHA256SUMS files.
"""
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from RuntimeUpdater import install_release  # noqa: E402

CASES = {
    "basalt": ({"tag": "v0.7.3"}, {
        "name": "basalt-v0.7.3-windows-x64.zip",
        "url": "https://github.com/jesdga95/basalt/releases/download/v0.7.3/basalt-v0.7.3-windows-x64.zip",
        "size": 81687865, "digest": "sha256:7da2e73c36262bec8d7d320eea5ac13eb8257989ff031332bd4975535ab11fbb"}),
    "strata": ({"tag": "v0.2.29"}, {
        "name": "strata-q4-lite-0.1.78-windows-x86_64-sycl-port.tar.gz",
        "url": "https://github.com/Niko1221/Strata/releases/download/v0.2.29/strata-q4-lite-0.1.78-windows-x86_64-sycl-port.tar.gz",
        "size": 66768826, "digest": "sha256:2315bf67636c56b09879a6a08f9ef0b2be34db6b6abb30e6432600fa566e65e0"}),
}

if __name__ == "__main__":
    managed = pathlib.Path(tempfile.mkdtemp(prefix="lm-live-"))
    failures = 0
    try:
        for project, (release, asset) in CASES.items():
            result = install_release(project, release, asset, managed, lambda _: None)
            exe = pathlib.Path(result["path"])
            ok = exe.is_file()
            if project == "basalt":
                ok = ok and (exe.parent.parent / "serve").is_dir() and (exe.parent.parent / "requirements.txt").is_file()
            print(f"{project}: {'OK' if ok else 'FAILED'}  {exe}")
            failures += 0 if ok else 1
    finally:
        shutil.rmtree(managed, ignore_errors=True)
    sys.exit(1 if failures else 0)
