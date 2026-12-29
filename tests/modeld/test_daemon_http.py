"""HTTP-face tests for the daemon: /health, /providers/<slug>/models, 304s.

Frozen contract (card t_2e2779ad, restated from t_bfb166bf):
- GET /health -> {"serves":[{slug, base_url, etag, last_updated, age_s,
  upstream_ok}]}
- GET /providers/<slug>/models -> upstream bytes verbatim + ETag +
  X-Model-List-Last-Updated + Cache-Control: no-cache; matching
  If-None-Match -> bodyless 304; unknown slug -> 404.
"""

from tests.modeld.conftest import OK_BODY_B

DAEMON_ETAG_HEADERS = ("ETag", "X-Model-List-Last-Updated", "Cache-Control")


def _hdr(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def test_full_read_serves_verbatim_bytes_with_frozen_headers(
    daemon_factory, mock_upstream
):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    status, headers, body = daemon.request("/providers/gpud/models")
    assert status == 200
    assert body == mock_upstream._body  # verbatim
    assert _hdr(headers, "content-type") == "application/json"
    etag = _hdr(headers, "etag")
    assert etag and etag.startswith('"') and etag.endswith('"')
    assert (
        _hdr(
            headers,
            "x-model-list-last-updated",
        )
        is not None
    )
    assert _hdr(headers, "cache-control") == "no-cache"


def test_matching_if_none_match_returns_bodyless_304(daemon_factory, mock_upstream):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    _status, headers, _body = daemon.request("/providers/gpud/models")
    etag = _hdr(headers, "etag")
    status, headers304, body = daemon.request(
        "/providers/gpud/models", {"If-None-Match": etag}
    )
    assert status == 304
    assert body == b""
    # The 304 still carries the identity headers (gpud leg-1 parity).
    for name in DAEMON_ETAG_HEADERS:
        assert _hdr(headers304, name) is not None, f"304 missing {name}"
    assert _hdr(headers304, "etag") == etag


def test_if_none_match_edges(daemon_factory, mock_upstream):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    _status, headers, _body = daemon.request("/providers/gpud/models")
    etag = _hdr(headers, "etag")
    weak = "W/" + etag
    comma_list = '"stale-999", ' + etag
    star = "*"
    for value, want in (
        (etag, 304),
        (weak, 304),
        (comma_list, 304),
        (star, 304),
        ('"deadbeef"', 200),
        (etag.strip('"'), 200),
    ):
        status, _h, body = daemon.request(
            "/providers/gpud/models", {"If-None-Match": value}
        )
        assert status == want, f"If-None-Match {value!r}: got {status} want {want}"
        if want == 304:
            assert body == b""


def test_unknown_slug_returns_404(daemon_factory, mock_upstream):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    status, _headers, _body = daemon.request("/providers/nosuch/models")
    assert status == 404


def test_health_shape_matches_frozen_contract(daemon_factory, mock_upstream):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    row = daemon.await_ready("gpud")
    status, _headers, payload = daemon.get_json("/health")
    assert status == 200
    serves = payload["serves"]
    assert isinstance(serves, list) and len(serves) == 1
    entry = serves[0]
    assert set(entry) == {
        "slug",
        "base_url",
        "etag",
        "last_updated",
        "age_s",
        "upstream_ok",
    }
    assert entry["slug"] == "gpud"
    assert entry["base_url"] == mock_upstream.base_url
    assert entry["etag"] == row.etag
    assert entry["last_updated"] == row.last_updated
    assert entry["upstream_ok"] is True
    assert isinstance(entry["age_s"], (int, float)) and entry["age_s"] >= 0.0


def test_health_lists_configured_upstream_even_before_first_success(
    daemon_factory, mock_upstream
):
    mock_upstream.set_failing(True)
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    # Wait until the first failed poll has been recorded.
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        row = daemon.daemon.store.get("gpud")
        if row is not None and row.upstream_ok is False:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("failed poll never recorded")
    _status, _headers, payload = daemon.get_json("/health")
    entry = payload["serves"][0]
    assert entry["slug"] == "gpud"
    assert entry["upstream_ok"] is False
    assert entry["etag"] is None
    assert entry["last_updated"] is None


def test_non_get_returns_405(daemon_factory, mock_upstream):
    import urllib.error
    import urllib.request

    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    daemon.await_ready("gpud")
    req = urllib.request.Request(daemon.base + "/health", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    assert status == 405


def test_cold_known_slug_returns_503_not_empty_200(daemon_factory, mock_upstream):
    # An upstream that is down from the start: the slug is known but has no
    # warm list. It must not masquerade as a valid empty list.
    mock_upstream.set_failing(True)
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        row = daemon.daemon.store.get("gpud")
        if row is not None and row.upstream_ok is False:
            break
        time.sleep(0.02)
    status, _headers, _body = daemon.request("/providers/gpud/models")
    assert status == 503


def test_swap_visibility_full_read_sees_new_body(daemon_factory, mock_upstream):
    daemon = daemon_factory({"gpud": mock_upstream.base_url}, poll_interval=0.05)
    daemon.await_ready("gpud")
    _status, headers, body1 = daemon.request("/providers/gpud/models")
    mock_upstream.set_body(OK_BODY_B)
    import time

    deadline = time.monotonic() + 5
    body2 = body1
    while time.monotonic() < deadline:
        _s, h2, body2 = daemon.request("/providers/gpud/models")
        if body2 == OK_BODY_B:
            break
        time.sleep(0.05)
    assert body2 == OK_BODY_B
    assert _hdr(h2, "etag") != _hdr(headers, "etag")
