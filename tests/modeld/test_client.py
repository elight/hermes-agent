"""Leg-3 client tests (card t_b1f635f3): modeld/client.py.

Contract under test:
- URL resolution: env HERMES_MODELD_URL > config model_daemon.url > default.
- Consult GET /health (short cache ~5s); any health failure/timeout = daemon
  absent -> caller falls back direct. Negative results are cached too, so a
  dead daemon costs ONE probe per window, not one per call.
- Eligible iff the provider's base URL matches a served base_url
  (normalized origin + path, trailing slash tolerated).
- GET /providers/<slug>/models with If-None-Match from a per-process reuse
  cache; 304 -> reuse the stored body; cache TTL ~2s = the daemon's poll
  period, which is the documented "refresh is at most 2s stale" bound.
- Budget: health 75ms + read 150ms <= 250ms worst case; the client never
  raises and never blocks a picker beyond that.
- Kill switch: HERMES_MODELD_DISABLE=1 or model_daemon.enabled: false ->
  zero daemon requests, forced direct.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modeld import client


class StubDaemon:
    """Counting fake of the daemon HTTP face. Honest ETags like the real one:
    304 only for the tag IT issued for the bytes it holds."""

    def __init__(self, serves=None, health_status=200, models_status=200,
                 body=b'{"object":"list","data":[]}', health_delay=0.0,
                 models_delay=0.0):
        self.serves = serves if serves is not None else []
        self.health_status = health_status
        self.models_status = models_status
        self.body = body
        self.etag = '"stub-1"'
        self.health_delay = health_delay
        self.models_delay = models_delay
        self.health_hits = 0
        self.model_reads = []  # request headers captured per models read
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    srv.health_hits += 1
                    if srv.health_delay:
                        time.sleep(srv.health_delay)  # health: allow HX013 -- the artificial latency IS the test: the client must abandon health beyond its 75ms budget
                    if srv.health_status != 200:
                        self.send_response(srv.health_status)
                        self.end_headers()
                        return
                    payload = json.dumps({"serves": srv.serves}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path.startswith("/providers/"):
                    headers = {k.lower(): v for k, v in self.headers.items()}
                    srv.model_reads.append(headers)
                    if srv.models_delay:
                        time.sleep(srv.models_delay)  # health: allow HX013 -- the artificial latency IS the test: the client must abandon a read beyond its 150ms budget
                    if srv.models_status == 304 and headers.get("if-none-match") == srv.etag:
                        self.send_response(304)
                        self.end_headers()
                        return
                    if srv.models_status != 200:
                        self.send_response(srv.models_status)
                        self.end_headers()
                        return
                    if headers.get("if-none-match") == srv.etag:
                        self.send_response(304)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("ETag", srv.etag)
                    self.send_header("Content-Length", str(len(srv.body)))
                    self.end_headers()
                    self.wfile.write(srv.body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self):
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(autouse=True)
def _clean_client_state(monkeypatch):
    """Every test sees a fresh client: empty caches, no env, no real config."""
    client.reset_state_for_tests()
    monkeypatch.delenv(client.URL_ENV, raising=False)
    monkeypatch.delenv(client.DISABLE_ENV, raising=False)
    yield
    client.reset_state_for_tests()


@pytest.fixture()
def stub():
    s = StubDaemon()
    yield s
    s.stop()


def _serve(stub, slug="gpud", base_url="http://127.0.0.1:9/v1"):
    stub.serves = [{"slug": slug, "base_url": base_url, "etag": stub.etag,
                    "last_updated": "2026-12-07T14:00:00Z", "age_s": 1.0,
                    "upstream_ok": True}]


def _point_at(stub, monkeypatch):
    monkeypatch.setenv(client.URL_ENV, stub.url)


def _fake_config(monkeypatch, cfg):
    import hermes_cli.config

    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", lambda: cfg)


# ─── eligibility / matching ─────────────────────────────────────────────

def test_serving_url_returns_body_bytes(stub, monkeypatch):
    _serve(stub, base_url="http://127.0.0.1:9/v1")
    _point_at(stub, monkeypatch)
    body = client.try_get_models_body("http://127.0.0.1:9/v1")
    assert body == stub.body


def test_trailing_slash_on_provider_url_still_matches(stub, monkeypatch):
    _serve(stub, base_url="http://127.0.0.1:9/v1")
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1/") == stub.body


def test_serves_longer_base_than_provider_url_matches(stub, monkeypatch):
    # Health reports upstream gpud=.../v1/ while the provider config says .../v1.
    _serve(stub, base_url="http://127.0.0.1:9/v1/")
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body


def test_unserved_url_returns_none_without_models_read(stub, monkeypatch):
    _serve(stub, base_url="http://127.0.0.1:9/v1")
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1/chat") is None
    assert stub.model_reads == []


def test_case_and_default_port_normalize(stub, monkeypatch):
    _serve(stub, base_url="http://127.0.0.1:80/v1")
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("HTTP://127.0.0.1:80/v1") == stub.body


# ─── conditional reads ──────────────────────────────────────────────────

def test_second_read_within_cache_ttl_is_local(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    assert len(stub.model_reads) == 1  # second call served from the reuse cache


def test_expired_cache_sends_stored_etag_and_304_reuses_body(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    client._REUSE_TTL_OVERRIDE = 0.0
    try:
        assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    finally:
        client._REUSE_TTL_OVERRIDE = None
    assert len(stub.model_reads) == 2
    assert stub.model_reads[1].get("if-none-match") == stub.etag


def test_fresh_body_after_change_replaces_cache(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    stub.body = b'{"object":"list","data":[{"id":"fresh","created":1}]}'
    stub.etag = '"stub-2"'
    client._REUSE_TTL_OVERRIDE = 0.0
    try:
        got = client.try_get_models_body("http://127.0.0.1:9/v1")
    finally:
        client._REUSE_TTL_OVERRIDE = None
    assert got == stub.body


def test_force_skips_cache(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    client.try_get_models_body("http://127.0.0.1:9/v1")
    client.try_get_models_body("http://127.0.0.1:9/v1", force=True)
    assert len(stub.model_reads) == 2
    # force re-reads WITHOUT the cache: no stale If-None-Match on the forced read
    assert stub.model_reads[1].get("if-none-match") is None


# ─── daemon absent -> caller falls back ─────────────────────────────────

def test_connection_refused_returns_none_and_is_cached(monkeypatch):
    monkeypatch.setenv(client.URL_ENV, "http://127.0.0.1:1")  # nothing listens
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    start2 = time.monotonic()
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert time.monotonic() - start2 < 0.02  # answered from the negative cache


def test_health_error_status_means_absent(stub, monkeypatch):
    _serve(stub)
    stub.health_status = 500
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert stub.model_reads == []


def test_health_garbage_means_absent(stub, monkeypatch):
    stub.serves = "not-a-list"  # health returns a JSON string where a list belongs
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None


def test_models_503_returns_none(stub, monkeypatch):
    _serve(stub)
    stub.models_status = 503
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None


def test_health_hang_stays_within_budget(stub, monkeypatch):
    stub.health_delay = 1.0  # slower than the client's health timeout
    _serve(stub)
    _point_at(stub, monkeypatch)
    start = time.monotonic()
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert time.monotonic() - start < client.HEALTH_TIMEOUT + 0.15


# ─── kill switch + config plumbing ──────────────────────────────────────

def test_kill_switch_env_forces_direct_and_zero_traffic(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    monkeypatch.setenv(client.DISABLE_ENV, "1")
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert stub.health_hits == 0
    assert stub.model_reads == []


def test_config_disable_forces_direct(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    _fake_config(monkeypatch, {"model_daemon": {"enabled": False}})
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert stub.health_hits == 0


def test_config_url_used_when_env_absent(stub, monkeypatch):
    _serve(stub)
    _fake_config(monkeypatch, {"model_daemon": {"url": stub.url}})
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body


def test_env_url_wins_over_config(stub, dead_stub_holder, monkeypatch):
    _serve(stub)
    _fake_config(monkeypatch, {"model_daemon": {"url": dead_stub_holder.url}})
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body


@pytest.fixture()
def dead_stub_holder():
    s = StubDaemon()  # healthy as a server, but its served list matches nothing
    yield s
    s.stop()


def test_missing_config_block_keeps_defaults_on(stub, monkeypatch):
    _serve(stub)
    _point_at(stub, monkeypatch)
    _fake_config(monkeypatch, {})
    assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body


# ─── integration: real daemon between client and mock upstream ──────────

def test_client_reads_real_daemon_warm_bytes(daemon_factory, mock_upstream, monkeypatch):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    monkeypatch.setenv(client.URL_ENV, daemon.base)
    got = client.try_get_models_body(mock_upstream.base_url)
    assert got == mock_upstream._body


def test_health_serves_refreshes_after_ttl(stub, monkeypatch):
    _point_at(stub, monkeypatch)
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert stub.health_hits == 1
    assert client.try_get_models_body("http://127.0.0.1:9/v1") is None
    assert stub.health_hits == 1  # negative health cached
    client._HEALTH_TTL_OVERRIDE = 0.0
    try:
        _serve(stub, base_url="http://127.0.0.1:9/v1")
        assert client.try_get_models_body("http://127.0.0.1:9/v1") == stub.body
    finally:
        client._HEALTH_TTL_OVERRIDE = None
    assert stub.health_hits == 2
