# FILE: tests/test_api_router.py
# WHAT: Proves the API router streams, refuses web pages and foreign hosts, validates requests and reports a busy port.
# ROLE: tests
# TALKS TO: ApiRouter.py
"""A local fake backend stands in for the engine; real sockets are used so streaming and disconnects are real."""
import http.client
import http.server
import json
import pathlib
import socket
import struct
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ApiRouter as AR  # noqa: E402


class Backend(http.server.BaseHTTPRequestHandler):
    mode = "json"
    paths: list[str] = []
    models: list[str] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Backend.paths.append(self.path)
        Backend.models.append(body["model"])
        getattr(self, "answer_" + Backend.mode)()

    def start_answer(self, status=200, content_type="text/event-stream", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def answer_json(self):
        self.start_answer(200, "application/json")
        self.wfile.write(b'{"ok": true}')

    def answer_error(self):
        self.start_answer(429, "application/json")
        self.wfile.write(b'{"error": "slow down"}')

    def answer_sse(self):
        self.start_answer()
        self.wfile.write(b"data: one\n\n")
        self.wfile.flush()
        time.sleep(0.5)
        self.wfile.write(b"data: two\n\n")

    def answer_long(self):
        self.start_answer()
        try:
            for _ in range(40):
                self.wfile.write(b"data: tick\n\n")
                self.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass  # the router hung up, as it should when its client left

    def answer_broken(self):
        # Valid first chunk, then a chunk size that is not a number: the router's read fails after its headers went out.
        self.start_answer(extra=[("Transfer-Encoding", "chunked")])
        self.wfile.write(b"5\r\nhello\r\n")
        self.wfile.flush()
        self.wfile.write(b"ZZZ\r\n")
        self.wfile.flush()


class RouterTests(unittest.TestCase):
    def setUp(self):
        Backend.mode, Backend.paths, Backend.models = "json", [], []
        backend = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        self.addCleanup(backend.server_close)
        self.addCleanup(backend.shutdown)
        self.routes = [{"id": "r1", "alias": "qwen", "name": "Qwen", "baseUrl": f"http://127.0.0.1:{backend.server_address[1]}/v1",
                        "targetModel": "real-model", "enabled": True}]
        self.logs: list[tuple[str, str]] = []
        self.router = AR.LocalApiRouter(lambda: self.routes, lambda message, level: self.logs.append((level, message)))
        self.port = self.router.start(0)["port"]
        self.addCleanup(self.router.stop)

    def call(self, method, path, payload=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        sent = {"Content-Type": "application/json"} if method == "POST" else {}
        sent.update(headers or {})
        connection.request(method, path, body=json.dumps(payload or {"model": "qwen"}) if method == "POST" else None, headers=sent)
        response = connection.getresponse()
        return response.status, response.read()

    def raw(self, request_text: str) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=15) as sock:
            sock.sendall(request_text.encode())
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
        return data

    def test_streamed_chunks_reach_the_client_as_they_are_produced(self):
        Backend.mode = "sse"
        started = time.monotonic()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request("POST", "/v1/chat/completions", body=json.dumps({"model": "qwen", "stream": True}), headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        first = response.read1(65536)
        first_at = time.monotonic() - started
        rest = response.read()
        self.assertEqual(first, b"data: one\n\n")
        self.assertEqual(rest, b"data: two\n\n")
        self.assertLess(first_at, 0.35, "the first chunk must not wait for the second (0.5 s later) or for 64 KiB")
        self.assertGreater(time.monotonic() - started, 0.45)

    def test_backend_error_status_and_body_are_relayed(self):
        Backend.mode = "error"
        self.assertEqual(self.call("POST", "/v1/chat/completions"), (429, b'{"error": "slow down"}'))

    def test_every_listed_endpoint_is_forwarded_with_its_query_and_the_real_model_name(self):
        for endpoint in sorted(AR.FORWARDED_POST_ENDPOINTS):
            self.assertEqual(self.call("POST", f"/v1/{endpoint}?api-version=2024-01&x=1")[0], 200, endpoint)
        self.assertEqual(Backend.paths[0], "/v1/chat/completions?api-version=2024-01&x=1")
        self.assertEqual(set(Backend.models), {"real-model"})

    def test_foreign_host_and_any_origin_are_refused(self):
        for method in ("GET", "POST", "OPTIONS"):
            path = "/health" if method == "GET" else "/v1/chat/completions"
            self.assertEqual(self.call(method, path, headers={"Host": "evil.example"})[0], 403, method + " with a foreign Host")
            self.assertEqual(self.call(method, path, headers={"Origin": "http://evil.example"})[0], 403, method + " with an Origin")
        self.assertEqual(self.call("GET", "/health", headers={"Host": f"localhost:{self.port}"})[0], 200)
        self.assertEqual(self.call("GET", "/health", headers={"Host": f"127.0.0.1:{self.port + 1}"})[0], 403)
        self.assertEqual(Backend.paths, [], "a refused request must never reach the backend")

    def test_post_must_be_json(self):
        self.assertEqual(self.call("POST", "/v1/chat/completions", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.call("POST", "/v1/chat/completions", headers={"Content-Type": "application/x-www-form-urlencoded"})[0], 415)
        self.assertEqual(self.call("POST", "/v1/chat/completions", headers={"Content-Type": "application/json; charset=utf-8"})[0], 200)

    def test_missing_empty_and_oversized_bodies_get_their_own_status(self):
        head = f"POST /v1/chat/completions HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
        self.assertIn(b" 411 ", self.raw(head + "\r\n").split(b"\r\n")[0])
        self.assertIn(b" 400 ", self.raw(head + "Content-Length: 0\r\n\r\n").split(b"\r\n")[0])
        self.assertIn(b" 413 ", self.raw(head + "Content-Length: 40000000\r\n\r\n").split(b"\r\n")[0])
        self.assertIn(b" 400 ", self.raw(head + "Content-Length: 5\r\n\r\nnot j").split(b"\r\n")[0])

    def test_dot_segments_and_unlisted_endpoints_are_refused(self):
        for path in ("/v1/chat/../completions", "/v1/chat/%2e%2e/completions", "/v1/chat/%2E./completions", "/v1/./chat/completions"):
            self.assertEqual(self.call("POST", path)[0], 400, path)
        for path in ("/v1/files", "/v1/models", "/v1/chat/completions/extra", "/other"):
            self.assertEqual(self.call("POST", path)[0], 404, path)
        self.assertEqual(Backend.paths, [])

    def test_model_list_skips_routes_without_an_alias(self):
        self.routes.insert(0, {"id": "broken", "baseUrl": "http://127.0.0.1:1/v1", "targetModel": "x", "enabled": True})
        status, body = self.call("GET", "/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in json.loads(body)["data"]], ["qwen"])

    def test_a_stream_that_breaks_after_its_headers_never_gets_a_second_status_line(self):
        Backend.mode = "broken"
        head = f"POST /v1/chat/completions HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\nContent-Length: 17\r\n\r\n"
        data = self.raw(head + '{"model": "qwen"}')
        self.assertEqual(data.count(b"HTTP/1."), 1, data)
        self.assertNotIn(b"upstream_error", data)
        self.assertIn(b"hello", data)
        self.assertTrue(any(level == "WARN" and "ended early" in message for level, message in self.logs), self.logs)

    def test_a_client_that_leaves_mid_stream_is_not_a_warning(self):
        Backend.mode = "long"
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=15)
        body = json.dumps({"model": "qwen"})
        sock.sendall((f"POST /v1/chat/completions HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
        sock.recv(65536)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # leave with a reset, as a crashed client does
        sock.close()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not any("Client closed" in message for _, message in self.logs):
            time.sleep(0.1)
        self.assertTrue(any(level == "INFO" and "Client closed" in message for level, message in self.logs), self.logs)
        self.assertFalse([entry for entry in self.logs if entry[0] == "WARN"], "a normal disconnect is not a warning")

    def test_a_busy_port_is_reported_to_the_caller(self):
        holder = socket.socket()  # like any stock http.server: SO_REUSEADDR set, which on Windows lets a second listener share the port
        self.addCleanup(holder.close)
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        other = AR.LocalApiRouter(lambda: [], lambda message, level: None)
        with self.assertRaisesRegex(RuntimeError, "could not listen"):
            other.start(holder.getsockname()[1])
        self.assertFalse(other.status()["running"])

    def test_a_client_that_stalls_before_finishing_its_request_is_dropped(self):
        with mock.patch.object(AR.RouterHandler, "timeout", 1):
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
                sock.sendall(b"POST /v1/chat/completions HTTP/1.0\r\nHost:")  # then silence
                started = time.monotonic()
                self.assertEqual(sock.recv(1024), b"", "the router closes a stalled connection")
                self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
