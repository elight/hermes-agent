"""Shared fixtures: a controllable mock upstream and a real-daemon harness.

The mock upstream speaks the leg-1 (ADR-289) conditional GET contract:
``GET /v1/models`` with ``If-None-Match`` matching the current strong ETag
returns a bodyless 304 carrying ``ETag`` + ``X-Model-List-Last-Updated`` +
``Cache-Control: no-cache``; a mismatch or absent header returns 200 with the
body bytes verbatim. Tests flip ``set_body`` / ``set_failing`` between
requests to drive change and outage scenarios.
"""

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modeld.daemon import ModeldDaemon

OK_BODY_A = json.dumps(
    {
        "object": "list",
        "data": [
            {
                "id": "alpha-model",
                "object": "model",
                "created": 1796000000,
                "owned_by": "mock",
            }
        ],
    }
).encode("utf-8")

OK_BODY_B = json.dumps(
    {
        "object": "list",
        "data": [
            {
                "id": "alpha-model",
                "object": "model",
                "created": 1796000000,
                "owned_by": "mock",
            },
            {
                "id": "beta-model",
                "object": "model",
                "created": 1796000001,
                "owned_by": "mock",
            },
        ],
    }
).encode("utf-8")

MOCK_UPSTREAM_ETAG = '"mock-upstream-etag"'
MOCK_LAST_UPDATED = "2026-12-07T09:54:02Z"


class MockUpstream:
    """In-process mock of a gpud-style conditional /v1/models endpoint."""

    def __init__(self, body=OK_BODY_A):
        self.requests = 0  # every GET seen, including failures
        self.conditionals = 0  # requests that carried If-None-Match (304 or 200)
        self.hits = 0  # requests that returned a body (200)
        self.last_if_none_match = None
        self._lock = threading.Lock()
        self._body = body
        self._failing = False
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self):
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def set_body(self, body):
        with self._lock:
            self._body = body

    def set_failing(self, failing):
        with self._lock:
            self._failing = bool(failing)

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    def _make_handler(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                inm = self.headers.get("If-None-Match")
                mock.requests += 1
                with mock._lock:
                    failing = mock._failing
                    body = mock._body
                mock.last_if_none_match = inm
                if failing:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if inm is not None:
                    mock.conditionals += 1
                    if inm.strip() == MOCK_UPSTREAM_ETAG:
                        self.send_response(304)
                        self.send_header("ETag", MOCK_UPSTREAM_ETAG)
                        self.send_header("X-Model-List-Last-Updated", MOCK_LAST_UPDATED)
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        return
                mock.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", MOCK_UPSTREAM_ETAG)
                self.send_header("X-Model-List-Last-Updated", MOCK_LAST_UPDATED)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        return Handler


class DaemonHandle:
    """A real ModeldDaemon on an ephemeral loopback port + HTTP helpers."""

    def __init__(self, upstreams, **kwargs):
        kwargs.setdefault("poll_interval", 0.05)
        kwargs.setdefault("max_backoff", 1.0)
        self.daemon = ModeldDaemon(upstreams, host="127.0.0.1", port=0, **kwargs)
        self.daemon.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.daemon.port}"

    def request(self, path, headers=None):
        req = urllib.request.Request(self.base + path)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            return exc.code, dict(exc.headers), body

    def get_json(self, path, headers=None):
        status, headers_out, body = self.request(path, headers)
        return status, headers_out, json.loads(body.decode("utf-8"))

    def await_row(self, slug, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self.daemon.store.get(slug)
            if row is not None and predicate(row):
                return row
            time.sleep(0.02)
        raise AssertionError(
            f"predicate never satisfied for {slug!r} within {timeout}s"
        )

    def await_ready(self, slug, timeout=5.0):
        return self.await_row(slug, lambda row: row.body is not None, timeout)

    def stop(self):
        self.daemon.stop()


class BlockingAdapter:
    """Adapter whose poll blocks forever — parks a row in the cold state."""

    def __init__(self, slug, base_url):
        self.slug = slug
        self.base_url = base_url
        self._gate = threading.Event()

    def conditional_refresh(self, row):
        self._gate.wait()  # released only by release()
        raise AssertionError("unreachable while gated")

    def release(self):
        self._gate.set()


@pytest.fixture()
def mock_upstream():
    upstream = MockUpstream()
    yield upstream
    upstream.stop()


@pytest.fixture()
def daemon_factory():
    handles = []

    def build(upstreams, **kwargs):
        handle = DaemonHandle(upstreams, **kwargs)
        handles.append(handle)
        return handle

    yield build
    for handle in handles:
        handle.stop()
