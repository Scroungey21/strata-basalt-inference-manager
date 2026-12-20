# FILE: ApiRouter.py
# WHAT: Loopback-only OpenAI-compatible router that maps stable model aliases to local backends.
# ROLE: services
# TALKS TO: nothing
# EDIT HERE: RouterHandler for what a request must look like and how it is forwarded; FORWARDED_POST_ENDPOINTS for the allowed paths
"""Loopback-only OpenAI-compatible model alias router (standard library only).

Only local programs may use it: a request must name this machine in its Host header,
must not come from a web page (no Origin header) and must be JSON. A web page cannot
send that cross-site without a preflight, and the router refuses every preflight.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import http.server
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

# The only POST endpoints that are forwarded, written as the part after /v1/.
FORWARDED_POST_ENDPOINTS = {"chat/completions", "completions", "embeddings", "messages", "responses"}
PASSTHROUGH_HEADERS = ("Cache-Control", "X-Request-Id", "OpenAI-Processing-Ms")
MAX_BODY_BYTES = 32 * 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024
CLIENT_TIMEOUT_SECONDS = 60
BACKEND_TIMEOUT_SECONDS = 600


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def has_dot_segment(path: str) -> bool:
    """True for '.', '..' and any percent-encoded dot segment, which could climb out of /v1/."""
    return any(segment in {".", ".."} or "%2e" in segment.lower() for segment in path.split("/"))


class RouterHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "LocalInferenceRouter/1.0"
    timeout = CLIENT_TIMEOUT_SECONDS  # a client that stalls mid-request must not hold a thread forever

    def log_message(self, fmt: str, *args: Any) -> None:
        self.server.router.on_log(fmt % args, "ROUTER")

    def send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def send_error_json(self, status: int, message: str) -> None:
        self.send_json(status, {"error": {"message": message}})

    def discard_rejected_body(self) -> None:
        """Read a bounded body before closing so Windows can deliver the HTTP rejection."""
        header = self.headers.get("Content-Length", "")
        if self.command == "POST" and not self.headers.get("Expect") and header.isascii() and header.isdigit():
            size = int(header)
            if 0 < size <= MAX_BODY_BYTES:
                self.rfile.read(size)

    def enabled_routes(self) -> list[dict[str, Any]]:
        return [r for r in self.server.router.routes_provider() if r.get("enabled", True) and r.get("alias")]

    def from_this_machine(self) -> bool:
        """Refuse DNS-rebinding (a foreign Host header) and web pages (any Origin header), answering 403."""
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if (self.headers.get("Host") or "").lower() not in allowed or self.headers.get("Origin") is not None:
            self.discard_rejected_body()
            self.send_error_json(403, "The router only answers local programs, not web pages")
            return False
        return True

    def do_OPTIONS(self) -> None:
        # No CORS headers on purpose: this is a loopback service for local CLI/editor clients, not a browser API.
        if self.from_this_machine():
            self.send_response(204)
            self.send_header("Allow", "GET, POST, OPTIONS")
            self.end_headers()

    def do_GET(self) -> None:
        if not self.from_this_machine():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/health", "/v1/health"):
            return self.send_json(200, {"ok": True, "service": "Local Inference Manager API Router", "routes": len(self.enabled_routes())})
        if path == "/v1/models":
            data = [{"id": r["alias"], "object": "model", "created": 0, "owned_by": "local-inference-manager",
                     "name": r.get("name", r["alias"])} for r in self.enabled_routes()]
            return self.send_json(200, {"object": "list", "data": data})
        if path.startswith("/v1/models/"):
            alias = urllib.parse.unquote(path[len("/v1/models/"):])
            route = next((r for r in self.enabled_routes() if r["alias"] == alias), None)
            if not route:
                return self.send_json(404, {"error": {"message": "Unknown model alias", "type": "invalid_request_error"}})
            return self.send_json(200, {"id": alias, "object": "model", "owned_by": "local-inference-manager", "name": route.get("name", alias)})
        return self.send_error_json(404, "Unknown router endpoint")

    def read_json_body(self) -> dict[str, Any] | None:
        """The request's JSON object, or None after the matching error was sent."""
        header = self.headers.get("Content-Length")
        if self.headers.get_content_type() != "application/json":
            self.discard_rejected_body()
            self.send_error_json(415, "Send the request as Content-Type: application/json")
            return None
        if header is None:
            self.send_error_json(411, "Content-Length is required")
            return None
        if not header.isdigit() or int(header) == 0:
            self.send_error_json(400, "Request body is missing")
            return None
        if int(header) > MAX_BODY_BYTES:
            self.send_error_json(413, "Request body exceeds the 32 MiB router limit")
            return None
        try:
            payload = json.loads(self.rfile.read(int(header)).decode("utf-8"))
        except ValueError:  # includes UnicodeDecodeError and JSONDecodeError
            self.send_error_json(400, "Request body must be valid JSON")
            return None
        if not isinstance(payload, dict):
            self.send_error_json(400, "Request JSON must be an object")
            return None
        return payload

    def do_POST(self) -> None:
        if not self.from_this_machine():
            return
        url = urllib.parse.urlsplit(self.path)
        if has_dot_segment(url.path):
            self.discard_rejected_body()
            return self.send_error_json(400, "Invalid request path")
        if not url.path.startswith("/v1/") or url.path[len("/v1/"):].strip("/") not in FORWARDED_POST_ENDPOINTS:
            self.discard_rejected_body()
            return self.send_error_json(404, "Unsupported API endpoint")
        payload = self.read_json_body()
        if payload is None:
            return
        alias = str(payload.get("model", ""))
        route = next((r for r in self.enabled_routes() if r["alias"] == alias), None)
        if not route:
            return self.send_error_json(404, f"No enabled route for model '{alias}'. Query GET /v1/models for available aliases.")
        base, target_model = str(route.get("baseUrl", "")).rstrip("/"), str(route.get("targetModel", ""))
        if not base or not target_model:
            return self.send_error_json(503, "Route configuration is incomplete")
        payload["model"] = target_model
        target_url = base + url.path[len("/v1"):] + ("?" + url.query if url.query else "")
        headers = {"Content-Type": "application/json", "Accept": self.headers.get("Accept", "application/json")}
        if route.get("apiKey"):
            headers["Authorization"] = "Bearer " + str(route["apiKey"])
        request = urllib.request.Request(target_url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        self.forward(request, alias)

    def forward(self, request: urllib.request.Request, alias: str) -> None:
        try:
            upstream = urllib.request.urlopen(request, timeout=BACKEND_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            upstream = exc  # an error answer is a response too: relay its status and body as they came
        except Exception as exc:
            self.server.router.on_log(f"Router request for {alias} failed: {exc}", "WARN")
            return self.send_json(502, {"error": {"message": f"Backend unavailable for '{alias}': {exc}", "type": "upstream_error"}})
        with upstream:
            self.relay(upstream, alias)

    def relay(self, upstream: Any, alias: str) -> None:
        """Pass the backend's answer on piece by piece, so streamed tokens reach the client as they are made."""
        router = self.server.router
        try:
            self.send_response(upstream.status)
            self.send_header("Content-Type", upstream.headers.get("Content-Type", "application/json"))
            for name in PASSTHROUGH_HEADERS:
                if upstream.headers.get(name):
                    self.send_header(name, upstream.headers[name])
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while chunk := upstream.read1(STREAM_CHUNK_BYTES):  # read1 returns what has arrived; read(n) would wait for n bytes
                self.wfile.write(chunk)
                self.wfile.flush()
        except ConnectionError:
            router.on_log(f"Client closed the connection while '{alias}' was answering", "INFO")
        except Exception as exc:
            # The status line is already out: a second one would corrupt the answer, so only log.
            router.on_log(f"Backend stream for '{alias}' ended early: {exc}", "WARN")


class RouterServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows SO_REUSEADDR lets a second process share a busy port
    daemon_threads = True
    block_on_close = False

    def __init__(self, address: tuple[str, int], router: "LocalApiRouter"):
        self.router = router
        super().__init__(address, RouterHandler)


class LocalApiRouter:
    def __init__(self, routes: Callable[[], list[dict[str, Any]]], on_log: Callable[[str, str], None]):
        self.routes_provider = routes
        self.on_log = on_log
        self.server: RouterServer | None = None
        self.thread: threading.Thread | None = None
        self.port = 0
        self.lock = threading.RLock()

    def start(self, port: int) -> dict[str, Any]:
        with self.lock:
            if self.server:
                if self.port == int(port):
                    return self.status()
                raise RuntimeError("API Router is already running on another port. Stop it before changing ports.")
            try:
                server = RouterServer(("127.0.0.1", int(port)), self)
            except OSError as exc:
                raise RuntimeError(f"The API Router could not listen on 127.0.0.1:{int(port)}: {exc}. Another program may already use this port.") from exc
            self.server = server
            self.port = server.server_address[1]
            self.thread = threading.Thread(target=server.serve_forever, name="LocalApiRouter", daemon=True)
            self.thread.start()
            self.on_log(f"Local API Router listening on http://127.0.0.1:{self.port}/v1", "INFO")
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self.lock:
            server = self.server
            if not server:
                return self.status()
            self.server = None
            self.port = 0
            server.shutdown()
            server.server_close()
            if self.thread and self.thread.is_alive():
                self.thread.join(timeout=3)
            self.thread = None
            self.on_log("Local API Router stopped", "INFO")
            return self.status()

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {"running": bool(self.server), "port": self.port, "host": "127.0.0.1",
                    "baseUrl": f"http://127.0.0.1:{self.port}/v1" if self.server else "",
                    "healthUrl": f"http://127.0.0.1:{self.port}/health" if self.server else ""}


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
