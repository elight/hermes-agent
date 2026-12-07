"""Shared fixtures: a controllable mock upstream and a real-daemon harness.

The mock upstream speaks the leg-1 (ADR-289) conditional GET contract, and
it is HONEST about it (review B1): it issues its own opaque strong ETags,
one per body state, and returns 304 ONLY for a request whose
``If-None-Match`` carries the tag it issued for the bytes it holds right
now. A foreign tag — e.g. a client-computed hash of the body — gets a full
200, exactly as live gpud does (measured 2026-12-07: replaying md5-of-body
against gpud returned 200, replaying gpud's own tag returned 304). A mock
that 304'd any tag would agree with a broken client and prove nothing.

Tests flip ``set_body`` / ``set_failing`` between requests to drive change
and outage scenarios. ``set_body`` issues a fresh tag for the new state.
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

MOCK_LAST_UPDATED = "2026-12-07T09:54:02Z"

# Thread crashes inside the daemon (e.g. a poller thread dying mid-test)
# normally surface only as PytestUnhandledThreadExceptionWarning noise.
# Collect them and fail the fixture instead: a dead poller thread is a
# defect, not a warning (review M1's class of bug).
_THREAD_ERRORS = []


def _thread_excepthook(args):
    _THREAD_ERRORS.append(
        f"{args.thread.name}: {args.exc_type.__name__}: {args.exc_value}"
    )


threading.excepthook = _thread_excepthook


class MockUpstream:
    """In-process mock of a gpud-style conditional /v1/models endpoint."""

    def __init__(self, body=OK_BODY_A):
        self.requests = 0  # every GET seen, including failures
        self.conditionals = 0  # requests that carried If-None-Match (304 or 200)
        self.hits = 0  # requests that returned a body (200)
        self.not_modified = 0  # requests answered 304
        self.last_if_none_match = None
        self._lock = threading.Lock()
        self._body = body
        self._failing = False
        self._issued = {}  # body bytes -> tag issued for that resource state
        self._counter = 0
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
            self._etag_for(body)  # issue (or recall) the tag for this state

    def set_failing(self, failing):
        with self._lock:
            self._failing = bool(failing)

    def current_etag(self):
        """The tag the mock currently issues for the body it holds.

        Tests use this to play an honest client (or to plant a foreign tag
        and check the mock still refuses to 304).
        """
        with self._lock:
            return self._etag_for(self._body)

    def _etag_for(self, body):
        # Caller holds _lock. Stable per body state: re-serving an old body
        # restores its old validator, like real HTTP semantics.
        tag = self._issued.get(body)
        if tag is None:
            self._counter += 1
            tag = f'"mock-etag-{self._counter:x}"'
            self._issued[body] = tag
        return tag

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
                    issued = mock._etag_for(body)
                mock.last_if_none_match = inm
                if failing:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if inm is not None:
                    mock.conditionals += 1
                    # Honest match: ONLY our own issued tag earns a 304.
                    # Foreign tags get a full 200 — live gpud behaviour.
                    if inm.strip() == issued:
                        mock.not_modified += 1
                        self.send_response(304)
                        self.send_header("ETag", issued)
                        self.send_header("X-Model-List-Last-Updated", MOCK_LAST_UPDATED)
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        return
                mock.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", issued)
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
        # After release the poller thread is on its way out (fixture is
        # tearing down). Return a healthy-looking no-change result; raising
        # here would escape _poll_once and kill the thread mid-teardown
        # (review M1).
        return False, None, None

    def release(self):
        self._gate.set()


@pytest.fixture()
def mock_upstream():
    upstream = MockUpstream()
    yield upstream
    upstream.stop()


@pytest.fixture()
def daemon_factory():
    del _THREAD_ERRORS[:]  # collect only this test's crashes
    handles = []

    def build(upstreams, **kwargs):
        handle = DaemonHandle(upstreams, **kwargs)
        handles.append(handle)
        return handle

    yield build
    for handle in handles:
        handle.stop()
    assert not _THREAD_ERRORS, f"daemon thread crashed: {_THREAD_ERRORS}"
