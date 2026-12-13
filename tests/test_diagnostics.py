# FILE: tests/test_diagnostics.py
# WHAT: Proves diagnostic reports redact tokens, keys, secrets and personal paths.
# ROLE: tests
# TALKS TO: DiagnosticsReport.py
"""Redaction rules for shareable diagnostic reports."""
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from DiagnosticsReport import build_report, redact_text  # noqa: E402

HOME = [("/home/alice", "%USERPROFILE%"), ("C:\\Users\\alice", "%USERPROFILE%")]
SECRETS = [
    "hf_AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "ghp_AbCdEfGhIjKlMnOpQrStUvWx0123456789",
    "sk-proj-ABCDEFGHIJKLMNOP1234567890",
    "supersecretvalue",
]


class RedactionTests(unittest.TestCase):
    def test_token_shapes_are_redacted_in_free_text(self):
        text = f"token {SECRETS[0]} gh {SECRETS[1]} key {SECRETS[2]} Authorization: Bearer abc.def.ghi"
        out = redact_text(text, HOME)
        for secret in SECRETS[:3]:
            self.assertNotIn(secret, out)
        self.assertNotIn("abc.def.ghi", out)

    def test_assignments_and_sensitive_keys_are_redacted(self):
        out = redact_text("api_key=supersecretvalue password: hunter2", HOME)
        self.assertNotIn("supersecretvalue", out)
        self.assertNotIn("hunter2", out)
        report = build_report({"name": "x"}, {"creds": {"apiKey": "sk-live-1234567890abcdef",
                                                        "hfTokenConfigured": True,
                                                        "routeName": "local"}}, [], HOME)
        creds = report["sections"]["creds"]
        self.assertEqual(creds["apiKey"], "[REDACTED]")
        self.assertIs(creds["hfTokenConfigured"], True, "boolean status flags are not secrets")
        self.assertEqual(creds["routeName"], "local")

    def test_user_profile_paths_are_replaced(self):
        out = redact_text(r"C:\Users\alice\AppData\Local\Strata\engine.exe and /home/alice/models/x.strata", HOME)
        self.assertNotIn("alice", out)
        self.assertIn("%USERPROFILE%", out)

    def test_nested_structures_and_logs_are_scrubbed_and_serializable(self):
        sections = {"profiles": [{"Name": "p", "Model": "/home/alice/m.strata", "Args": [SECRETS[0]]}]}
        report = build_report({"root": "/home/alice/app"}, sections,
                              [f"[INFO] started with token={SECRETS[3]}", f"opened {SECRETS[2]}"], HOME)
        blob = json.dumps(report)
        for secret in SECRETS:
            self.assertNotIn(secret, blob)
        self.assertNotIn("/home/alice", blob)
        self.assertIn("notice", report)


class HardenedRedactionTests(unittest.TestCase):
    def test_quoted_and_json_forms_are_redacted(self):
        for text in ('api_key="two words here"', "password='p w d'", '{"token": "abc123def456"}', '{"hf_token":"abc123def456"}',
                     "Authorization: Basic dXNlcjpwYXNz", "secret = abc123def456", "'apiKey': 'abc123def456'"):
            out = redact_text(text, HOME)
            for leaked in ("two words", "p w d", "abc123def456", "dXNlcjpwYXNz"):
                self.assertNotIn(leaked, out, text)
            self.assertIn("[REDACTED]", out, text)

    def test_space_separated_command_line_secrets_are_redacted(self):
        out = redact_text("engine.exe --api-key abc123 --hf-token tok456 --token t789 --password 'my pass' --port 8080 --token=eq000", HOME)
        for leaked in ("abc123", "tok456", "t789", "my pass", "eq000"):
            self.assertNotIn(leaked, out)
        self.assertIn("--port 8080", out, "ordinary flags stay readable")
        report = build_report({}, {"command": ["engine.exe", "--api-key", "abc123", "--model", "m.strata", "--token", "t789"]}, [], HOME)
        self.assertEqual(report["sections"]["command"], ["engine.exe", "--api-key", "[REDACTED]", "--model", "m.strata", "--token", "[REDACTED]"])

    def test_fine_grained_github_tokens_are_redacted(self):
        token = "github_pat_11ABCDEFG0abcdefghij_KLMNOPQRSTUVWXYZ0123456789"
        self.assertNotIn("11ABCDEFG0", redact_text(f"clone https://x:{token}@github.com/o/r", HOME))

    def test_any_non_empty_value_under_a_sensitive_key_is_hidden_whatever_its_type(self):
        report = build_report({}, {"auth": {"password": ["a", "b"], "apiKey": {"value": "k"}, "sessionId": 12345, "cookie": "",
                                            "tokenSet": False, "secret": None, "note": "ok"}}, [], HOME)
        auth = report["sections"]["auth"]
        self.assertEqual((auth["password"], auth["apiKey"], auth["sessionId"]), ("[REDACTED]",) * 3)
        self.assertEqual((auth["cookie"], auth["tokenSet"], auth["secret"], auth["note"]), ("", False, None, "ok"))

    def test_dictionary_keys_are_scrubbed_too(self):
        report = build_report({}, {"files": {"C:\\Users\\alice\\models\\a.strata": 1, "hf_AbCdEfGhIjKlMnOpQrStUvWxYz012345": 2}}, [], HOME)
        blob = json.dumps(report)
        self.assertNotIn("alice", blob)
        self.assertNotIn("hf_AbCdEf", blob)

    def test_home_folder_matches_any_case_slash_and_json_escaping(self):
        for text in (r"C:\Users\ALICE\x", "c:/users/alice/x", r"C:\\Users\\alice\\x", r"C:\Users/alice\x", "C:/Users//alice/x"):
            out = redact_text(text, HOME)
            self.assertNotIn("alice", out.lower(), text)
            self.assertTrue(out.startswith("%USERPROFILE%"), out)
        self.assertEqual(redact_text(r"C:\Users\alice2\x", HOME), r"%USERPROFILE%\x", "the catch-all hides other users' names too")
        self.assertEqual(redact_text(json.dumps({"p": "C:\\Users\\alice\\x"}), HOME), '{"p": "%USERPROFILE%\\\\x"}')

    def test_other_users_and_drives_are_hidden_by_the_catch_all(self):
        for text in (r"D:\Users\bob\models", "E:/Users/carol/x", r"C:\Users\Dave Smith\x"):
            out = redact_text(text, [])
            for name in ("bob", "carol", "Dave"):
                self.assertNotIn(name, out)

    def test_each_home_folder_gets_its_own_placeholder(self):
        homes = [(r"C:\Users\alice\AppData\Local", "%LOCALAPPDATA%"), (r"C:\Users\alice", "%USERPROFILE%")]
        self.assertEqual(redact_text(r"c:\users\ALICE\appdata\local\lm\x and C:\Users\alice\Desktop", homes),
                         r"%LOCALAPPDATA%\lm\x and %USERPROFILE%\Desktop")


if __name__ == "__main__":
    unittest.main()
