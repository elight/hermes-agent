"""``ResponseCache.get_or_compute_bounded`` (card t_e93030ef).

The sidebar's proven-change (gate-churn) misses recompute SYNCHRONOUSLY on the
request thread; under gateway interpreter contention that leg measures seconds
(measured p95 19.2 s / max 43.3 s on the deployed bytes, 2026-12-14) and crosses
Vory's 30 s client budget. The bounded variant keeps every ``get_or_compute``
rule byte-for-byte and changes ONE thing: the churn-miss leg is bounded by a
wall budget — serve the previous entry (within the staleness cap) marked
``degraded`` and land the recompute on the single background leg, or, with no
prior material, run ``compute(deadline)`` so the scan can answer partial within
budget. A degraded answer is never cached (the caller's ``cacheable`` excludes
it); a leg kicked from a degraded poll still lands the fresh entry.

``compute`` here takes ONE positional argument: the monotonic deadline (or
``None`` when the leg runs unbounded in the background).
"""

from __future__ import annotations

import time

import pytest

from tui_gateway import session_list_cache as slc


@pytest.fixture(autouse=True)
def _fresh_caches():
    slc.reset()
    yield
    slc.reset()


class _Scheduler:
    """Same seam as test_session_list_cache.py: legs are recorded, not threaded."""

    def __init__(self, monkeypatch):
        self.scheduled = []
        self.total = 0
        monkeypatch.setattr(slc, "_spawn_refresh", self._kick)

    def _kick(self, fn):
        self.total += 1
        self.scheduled.append(fn)

    def run_all(self) -> int:
        n = len(self.scheduled)
        while self.scheduled:
            self.scheduled.pop(0)()
        return n


_KEY = ("all", (20, 50, 100), (), (), (("p", "/home/p"),))
_SIG_A = (("state.db", 111, 10),)
_SIG_B = (("state.db", 222, 20),)


def _payload(tag: str):
    return {"recents": {"sessions": [{"id": tag}]}, "cron": {"sessions": []},
            "messaging": {"sessions": []}, "errors": [], "storage": []}


