"""Regression tests for the /api/status profile-topology cache.

The desktop app polls /api/status ~1/s while waiting for the backend to become
ready. Before the cache, every poll ran a full _collect_profile_gateway_topology
scan (per-profile yaml.safe_load with the pure-Python loader + psutil
process-table probes + realpath walks) in the default executor; on multi-profile
installs the concurrent scans held the GIL for 14-16s and starved the event
loop, so the desktop WS never received gateway.ready and boot escalated to the
"Hermes couldn't start" overlay (#60800).
"""

import threading
import time

import hermes_cli.web_server_gateway as _web_server_gateway


def _reset_cache():
    _web_server_gateway._TOPOLOGY_CACHE["ts"] = 0.0
    _web_server_gateway._TOPOLOGY_CACHE["data"] = None
    _web_server_gateway._TOPOLOGY_CACHE["fn"] = None
    # A background refresh still in flight from an earlier case would hold the
    # single-flight slot; join it (callers release it before resetting) rather than
    # force-releasing, which would race the thread's own release.
    refresher = _web_server_gateway._TOPOLOGY_CACHE.get("refresher")
    if refresher is not None and refresher.is_alive():
        refresher.join(5.0)
    _web_server_gateway._TOPOLOGY_CACHE["refresher"] = None


def _fake_topology(calls, delay=0.0):
    def _collect():
        if delay:
            time.sleep(delay)
        calls.append(1)
        return {"profiles": ["default"], "gateway_mode": "single", "gateways": []}

    return _collect


