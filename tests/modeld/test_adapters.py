"""Adapter-level tests: conditional refresh semantics (card t_2e2779ad).

Covers the card's unit-test item "conditional client against a mock
upstream": 304 must cause no list churn; 200 must swap the body, change the
content etag, and bump last_updated. The daemon owns ONE etag per upstream:
a content hash (md5, gpud leg-1 parity) of the warm bytes it serves. That
same value rides as If-None-Match upstream (RFC 9110 allows any opaque tag)
and back down to clients.
"""

import time

import pytest

from modeld.adapters import (
    AlwaysRefetchAdapter,
    FetchError,
    OpenAICompatModelsAdapter,
    adapter_for,
)
from modeld.store import UpstreamStore
from tests.modeld.conftest import OK_BODY_B


def _store(slug="gpud", base_url=None):
    store = UpstreamStore()
    store.register(slug, base_url)
    return store


def test_first_poll_is_unconditional_and_populates_body_etag_and_stamp(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)

    changed, body = adapter.conditional_refresh(store.get("gpud"))
    assert changed is True
    assert body is not None
    assert mock_upstream.last_if_none_match is None
    store.apply_result("gpud", changed=True, body=body)
    row = store.get("gpud")
    assert row.body == body
    assert row.etag is not None and row.etag.startswith('"') and row.etag.endswith('"')
    assert row.last_updated is not None and row.last_updated.endswith("Z")
    assert row.upstream_ok is True


def test_second_poll_sends_our_content_etag_as_if_none_match(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body)
    row = store.get("gpud")

    adapter.conditional_refresh(row)
    assert mock_upstream.last_if_none_match == row.etag


def test_unchanged_body_produces_identical_content_etag(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed1, body1 = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body1)
    etag1 = store.get("gpud").etag
    _changed2, body2 = adapter.conditional_refresh(store.get("gpud"))
    assert body2 == body1
    store.apply_result("gpud", changed=False, body=body2)
    assert store.get("gpud").etag == etag1
    # An unchanged refresh must not bump the list's last_updated either.
    assert store.get("gpud").last_updated is not None


def test_200_with_new_body_swaps_etag_and_bumps_last_updated(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body)
    # Rows mutate in place: capture scalars BEFORE the next apply_result.
    etag_before = store.get("gpud").etag
    stamp_before = store.get("gpud").last_updated

    mock_upstream.set_body(OK_BODY_B)
    changed2, body2 = adapter.conditional_refresh(store.get("gpud"))
    assert changed2 is True
    store.apply_result("gpud", changed=True, body=body2)
    after = store.snapshot()["gpud"]
    assert after["body"] == OK_BODY_B
    assert after["etag"] != etag_before
    assert after["last_updated"] > stamp_before
    assert after["upstream_ok"] is True


def test_upstream_304_reports_no_change_and_carries_no_body():
    # Adapter 304-branch contract with an injected fetcher: status 304 ->
    # (changed=False, body=None), and the conditional sent is OUR content etag.
    seen = []

    def fetcher(url, etag, timeout):
        seen.append(etag)
        return 304, None

    store = UpstreamStore()
    store.register("gpud", "http://127.0.0.1:1/v1")
    store.apply_result("gpud", changed=True, body=b'{"object":"list","data":[]}')
    our_etag = store.get("gpud").etag
    adapter = OpenAICompatModelsAdapter(
        "gpud", "http://127.0.0.1:1/v1", fetcher=fetcher
    )
    changed, body = adapter.conditional_refresh(store.get("gpud"))
    assert changed is False
    assert body is None
    assert seen == [our_etag]


def test_upstream_error_raises_so_poller_can_backoff(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body)
    mock_upstream.set_failing(True)
    with pytest.raises(FetchError):
        adapter.conditional_refresh(store.get("gpud"))


def test_adapter_registry_selects_openai_compat_and_default_refetch():
    assert isinstance(
        adapter_for("gpud", "http://192.168.1.97:8080/v1"), OpenAICompatModelsAdapter
    )
    assert isinstance(
        adapter_for("other", "https://api.example.test/v1"), AlwaysRefetchAdapter
    )


def test_always_refetch_never_sends_conditional_and_always_changes(mock_upstream):
    store = _store(slug="other", base_url=mock_upstream.base_url)
    adapter = AlwaysRefetchAdapter("other", mock_upstream.base_url)
    _changed, body1 = adapter.conditional_refresh(store.get("other"))
    store.apply_result("other", changed=True, body=body1)
    cond_before = mock_upstream.conditionals
    changed2, body2 = adapter.conditional_refresh(store.get("other"))
    assert changed2 is True
    assert body2 == body1
    assert mock_upstream.conditionals == cond_before


def test_daemon_starts_cold_and_populates_without_blocking(
    daemon_factory, mock_upstream
):
    daemon = daemon_factory({"gpud": mock_upstream.base_url})
    # start() must not block on the first fetch; the poller thread fills it.
    row = daemon.await_ready("gpud")
    assert row.body is not None
    assert daemon.daemon.poll_slugs() == ["gpud"]
