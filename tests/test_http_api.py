# FILE: tests/test_http_api.py
# WHAT: Proves the real HTTP handler: token, Host check, body limits, error mapping and refused paths.
# ROLE: tests
# TALKS TO: StrataManager.py, ApiRoutes.py, FileDialogs.py
"""Starts the real LocalHttpServer on an ephemeral port against a throwaway LOCALAPPDATA."""
# ===== 1. SETUP: imports, settings, connections, tools =====
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

_SANDBOX = pathlib.Path(tempfile.mkdtemp(prefix="lm-http-"))
os.environ["LOCALAPPDATA"] = str(_SANDBOX / "local")
os.environ["LIM_AUTO_PREPARE"] = "0"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import ApiRoutes  # noqa: E402
import FileDialogs  # noqa: E402
import StrataManager as SM  # noqa: E402

TOKEN = "ab" * 32


def raise_error(error: Exception):
    def route(args):
        raise error
    return route


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

class HandlerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manager = SM.StrataManager(SM.APP_ROOT)
        routes = ApiRoutes.build_routes(cls.manager, FileDialogs)
        routes["GET /api/test/bad-request"] = raise_error(ValueError("bad input"))
        routes["GET /api/test/missing"] = raise_error(LookupError("no such id"))
        routes["GET /api/test/bug"] = raise_error(KeyError("secret-internal-key"))
        cls.httpd = SM.LocalHttpServer(("127.0.0.1", 0), cls.manager, TOKEN, routes)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = {"X-Strata-Token": TOKEN, **(headers or {})}
        if host:
            sent["Host"] = host
        raw = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        conn.request(method, path, body=raw, headers=sent)  # an explicit Host header replaces the automatic one
        response = conn.getresponse()
        text = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, response, text

    def test_page_needs_the_token(self):
        self.assertEqual(self.call("GET", "/?token=wrong")[0], 403)
        self.assertEqual(self.call("GET", "/")[0], 403)
        status, response, _ = self.call("GET", f"/?token={TOKEN}")
        self.assertEqual(status, 200)
        self.assertTrue(response.getheader("Server").startswith("LocalInferenceManager"))
        self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")

    def test_api_refuses_a_missing_or_wrong_token(self):
        self.assertEqual(self.call("GET", "/api/state", headers={"X-Strata-Token": "nope"})[0], 403)
        self.assertEqual(self.call("POST", "/api/launch", body={}, headers={"X-Strata-Token": ""})[0], 403)

    def test_api_refuses_a_foreign_host_header(self):
        self.assertEqual(self.call("GET", "/api/state", host="attacker.example:80")[0], 403)
        self.assertEqual(self.call("GET", "/api/state", host=f"localhost:{self.port}")[0], 200)

    def test_state_is_returned_with_the_token(self):
        status, _, text = self.call("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("runtimes", json.loads(text))

    def test_bad_bodies_are_rejected_before_any_route_runs(self):
        self.assertEqual(self.call("POST", "/api/profiles/save", body=b"{not json")[0], 400)
        self.assertEqual(self.call("POST", "/api/profiles/save", body=b"[1, 2]")[0], 400)
        self.assertEqual(self.call("POST", "/api/profiles/save", headers={"Content-Length": "9999999"})[0], 413)

    def test_errors_map_to_400_404_and_500_without_leaking_internals(self):
        self.assertEqual(self.call("GET", "/api/test/bad-request")[0], 400)
        self.assertEqual(self.call("GET", "/api/test/missing")[0], 404)
        status, _, text = self.call("GET", "/api/test/bug")
        self.assertEqual(status, 500)
        self.assertNotIn("secret-internal-key", text)
        self.assertEqual(self.call("GET", "/api/does-not-exist")[0], 404)

    def test_retired_routes_are_gone(self):
        for path in ("/api/app/open-url", "/api/updates/stage", "/api/engine/select"):
            self.assertEqual(self.call("POST", path, body={})[0], 404, path)

    def test_open_folder_refuses_files_and_unknown_folders(self):
        outside = pathlib.Path(tempfile.mkdtemp(prefix="lm-outside-"))
        program = outside / "tool.exe"
        program.write_text("x")
        self.assertEqual(self.call("POST", "/api/app/open-folder", body={"path": str(program)})[0], 400)
        self.assertEqual(self.call("POST", "/api/app/open-folder", body={"path": str(outside)})[0], 400)

    def test_runtime_add_refuses_a_file_that_is_not_an_engine(self):
        stray = _SANDBOX / "notepad.exe"
        stray.write_text("x")
        status, _, text = self.call("POST", "/api/runtimes/add", body={"path": str(stray), "kind": "basalt"})
        self.assertEqual(status, 400)
        self.assertIn("engine executable", text)

    def test_the_token_never_reaches_the_log(self):
        self.call("GET", f"/?token={TOKEN}")
        self.call("GET", f"/?token={TOKEN}x", headers={"X-Strata-Token": "bad"})
        log = (self.manager.root / "manager.log")
        self.assertNotIn(TOKEN, log.read_text(encoding="utf-8", errors="replace") if log.exists() else "")


# ===== 3. RUN: what executes when this file is used =====
if __name__ == "__main__":
    unittest.main()
