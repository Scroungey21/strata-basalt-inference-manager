# FILE: tests/test_runtime_updater.py
# WHAT: Proves the side-by-side installer verifies digests, extracts safely and never overwrites.
# ROLE: tests
# TALKS TO: RuntimeUpdater.py
"""Side-by-side install pipeline: digest checks, safe extraction, no overwrite of other installs.

Archives use the same layouts as the published Windows releases (verified against
the live Basalt v0.7.3 zip and Strata v0.2.29 tarball). Downloads are replaced by a
local copy so these tests need no network.
"""
import hashlib
import io
import os
import pathlib
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import RuntimeUpdater as RU  # noqa: E402


def sha256_of(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RuntimeUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lm-ru-"))
        self.managed = self.tmp / "managed-runtimes"
        self.payloads = self.tmp / "payloads"
        self.payloads.mkdir()
        self._original_download = RU._download
        RU._download = self._local_download

    def tearDown(self):
        RU._download = self._original_download
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _local_download(self, url, target, expected_size, progress, stage):
        source = self.payloads / pathlib.PurePosixPath(url).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        size = target.stat().st_size
        progress({"stage": stage, "bytes": size, "totalBytes": size, "percent": 100.0})
        return sha256_of(target), size

    def make_basalt_zip(self, name="basalt-v0.7.3-windows-x64.zip", include_serve=True, extra=None):
        path = self.payloads / name
        wrapper = "basalt-v0.7.3-windows-x64"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{wrapper}/bin/basalt.exe", b"MZ fake basalt")
            zf.writestr(f"{wrapper}/requirements.txt", "numpy==2.5.3\r\n")
            if include_serve:
                zf.writestr(f"{wrapper}/serve/__init__.py", "")
            for member, data in (extra or {}).items():
                zf.writestr(member, data)
        return path

    def make_strata_tgz(self, name="strata-q4-lite-0.1.77-windows-x86_64-cuda-cuda13.tar.gz"):
        path = self.payloads / name
        with tarfile.open(path, "w:gz") as tf:
            for member, data in (("strata-q4-lite.exe", b"MZ fake strata"), ("MSVCP140.dll", b"dll")):
                info = tarfile.TarInfo(member)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return path

    @staticmethod
    def asset_for(path, digest=None, name=None):
        return {"name": name or path.name, "url": f"https://github.com/o/r/releases/download/v1/{path.name}",
                "size": path.stat().st_size, "digest": "sha256:" + (digest or sha256_of(path))}

    def make_control_zip(self, wrapper="", include_python=True, name="strata-control-0.1.78-windows-x86_64.zip"):
        path = self.payloads / name
        prefix = f"{wrapper}/" if wrapper else ""
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{prefix}serve/server.py", "print('server')")
            zf.writestr(f"{prefix}tools/strata_tokenizer.py", "")
            if include_python:
                zf.writestr(f"{prefix}python/python.exe", b"MZ fake python")
        return path

    def test_strata_server_component_installs_inside_the_engine_folder(self):
        engine = RU.install_release("strata", {"tag": "v0.2.29"}, self.asset_for(self.make_strata_tgz()), self.managed, lambda _: None)
        for wrapper in ("", "0.1.78"):  # published zips may or may not wrap the component in a folder
            destination = pathlib.Path(engine["root"]) / ("control" if not wrapper else "control-wrapped")
            archive = self.make_control_zip(wrapper, name=f"control-{wrapper or 'flat'}.zip")
            result = RU.install_release("strata-control", {"tag": "v0.2.29"}, self.asset_for(archive), self.managed,
                                        lambda _: None, destination=destination)
            self.assertTrue((destination / "serve" / "server.py").is_file())
            self.assertTrue((destination / "python" / "python.exe").is_file())
            self.assertEqual(pathlib.Path(result["path"]), destination / "serve" / "server.py")
        leftovers = [p.name for p in pathlib.Path(engine["root"]).iterdir() if p.name.startswith(".staging")]
        self.assertEqual(leftovers, [], "staging folders must not be left in the engine folder")

    def test_incomplete_strata_server_component_is_rejected(self):
        engine = RU.install_release("strata", {"tag": "v0.2.29"}, self.asset_for(self.make_strata_tgz()), self.managed, lambda _: None)
        destination = pathlib.Path(engine["root"]) / "control"
        archive = self.make_control_zip(include_python=False)
        with self.assertRaisesRegex(ValueError, "server archive is incomplete"):
            RU.install_release("strata-control", {"tag": "v0.2.29"}, self.asset_for(archive), self.managed, lambda _: None, destination=destination)
        self.assertFalse(destination.exists())

    def test_basalt_install_lands_in_managed_folder_and_is_idempotent(self):
        archive = self.make_basalt_zip()
        result = RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        exe = pathlib.Path(result["path"])
        self.assertTrue(exe.is_file())
        self.assertEqual(exe.relative_to(self.managed).parts[:2], ("basalt", "v0.7.3"))
        root = exe.parent.parent
        self.assertTrue((root / "serve").is_dir())
        self.assertTrue((root / "requirements.txt").is_file())
        again = RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        self.assertTrue(again["alreadyInstalled"])
        self.assertEqual(again["path"], result["path"])

    def test_strata_install_keeps_exe_with_its_dlls(self):
        archive = self.make_strata_tgz()
        result = RU.install_release("strata", {"tag": "v0.2.29"}, self.asset_for(archive), self.managed, lambda _: None)
        exe = pathlib.Path(result["path"])
        self.assertEqual(exe.name, "strata-q4-lite.exe")
        self.assertTrue((exe.parent / "MSVCP140.dll").is_file())

    def test_digest_mismatch_is_rejected_and_leaves_nothing_behind(self):
        archive = self.make_basalt_zip()
        asset = self.asset_for(archive, digest="0" * 64)
        with self.assertRaisesRegex(ValueError, "SHA-256 verification failed"):
            RU.install_release("basalt", {"tag": "v0.7.3"}, asset, self.managed, lambda _: None)
        self.assertFalse((self.managed / "basalt" / "v0.7.3").exists())
        leftovers = [p for p in (self.managed / "basalt").iterdir() if p.name.startswith(".staging")] if (self.managed / "basalt").exists() else []
        self.assertEqual(leftovers, [])
        downloads = self.managed / ".downloads"
        self.assertTrue(not downloads.exists() or not any(downloads.iterdir()))

    def test_incomplete_basalt_archive_is_rejected(self):
        archive = self.make_basalt_zip(name="basalt-incomplete.zip", include_serve=False)
        with self.assertRaisesRegex(ValueError, "Basalt archive is incomplete"):
            RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        self.assertFalse((self.managed / "basalt" / "v0.7.3").exists())

    def test_path_traversal_in_archive_is_rejected_and_nothing_escapes(self):
        archive = self.make_basalt_zip(name="basalt-evil.zip", extra={"../escape.txt": b"x"})
        with self.assertRaises(ValueError):
            RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        self.assertFalse((self.managed / "escape.txt").exists())
        self.assertFalse((self.managed.parent / "escape.txt").exists())

    def test_external_installation_is_never_modified(self):
        external = self.tmp / "external" / "Basalt" / "bin"
        external.mkdir(parents=True)
        marker = external / "basalt.exe"
        marker.write_bytes(b"user's own install")
        archive = self.make_basalt_zip()
        RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        self.assertEqual(marker.read_bytes(), b"user's own install")

    def test_incomplete_managed_folder_is_not_overwritten(self):
        final = self.managed / "basalt" / "v0.7.3"
        final.mkdir(parents=True)
        (final / "notes.txt").write_text("keep me")
        archive = self.make_basalt_zip()
        with self.assertRaisesRegex(ValueError, "not overwritten"):
            RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(archive), self.managed, lambda _: None)
        self.assertEqual((final / "notes.txt").read_text(), "keep me")

    def test_release_without_any_publisher_digest_is_blocked(self):
        archive = self.make_basalt_zip()
        asset = self.asset_for(archive)
        asset.pop("digest")
        with self.assertRaisesRegex(ValueError, "automatic installation is blocked"):
            RU.install_release("basalt", {"tag": "v0.7.3", "assets": []}, asset, self.managed, lambda _: None)

    def test_names_windows_would_misread_are_rejected(self):
        for bad in ("nul", "bin/CON.txt", "lib/aux.tar.gz", "COM1", "x/lpt9.dll", "folder./file", "folder /file", "file."):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                RU._safe_name(bad)
        for fine in ("bin/basalt.exe", "console.txt", "com10/x", ".gitignore", "conf/x.py", "./bin/a b.txt"):
            with self.subTest(fine=fine):
                RU._safe_name(fine)

    def test_stale_leftovers_are_removed_and_fresh_ones_kept(self):
        old = time.time() - RU.STALE_LEFTOVER_SECONDS - 60
        stale = [self.managed / ".downloads" / "old.zip", self.managed / "basalt" / ".staging-v1-aa" / "x" / "f.bin",
                 self.managed / "strata" / "v2" / ".staging-v2-bb" / "f.bin"]
        fresh = [self.managed / ".downloads" / "new.zip", self.managed / "basalt" / ".staging-v3-cc" / "f.bin"]
        for path in stale + fresh:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        for path in (stale[0], self.managed / "basalt" / ".staging-v1-aa", self.managed / "strata" / "v2" / ".staging-v2-bb"):
            os.utime(path, (old, old))
        RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(self.make_basalt_zip()), self.managed, lambda _: None)
        self.assertFalse(stale[0].exists())
        self.assertFalse((self.managed / "basalt" / ".staging-v1-aa").exists())
        self.assertFalse((self.managed / "strata" / "v2" / ".staging-v2-bb").exists())
        self.assertTrue(all(p.exists() for p in fresh), "a young leftover may belong to a running install")

    def test_redirect_to_a_host_outside_the_allowlist_is_refused_before_connecting(self):
        handler = RU.AllowedHostRedirects()
        request = urllib.request.Request("https://github.com/o/r/releases/download/v1/a.zip")
        for refused in ("https://evil.example/a.zip", "http://github.com/a.zip", "https://github.com.evil.example/a.zip"):
            with self.subTest(refused=refused), self.assertRaisesRegex(ValueError, "unapproved host"):
                handler.redirect_request(request, None, 302, "Found", {}, refused)
        followed = handler.redirect_request(request, None, 302, "Found", {}, "https://release-assets.githubusercontent.com/a.zip")
        self.assertEqual(followed.full_url, "https://release-assets.githubusercontent.com/a.zip")

    def test_root_is_the_folder_that_holds_the_engine_even_in_a_wrapped_archive(self):
        wrapped = self.payloads / "strata-q4-lite-0.1.77-wrapped.tar.gz"
        with tarfile.open(wrapped, "w:gz") as tf:
            info = tarfile.TarInfo("strata-q4-lite-0.1.77/strata-q4-lite.exe")
            info.size = 2
            tf.addfile(info, io.BytesIO(b"MZ"))
        engine = RU.install_release("strata", {"tag": "v0.2.29"}, self.asset_for(wrapped), self.managed, lambda _: None)
        exe = pathlib.Path(engine["path"])
        self.assertEqual(pathlib.Path(engine["root"]), exe.parent)
        self.assertEqual(exe.parent.name, "strata-q4-lite-0.1.77")
        self.assertNotIn("archive", engine, "the archive is deleted after install, so its path must not be reported")
        again = RU.install_release("strata", {"tag": "v0.2.29"}, self.asset_for(wrapped), self.managed, lambda _: None)
        self.assertEqual(again["root"], engine["root"])
        basalt = RU.install_release("basalt", {"tag": "v0.7.3"}, self.asset_for(self.make_basalt_zip()), self.managed, lambda _: None)
        self.assertEqual(pathlib.Path(basalt["root"]), pathlib.Path(basalt["path"]).parent.parent)

    def test_unsafe_asset_filename_is_rejected(self):
        archive = self.make_basalt_zip()
        asset = self.asset_for(archive, name="../basalt-v0.7.3-windows-x64.zip")
        with self.assertRaisesRegex(ValueError, "unsafe filename"):
            RU.install_release("basalt", {"tag": "v0.7.3"}, asset, self.managed, lambda _: None)


if __name__ == "__main__":
    unittest.main()
