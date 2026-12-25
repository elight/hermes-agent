"""Adapter-level tests: conditional refresh semantics (card t_2e2779ad).

Covers the card's unit-test item "conditional client against a mock
upstream": 304 must cause no list churn; 200 must swap the body, change the
content etag, and bump last_updated. Two validators live side by side
(review B1): DOWNSTREAM the daemon serves a content hash (md5, gpud leg-1
parity) of the warm bytes — the frozen contract; UPSTREAM every conditional
poll echoes the ETag the upstream last issued, because a tag we invent for
ourselves is one gpud can never match (it fingerprints canonical rows,
ADR-289). The mock is honest: it 304s only its own issued tags, exactly as
live gpud does.
"""

import pytest

from modeld.adapters import (
    AlwaysRefetchAdapter,
    FetchError,
    OpenAICompatModelsAdapter,
    adapter_for,
    http_get,
)
from modeld.store import UpstreamStore
from tests.modeld.conftest import OK_BODY_A, OK_BODY_B


def _store(slug="gpud", base_url=None):
    store = UpstreamStore()
    store.register(slug, base_url)
    return store


def test_first_poll_is_unconditional_and_populates_body_etag_and_stamp(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)

    changed, body, resp_etag = adapter.conditional_refresh(store.get("gpud"))
    assert changed is True
    assert body is not None
    assert mock_upstream.last_if_none_match is None
    assert resp_etag == mock_upstream.current_etag()
    store.apply_result("gpud", changed=True, body=body, upstream_etag=resp_etag)
    row = store.get("gpud")
    assert row.body == body
    assert row.etag is not None and row.etag.startswith('"') and row.etag.endswith('"')
    assert row.upstream_etag == resp_etag
    assert row.last_updated is not None and row.last_updated.endswith("Z")
    assert row.upstream_ok is True


def test_second_poll_sends_the_upstream_issued_tag(mock_upstream):
    """B1: If-None-Match upstream carries the validator UPSTREAM issued.

    The mock matches honestly (only its own tags earn a 304), so this
    test is the regression proof: send our content hash upstream again and
    the mock answers 200 forever, the 304 assertion goes red, and live
    gpud would do the same.
    """
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body, resp_etag = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body, upstream_etag=resp_etag)
    row = store.get("gpud")
    assert row.upstream_etag == mock_upstream.current_etag()
    assert row.etag != row.upstream_etag  # downstream tag stays the content hash

    changed2, body2, _etag2 = adapter.conditional_refresh(row)
    assert changed2 is False
    assert body2 is None  # the honest mock answered 304
    assert mock_upstream.last_if_none_match == row.upstream_etag
    assert mock_upstream.not_modified >= 1


def test_honest_mock_refuses_foreign_tag(mock_upstream):
    """The mock agrees with live gpud, not with whatever tag a client invents.

    Measured at gpud 2026-12-07: the upstream's own tag earns 304; a
    client-computed hash of the same bytes gets a full 200. A mock that
    304'd any tag would certify review B1's broken client.
    """
    url = mock_upstream.base_url + "/models"
    tag = mock_upstream.current_etag()

    status, body, resp_etag = http_get(url)
    assert status == 200 and resp_etag == tag

    status, body, _ = http_get(url, etag='"ffffffffffffffff"')  # foreign tag
    assert status == 200 and body == OK_BODY_A

    status, body, _ = http_get(url, etag=tag)  # the mock's own tag
    assert status == 304 and body is None


def test_unchanged_refresh_keeps_content_etag_and_stamp_stable(mock_upstream):
    """The steady state is a 304: no body, no churn, etag and stamp frozen."""
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed1, body1, etag1_up = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body1, upstream_etag=etag1_up)
    etag1 = store.get("gpud").etag
    stamp1 = store.get("gpud").last_updated

    changed2, body2, etag2_up = adapter.conditional_refresh(store.get("gpud"))
    assert changed2 is False
    assert body2 is None  # honest mock: our echo tag matched, 304, no bytes
    store.apply_result("gpud", changed=False, body=None, upstream_etag=etag2_up)
    assert store.get("gpud").etag == etag1
    # An unchanged refresh must not bump the list's last_updated either.
    assert store.get("gpud").last_updated == stamp1


def test_200_with_new_body_swaps_etag_and_bumps_last_updated(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body, resp_etag = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body, upstream_etag=resp_etag)
    # Rows mutate in place: capture scalars BEFORE the next apply_result.
    etag_before = store.get("gpud").etag
    stamp_before = store.get("gpud").last_updated
    up_before = store.get("gpud").upstream_etag

    mock_upstream.set_body(OK_BODY_B)
    changed2, body2, resp_etag2 = adapter.conditional_refresh(store.get("gpud"))
    assert changed2 is True
    store.apply_result("gpud", changed=True, body=body2, upstream_etag=resp_etag2)
    after = store.snapshot()["gpud"]
    assert after["body"] == OK_BODY_B
    assert after["etag"] != etag_before
    assert after["upstream_etag"] == mock_upstream.current_etag()
    assert after["upstream_etag"] != up_before  # echo follows the new state
    assert after["last_updated"] > stamp_before
    assert after["upstream_ok"] is True


def test_upstream_304_reports_no_change_and_carries_no_body():
    # Adapter 304-branch contract with an injected fetcher: status 304 ->
    # (changed=False, body=None), and the conditional sent is the tag the
    # UPSTREAM issued — never our content hash.
    seen = []

    def fetcher(url, etag, timeout):
        seen.append(etag)
        return 304, None, '"upstream-issued-1"'

    store = UpstreamStore()
    store.register("gpud", "http://127.0.0.1:1/v1")
    store.apply_result(
        "gpud",
        changed=True,
        body=b'{"object":"list","data":[]}',
        upstream_etag='"upstream-issued-1"',
    )
    our_etag = store.get("gpud").etag
    adapter = OpenAICompatModelsAdapter(
        "gpud", "http://127.0.0.1:1/v1", fetcher=fetcher
    )
    changed, body, _resp_etag = adapter.conditional_refresh(store.get("gpud"))
    assert changed is False
    assert body is None
    assert seen == ['"upstream-issued-1"']
    assert seen != [our_etag]


def test_304_without_etag_header_keeps_stored_echo_tag():
    """A sloppy server omitting ETag on its 304 must not wipe our echo."""

    def fetcher(url, etag, timeout):
        return 304, None, None  # no ETag header on the 304

    store = UpstreamStore()
    store.register("gpud", "http://127.0.0.1:1/v1")
    store.apply_result(
        "gpud",
        changed=True,
        body=b'{"object":"list","data":[]}',
        upstream_etag='"keepme"',
    )
    adapter = OpenAICompatModelsAdapter(
        "gpud", "http://127.0.0.1:1/v1", fetcher=fetcher
    )
    changed, body, resp_etag = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=changed, body=body, upstream_etag=resp_etag)
    assert store.get("gpud").upstream_etag == '"keepme"'


def test_upstream_error_raises_so_poller_can_backoff(mock_upstream):
    store = _store(base_url=mock_upstream.base_url)
    adapter = adapter_for("gpud", mock_upstream.base_url)
    _changed, body, resp_etag = adapter.conditional_refresh(store.get("gpud"))
    store.apply_result("gpud", changed=True, body=body, upstream_etag=resp_etag)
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
    _changed, body1, _etag1 = adapter.conditional_refresh(store.get("other"))
    store.apply_result("other", changed=True, body=body1)
    cond_before = mock_upstream.conditionals
    changed2, body2, _etag2 = adapter.conditional_refresh(store.get("other"))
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
