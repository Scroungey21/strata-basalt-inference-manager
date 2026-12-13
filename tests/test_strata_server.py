# FILE: tests/test_strata_server.py
# WHAT: Proves the Strata adapter finds the server component, maps profiles to flags and never leaks the user's keys.
# ROLE: tests
# TALKS TO: StrataServer.py
"""Pure parts of StrataServer: no Strata install, GPU or model needed."""
import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import StrataServer as SS  # noqa: E402


def touch(path: pathlib.Path, text: str = "") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_control(folder: pathlib.Path) -> pathlib.Path:
    touch(folder / "python" / "python.exe")
    touch(folder / "serve" / "server.py")
    return folder


class StrataServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="lm-ss-"))

    def test_managed_engine_uses_its_sibling_control_folder(self):
        engine = touch(self.tmp / "managed" / "strata" / "v0.2.29" / "strata-q4-lite.exe")
        make_control(engine.parent / "control")
        self.assertEqual(pathlib.Path(SS.find_control(str(engine))["root"]), (engine.parent / "control").resolve())

    def test_installed_engine_uses_the_active_control_component(self):
        components = self.tmp / "Strata" / "components"
        engine = touch(components / "shapes" / "q4_lite" / "engine" / "0.1.77-windows" / "strata-q4-lite.exe")
        make_control(components / "control" / "0.1.70")
        make_control(components / "control" / "0.1.78")
        touch(components / "control" / "active.json", json.dumps({"version": "0.1.70", "folder": "0.1.70"}))
        self.assertEqual(SS.find_control(str(engine))["version"], "0.1.70", "active.json wins over the newest folder")
        (components / "control" / "active.json").unlink()
        self.assertEqual(SS.find_control(str(engine))["version"], "0.1.78", "without active.json the newest is used")

    def test_bare_engine_has_no_control(self):
        self.assertIsNone(SS.find_control(str(touch(self.tmp / "loose" / "strata-q4-lite.exe"))))

    def test_users_strata_keys_are_not_inherited(self):
        os.environ.update({"STRATA_API_KEY": "secret", "STRATA_TELEMETRY_KEY": "secret", "STRATA_URL": "http://x"})
        try:
            env = SS.child_environment()
        finally:
            for name in ("STRATA_API_KEY", "STRATA_TELEMETRY_KEY", "STRATA_URL"):
                os.environ.pop(name, None)
        for name in ("STRATA_API_KEY", "STRATA_TELEMETRY_KEY", "STRATA_URL", "PYTHONHOME", "PYTHONPATH"):
            self.assertNotIn(name, env)
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_profile_maps_to_engine_flags_and_mtp_is_auto(self):
        model = touch(self.tmp / "m" / "Qwen4-Balanced.strata")
        ple = touch(self.tmp / "m" / "PLE.gguf")
        mtp = touch(self.tmp / "m" / "MTP.strata")
        profile = {"Model": str(model), "Ple": str(ple), "Vision": str(self.tmp / "missing.strata"), "Kv": "int8", "Mtp": str(mtp), "Spec": 2}
        args = SS.engine_arguments(profile, 32768)
        self.assertEqual(args, ["--model", str(model), "--max-ctx", "32768", "--ple-gguf", str(ple), "--kv", "int8"])
        self.assertNotIn("--mtp", args, "forcing --mtp made the engine pin RAM it did not have")
        self.assertEqual(SS.mtp_settings(profile), {"qwen4_mtp": str(mtp), "qwen4_mtp_mode": "auto", "qwen4_mtp_spec": 2})
        self.assertNotIn("--kv", SS.engine_arguments({**profile, "Kv": "bogus"}, 4096))

    def test_ready_tokenizer_is_used_in_place_and_command_writes_only_manager_files(self):
        model = touch(self.tmp / "models" / "Qwen4-Balanced.strata")
        touch(model.parent / "tokenizer" / "vocab.json", "{}")
        touch(model.parent / "tokenizer" / "merges.txt")
        engine = touch(self.tmp / "managed" / "v1" / "strata-q4-lite.exe")
        make_control(engine.parent / "control")
        before = sorted(p.name for p in model.parent.rglob("*"))
        built = SS.build_command(str(engine), {"Id": "p1", "Name": "Qwen4", "Model": str(model)}, 8081, 8192,
                                 self.tmp / "configs", self.tmp / "tokenizers", self.tmp / "engine.log")
        self.assertEqual(sorted(p.name for p in model.parent.rglob("*")), before, "nothing is written beside the model")
        config = json.loads(pathlib.Path(built["configPath"]).read_text(encoding="utf-8"))
        self.assertEqual(config["tokenizer"], str(model.parent / "tokenizer"))
        self.assertIn("--no-api-key", built["args"])
        self.assertEqual(built["args"][built["args"].index("--port") + 1], "8081")
        self.assertEqual(built["args"][built["args"].index("--host") + 1], "127.0.0.1")

    def test_non_qwen_model_without_prepared_tokenizer_is_refused_clearly(self):
        model = touch(self.tmp / "other" / "Ling-Air.strata")
        touch(model.parent / "tokenizer" / "tokenizer.json", "{}")
        control = make_control(self.tmp / "control")
        with self.assertRaisesRegex(ValueError, "Qwen-family"):
            SS.prepare_tokenizer(str(model), SS._control_in(control), self.tmp / "cache")


    def test_active_json_that_is_not_an_object_falls_back_to_the_newest_control(self):
        components = self.tmp / "Strata" / "components"
        engine = touch(components / "shapes" / "engine" / "strata-q4-lite.exe")
        make_control(components / "control" / "0.1.78")
        for text in ("[]", '"0.1.70"', "7", "null", "{not json"):
            touch(components / "control" / "active.json", text)
            self.assertEqual(SS.find_control(str(engine))["version"], "0.1.78", text)

    def test_a_non_numeric_spec_means_no_speculation_instead_of_an_error(self):
        mtp = touch(self.tmp / "m" / "MTP.strata")
        for spec in ("fast", "2.5x", [], {}):
            self.assertEqual(SS.mtp_settings({"Mtp": str(mtp), "Spec": spec}), {"qwen4_mtp": str(mtp), "qwen4_mtp_mode": "auto"})

    def test_profile_ids_that_clean_to_the_same_text_get_their_own_files(self):
        model = touch(self.tmp / "models" / "Qwen4-Balanced.strata")
        touch(model.parent / "tokenizer" / "vocab.json", "{}")
        touch(model.parent / "tokenizer" / "merges.txt")
        engine = touch(self.tmp / "managed" / "v1" / "strata-q4-lite.exe")
        make_control(engine.parent / "control")
        paths = [SS.build_command(str(engine), {"Id": profile_id, "Model": str(model)}, 8081, 8192,
                                  self.tmp / "configs", self.tmp / "tokenizers", self.tmp / "engine.log")
                 for profile_id in ("a b", "a/b", "a-b")]
        self.assertEqual(len({built["configPath"] for built in paths}), 3)
        self.assertEqual(len({built["readyFile"] for built in paths}), 3)

    def fake_control(self, mode: str) -> dict:
        """Strata's converter is replaced by a small module that writes vocab.json (and merges.txt when mode is 'complete')."""
        tools = self.tmp / "control" / "tools"
        touch(tools / "mode.txt", mode)
        touch(tools / "strata_tokenizer.py",
              "import pathlib\n"
              "MODE = pathlib.Path(__file__).with_name('mode.txt').read_text().strip()\n"
              "def extract_hf(src, out, pre):\n"
              "    folder = pathlib.Path(out) / 'tokenizer'\n"
              "    folder.mkdir(parents=True)\n"
              "    (folder / 'vocab.json').write_text('{}')\n"
              "    if MODE == 'complete':\n"
              "        (folder / 'merges.txt').write_text('')\n"
              "    return {'vocab_size': 1, 'n_merges': 0}\n")
        return {"python": sys.executable, "tools": str(tools), "root": str(self.tmp / "control")}

    def test_tokenizer_cache_appears_only_when_complete_and_leaves_no_temporary_folder(self):
        model = touch(self.tmp / "m" / "Qwen4-Balanced.strata")
        touch(model.parent / "tokenizer" / "tokenizer.json", "{}")
        cache = self.tmp / "cache"
        with self.assertRaisesRegex(RuntimeError, "conversion failed"):
            SS.prepare_tokenizer(str(model), self.fake_control("vocab-only"), cache)
        self.assertEqual(list(cache.iterdir()), [], "a failed conversion must leave neither a cache nor a temp folder")
        ready = SS.prepare_tokenizer(str(model), self.fake_control("complete"), cache)
        self.assertTrue((pathlib.Path(ready) / "vocab.json").is_file() and (pathlib.Path(ready) / "merges.txt").is_file())
        self.assertEqual([p.name for p in cache.iterdir()], [pathlib.Path(ready).parent.name])

    def test_a_cache_with_only_vocab_json_is_converted_again(self):
        model = touch(self.tmp / "m" / "Qwen4-Balanced.strata")
        touch(model.parent / "tokenizer" / "tokenizer.json", "{}")
        cache = self.tmp / "cache"
        key = SS.hashlib.sha256(b"{}").hexdigest()[:16]
        touch(cache / key / "tokenizer" / "vocab.json", "{}")
        ready = pathlib.Path(SS.prepare_tokenizer(str(model), self.fake_control("complete"), cache))
        self.assertTrue((ready / "merges.txt").is_file())


if __name__ == "__main__":
    unittest.main()