def test_fresh_hit_is_byte_identical_to_get_or_compute(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    calls = []

    def compute(deadline):
        calls.append(deadline)
        return _payload("one")

    first = cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    assert first == _payload("one")
    assert "degraded" not in first
    # The request-path cold leg runs WITH a deadline (it may degrade to partial).
    assert calls[0] is not None and calls[0] > time.monotonic()
    second = cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    assert second == _payload("one")
    assert len(calls) == 1  # one compute, one hit
    assert sched.total == 0


def test_churn_miss_serves_previous_marked_degraded_and_kicks_one_leg(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    calls = []

    def compute(deadline):
        calls.append(deadline)
        return _payload(f"n{len(calls) - 1}")

    cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    assert len(calls) == 1

    # Settled gate move = proven change. The bounded contract: NO synchronous
    # re-read on the request path — the previous answer rides, marked degraded.
    served = cache.get_or_compute_bounded(_KEY, _SIG_B, compute, budget_s=2.0)
    assert served == {**_payload("n0"), "degraded": "stale"}
    assert len(calls) == 1  # nothing re-read inline
    assert len(sched.scheduled) == 1

    # The degraded copy is caller data: mutating it must not touch the entry.
    served["recents"]["sessions"].append({"id": "poison"})

    # The background leg runs UNBOUNDED (deadline None) and lands the fresh entry.
    assert sched.run_all() == 1
    assert calls[-1] is None
    fresh = cache.get_or_compute_bounded(_KEY, _SIG_B, compute, budget_s=2.0)
    assert fresh == _payload("n1")  # the poisoned copy never entered the cache
    assert "degraded" not in fresh


def test_second_churn_poll_during_in_flight_leg_stale_serves_without_second_leg(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    calls = []

    def compute(deadline):
        calls.append(deadline)
        return _payload("one")

    cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    first = cache.get_or_compute_bounded(_KEY, _SIG_B, compute, budget_s=2.0)
    assert first.get("degraded") == "stale"
    # The leg slot is held (leg recorded but not run yet): the next churn poll
    # serves the same stale material and spawns NO second leg.
    second = cache.get_or_compute_bounded(_KEY, _SIG_B, compute, budget_s=2.0)
    assert second == first
    assert sched.total == 1


def test_cold_miss_passes_deadline_partial_not_cached_and_leg_warms(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    seen = []

    def scan(deadline):
        seen.append(deadline)
        if deadline is not None:
            # A request-path scan that blows its budget marks the partial.
            body = _payload("partial")
            body["degraded"] = "partial"
            return body
        return _payload("warm")

    cacheable = lambda r: not r.get("errors") and not r.get("degraded")
    served = cache.get_or_compute_bounded(_KEY, _SIG_A, scan, budget_s=0.5,
                                           cacheable=cacheable)
    assert served.get("degraded") == "partial"
    assert seen[0] is not None
    # A degraded cold answer is never parked... but a full-refresh leg is kicked
    # so the cache WARM-CONVERGES instead of answering partial forever.
    assert _KEY not in cache._entries
    assert len(sched.scheduled) == 1
    # The kicked leg runs UNBOUNDED and its full answer lands.
    sched.run_all()
    assert seen[-1] is None
    warm = cache.get_or_compute_bounded(_KEY, _SIG_A, scan, budget_s=0.5,
                                         cacheable=cacheable)
    assert warm == _payload("warm")
    assert "degraded" not in warm


def test_full_cold_answer_within_budget_is_cached_without_degradation(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    calls = []

    def scan(deadline):
        calls.append(deadline)
        return _payload("fast")

    served = cache.get_or_compute_bounded(
        _KEY, _SIG_A, scan, budget_s=2.0,
        cacheable=lambda r: not r.get("errors") and not r.get("degraded"))
    assert served == _payload("fast") and "degraded" not in served
    assert len(cache._entries) == 1
    assert sched.total == 0  # a warm full answer needs no leg


def test_ttl_crossing_behaviour_is_unchanged_swr_no_degraded_stamp(monkeypatch):
    sched = _Scheduler(monkeypatch)
    cache = slc.ResponseCache()
    calls = []

    def compute(deadline):
        calls.append(deadline)
        return _payload("one")

    cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    for key, (sig, payload, at) in list(cache._entries.items()):
        cache._entries[key] = (sig, payload, at - (slc._CACHE_TTL_SECONDS + 0.1))
    served = cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=2.0)
    # The settled-equal TTL crossing keeps the existing SWR contract byte-for-
    # byte: previous value served UNMARKED (bounded staleness by design is not
    # a degrade), one leg kicked.
    assert served == _payload("one")
    assert "degraded" not in served
    assert len(sched.scheduled) == 1


def test_past_cap_churn_miss_pays_synchronously_with_deadline(monkeypatch):
    # Bounded staleness is absolute: past 2 x TTL there is no stale material to
    # serve, so (like get_or_compute) the request pays — but it pays BOUNDED,
    # through compute(deadline), so the client still gets an answer on time.
    _Scheduler(monkeypatch)  # any leg that is kicked lands here, not on a thread
    cache = slc.ResponseCache()
    calls = []

    def compute(deadline):
        calls.append(deadline)
        return _payload("one")

    cache.get_or_compute_bounded(_KEY, _SIG_A, compute, budget_s=1.0)
    for key, (sig, payload, at) in list(cache._entries.items()):
        cache._entries[key] = (sig, payload,
                               at - (slc._STALE_SERVE_CAP_FACTOR * slc._CACHE_TTL_SECONDS + 0.1))
    served = cache.get_or_compute_bounded(_KEY, _SIG_B, compute, budget_s=1.0)
    assert served == _payload("one")  # paid synchronously
    assert calls[-1] is not None  # WITH a deadline, not unbounded


def test_kill_switch_and_missing_signature_run_compute_unbounded():
    cache = slc.ResponseCache()
    ttl = slc._CACHE_TTL_SECONDS
    try:
        slc._CACHE_TTL_SECONDS = 0
        assert cache.get_or_compute_bounded(
            _KEY, _SIG_A, lambda deadline: deadline is None, budget_s=2.0) is True
        slc._CACHE_TTL_SECONDS = ttl
        # signature=None: the cache never applies — compute unbounded.
        assert cache.get_or_compute_bounded(
            _KEY, None, lambda deadline: deadline is None, budget_s=2.0) is True
    finally:
        slc._CACHE_TTL_SECONDS = ttl


def test_compute_failure_propagates_exactly_like_get_or_compute():
    cache = slc.ResponseCache()

    def boom(deadline):
        raise RuntimeError("store gone")

    with pytest.raises(RuntimeError):
        cache.get_or_compute_bounded(_KEY, _SIG_A, boom, budget_s=1.0)
    with pytest.raises(RuntimeError):
        cache.get_or_compute_bounded(_KEY, _SIG_A, boom, budget_s=1.0)