def _await_len(seq, n, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(seq) < n:
        time.sleep(0.01)
    return len(seq)


def test_topology_cache_returns_cached_result_within_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(
        _web_server_gateway, "_collect_profile_gateway_topology", _fake_topology(calls)
    )
    _reset_cache()
    try:
        first = _web_server_gateway._collect_profile_gateway_topology_cached()
        second = _web_server_gateway._collect_profile_gateway_topology_cached()
    finally:
        _reset_cache()

    assert len(calls) == 1
    assert first is second


def test_topology_cache_rescans_after_ttl(monkeypatch):
    """Past the TTL the entry is STALE: the caller still gets it immediately and the
    rescans happen off the request path (see the stale-while-revalidate cases below)."""
    calls = []
    monkeypatch.setattr(
        _web_server_gateway, "_collect_profile_gateway_topology", _fake_topology(calls)
    )
    _reset_cache()
    try:
        _web_server_gateway._collect_profile_gateway_topology_cached()
        # Age the cache entry past the TTL instead of sleeping through it.
        _web_server_gateway._TOPOLOGY_CACHE["ts"] -= _web_server_gateway._TOPOLOGY_CACHE_TTL + 1.0
        _web_server_gateway._collect_profile_gateway_topology_cached()
        assert _await_len(calls, 2) == 2
    finally:
        _reset_cache()


def test_topology_cache_collapses_concurrent_scans(monkeypatch):
    """Concurrent status polls must not each run their own scan — that pile-up
    is exactly the GIL storm the cache exists to prevent."""
    calls = []
    monkeypatch.setattr(
        _web_server_gateway,
        "_collect_profile_gateway_topology",
        _fake_topology(calls, delay=0.05),
    )
    _reset_cache()
    results = []
    try:
        threads = [
            threading.Thread(
                target=lambda: results.append(
                    _web_server_gateway._collect_profile_gateway_topology_cached()
                )
            )
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        _reset_cache()

    assert len(calls) == 1
    assert len(results) == 8
    assert all(r == results[0] for r in results)


# ---------------------------------------------------------------------------
# Stale-while-revalidate. The TTL collapse above bounds how OFTEN a scan runs,
# but a scan that itself holds the GIL for 14-16 s still lands its ENTIRE cost
# on whichever /api/status poll crosses the TTL — the desktop polls ~1/s with a
# 15 s handshake budget, and t_bfb4e0b8 measured exactly that: one every-10 s
# walk, 14-16 s long, starving the serve loop so the WS never got gateway.ready
# and the 30 s server send deadline blew (send_failed_after_response). After the
# TTL the cached value must SERVE the poll and the refresh must run off the
# request path, bounded so a wedged refresh degrades back to inline.
# ---------------------------------------------------------------------------


def test_stale_entry_serves_immediately_and_refreshes_off_the_request_path(monkeypatch):
    calls: list = []
    refresh_started = threading.Event()
    refresh_release = threading.Event()

    def _collect():
        calls.append(1)
        if len(calls) > 1:
            refresh_started.set()
            assert refresh_release.wait(5.0), "refresh never released by test"
        return {"n": len(calls)}

    monkeypatch.setattr(_web_server_gateway, "_collect_profile_gateway_topology", _collect)
    _reset_cache()
    try:
        first = _web_server_gateway._collect_profile_gateway_topology_cached()
        assert first == {"n": 1}
        # Age past the TTL but stay INSIDE the stale window.
        _web_server_gateway._TOPOLOGY_CACHE["ts"] -= _web_server_gateway._TOPOLOGY_CACHE_TTL + 0.5

        t0 = time.monotonic()
        served = _web_server_gateway._collect_profile_gateway_topology_cached()
        elapsed = time.monotonic() - t0

        # The poll returned the stale value while the collector is STILL sleeping:
        # an 800 ms+ walk could not be on this request's path at any price.
        assert served == {"n": 1}
        assert elapsed < 0.1
        assert refresh_started.wait(2.0), "stale hit scheduled no background refresh"

        refresh_release.set()
        assert _await_len(calls, 2) == 2
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if _web_server_gateway._TOPOLOGY_CACHE["data"] == {"n": 2}:
                break
            time.sleep(0.01)
        assert _web_server_gateway._TOPOLOGY_CACHE["data"] == {"n": 2}
    finally:
        refresh_release.set()
        _reset_cache()


def test_stale_window_exceeded_computes_inline(monkeypatch):
    """Bounded staleness: once the cached value is older than the stale window (the
    refresher wedged, or the machine was frozen), the caller computes inline exactly like
    the pre-fix code — status must not serve a two-minute-old topology forever."""
    calls: list = []
    monkeypatch.setattr(
        _web_server_gateway, "_collect_profile_gateway_topology", _fake_topology(calls)
    )
    _reset_cache()
    try:
        _web_server_gateway._collect_profile_gateway_topology_cached()
        _web_server_gateway._TOPOLOGY_CACHE["ts"] -= (
            _web_server_gateway._TOPOLOGY_STALE_TTL + 1.0
        )
        _web_server_gateway._collect_profile_gateway_topology_cached()
        assert len(calls) == 2  # inline: visible WITHOUT waiting on any thread
    finally:
        _reset_cache()


def test_stale_refresh_is_single_flight(monkeypatch):
    """A desktop burst of polls crossing the TTL at once must start ONE background
    refresh, not one per caller (the pile-up this cache exists to prevent)."""
    calls: list = []
    refresh_started = threading.Event()
    refresh_release = threading.Event()

    def _collect():
        calls.append(1)
        if len(calls) > 1:
            refresh_started.set()
            refresh_release.wait(5.0)
        return {"n": len(calls)}

    monkeypatch.setattr(_web_server_gateway, "_collect_profile_gateway_topology", _collect)
    _reset_cache()
    try:
        _web_server_gateway._collect_profile_gateway_topology_cached()
        _web_server_gateway._TOPOLOGY_CACHE["ts"] -= _web_server_gateway._TOPOLOGY_CACHE_TTL + 0.5
        results = [
            _web_server_gateway._collect_profile_gateway_topology_cached() for _ in range(8)
        ]
        assert all(r == {"n": 1} for r in results)
        assert refresh_started.wait(2.0)
        # No settling sleep: the flight lock is acquired synchronously by the stale poll that
        # spawns, so while the first refresher holds it (blocked in refresh_release) no second
        # thread can exist, and refresh_started proves the one background call already counted.
        # calls: 1 cold collect + 1 background refresh. Duplicates would push this past 2.
        assert len(calls) == 2
    finally:
        refresh_release.set()
        _reset_cache()


def test_swapped_collector_ignores_the_stale_entry(monkeypatch):
    """The cache entry is keyed to the collector that produced it. A swapped collector
    (the per-test monkeypatch seam) must compute inline — never serve another
    collector's stale value just because it is inside the stale window."""
    calls_a: list = []
    monkeypatch.setattr(
        _web_server_gateway, "_collect_profile_gateway_topology", _fake_topology(calls_a)
    )
    _reset_cache()
    try:
        _web_server_gateway._collect_profile_gateway_topology_cached()
        _web_server_gateway._TOPOLOGY_CACHE["ts"] -= _web_server_gateway._TOPOLOGY_CACHE_TTL + 0.5
        calls_b: list = []
        monkeypatch.setattr(
            _web_server_gateway, "_collect_profile_gateway_topology", _fake_topology(calls_b)
        )
        value = _web_server_gateway._collect_profile_gateway_topology_cached()
        assert value["profiles"] == ["default"]
        assert len(calls_b) == 1  # inline, and the other collector stayed untouched
    finally:
        _reset_cache()
