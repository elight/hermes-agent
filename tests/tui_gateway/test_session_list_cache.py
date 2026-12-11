"""Unit tests for the single-flight session-list response cache (card 8919).

The three polled session-list surfaces (``projects.tree``, ``/api/profiles/sessions``,
``/api/sessions``) are GIL-bound: the SQL is 8-49 ms but the Python around it, serialized,
is seconds per call. The cache's contract is the house rule these tests pin:

* a hit does (almost) no Python — one key lookup + deepcopy, no recompute;
* a settled store-signature change invalidates immediately;
* an untrustworthy signature (VOLATILE: a write landed inside the racy mtime window; or
  None: the store did not exist when the entry was computed) cannot PROVE a change, so
  the previous value serves until the TTL expires — bounded staleness, not freshness;
* the TTL bounds staleness of everything the signature cannot see (the 300s ``is_active``
  heuristic, the storage-health latch, enumeration of a store that appeared);
* concurrent identical misses collapse into ONE compute (single-flight);
* ``ttl <= 0`` is the whole-cache kill switch (tests and emergencies).
"""

from __future__ import annotations

import threading
import time

import pytest

from tui_gateway import session_list_cache as slc
from tui_gateway.profile_roster_cache import VOLATILE


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 5.0)
    slc.reset()
    yield
    slc.reset()


def _sig(payload: bytes) -> tuple:
    """A settled per-store signature value, distinct per payload (mtime/size stand-ins)."""
    return (("state.db",) + tuple(payload),)


class _Backdate:
    """Sanctioned floor-crossing seam: back-date an entry's own monotonic stamp so the
    TTL boundary is crossed deterministically, with no wall-clock sleep."""

    def __init__(self, cache):
        self.cache = cache

    def age(self, key, seconds: float) -> None:
        entries = self.cache._entries
        sig, payload, at = entries[key]
        entries[key] = (sig, payload, at - seconds)


def test_hit_computes_once_and_returns_defensive_copies():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"rows": [{"id": "a"}]}

    first = cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    first["rows"][0]["id"] = "mutated"
    second = cache.get_or_compute(("k",), (_sig(b"v1"),), compute)

    assert len(calls) == 1
    assert second == {"rows": [{"id": "a"}]}


def test_settled_signature_change_invalidates_immediately():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(len(calls))
        return {"n": len(calls)}

    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    second = cache.get_or_compute(("k",), (_sig(b"v2"),), compute)

    assert len(calls) == 2
    assert second == {"n": 2}


def test_volatile_signature_serves_previous_value_until_ttl():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    # A write landed inside the racy mtime window: freshness cannot settle, so the
    # previous value serves (bounded staleness) instead of recomputing per poll.
    within = cache.get_or_compute(("k",), (VOLATILE,), compute)
    assert len(calls) == 1
    assert within == {"n": 1}

    _Backdate(cache).age(("k",), 5.1)
    expired = cache.get_or_compute(("k",), (VOLATILE,), compute)
    assert len(calls) == 2
    assert expired == {"n": 2}


def test_volatile_at_compute_time_settles_to_served_value():
    # An entry computed while the store was racy keeps serving when the store later
    # settles: a real signature now tells us nothing about WHAT moved, so it cannot
    # prove a change beyond the entry itself. The next TTL crossing recomputes.
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("k",), (VOLATILE,), compute)
    same = cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    assert same == {"n": 1}  # the pre-racy computed value, not a recompute
    assert len(calls) == 1

    _Backdate(cache).age(("k",), 5.1)
    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    assert len(calls) == 2


def test_ttl_expiry_revalidates_even_with_unchanged_signature():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    _Backdate(cache).age(("k",), 5.1)
    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    assert len(calls) == 2


def test_none_signature_bypasses_the_cache():
    # Roster doctrine: no store to key on means nothing worth caching, and a store
    # created later must not hide behind the entry.
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("k",), None, compute)
    cache.get_or_compute(("k",), None, compute)
    assert len(calls) == 2
    assert cache._entries == {}


def test_ttl_zero_is_a_kill_switch(monkeypatch):
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    cache.get_or_compute(("k",), (_sig(b"v1"),), compute)
    assert len(calls) == 2


def test_uncacheable_result_is_never_stored():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append({"n": len(calls)})
        return calls[-1]

    cache.get_or_compute(("k",), (_sig(b"v1"),), compute, cacheable=lambda p: False)
    cache.get_or_compute(("k",), (_sig(b"v1"),), compute, cacheable=lambda p: False)
    assert len(calls) == 2


def test_single_flight_collapses_concurrent_identical_misses():
    cache = slc.ResponseCache()
    calls = []
    calls_lock = threading.Lock()
    inside = threading.Event()
    proceed = threading.Event()

    def compute():
        with calls_lock:
            calls.append(1)
        inside.set()
        assert proceed.wait(timeout=10)
        return {"rows": []}

    def worker(out):
        out.append(cache.get_or_compute(("k",), (_sig(b"v1"),), compute))

    first_out: list = []
    t1 = threading.Thread(target=worker, args=(first_out,))
    t1.start()
    assert inside.wait(timeout=10)
    # Event-driven stagger (no wall-clock sleep): the reader starts its lookup only
    # after the writer demonstrably holds the flight.
    second_out: list = []
    t2 = threading.Thread(target=worker, args=(second_out,))
    t2.start()
    proceed.set()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(calls) == 1
    assert first_out == [{"rows": []}]
    assert second_out == [{"rows": []}]


def test_distinct_keys_do_not_share_entries():
    cache = slc.ResponseCache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.get_or_compute(("a",), (_sig(b"v"),), compute)
    cache.get_or_compute(("b",), (_sig(b"v"),), compute)
    assert len(calls) == 2


def test_lru_bound_evicts_oldest():
    cache = slc.ResponseCache(max_entries=2)
    for i in range(3):
        cache.get_or_compute((f"k{i}",), (_sig(b"v"),), lambda i=i: {"i": i})
    assert len(cache._entries) == 2
    assert ("k0",) not in cache._entries


class TestSignatureChanged:
    @pytest.mark.parametrize(
        ("was", "now", "changed"),
        [
            (_sig(b"a"), _sig(b"a"), False),          # quiet store: fresh
            (_sig(b"a"), _sig(b"b"), True),           # settled write: proven change
            (_sig(b"a"), VOLATILE, False),            # racy now: cannot prove a change
            (VOLATILE, _sig(b"a"), False),            # racy then: cannot prove a change
            (_sig(b"a"), None, True),                 # store VANISHED: the rows' source is gone
            (None, _sig(b"a"), False),                # store appeared: pickup bounded by TTL
            (None, None, False),
            (VOLATILE, VOLATILE, False),
        ],
    )
    def test_per_store_pairs(self, was, now, changed):
        assert slc._signature_changed((was,), (now,)) is changed

    def test_profile_enumeration_change_proves_change(self):
        assert slc._signature_changed((("a", _sig(b"a")),),
                                      (("a", _sig(b"a")), ("b", None))) is True

    def test_nested_pair_racy_tolerance(self):
        assert slc._signature_changed((("a", VOLATILE),), (("a", _sig(b"z")),)) is False
        assert slc._signature_changed((("a", None),), (("a", _sig(b"z")),)) is False
        assert slc._signature_changed((("a", _sig(b"a")),), (("a", _sig(b"z")),)) is True


class TestFileSignature:
    def test_missing_file_is_none(self, tmp_path):
        assert slc.file_signature(tmp_path / "absent.db") is None

    def test_write_changes_the_signature(self, tmp_path):
        import os

        path = tmp_path / "projects.db"
        path.write_bytes(b"v1")
        past = (int(time.time()) - 60) * 1_000_000_000
        os.utime(path, ns=(past, past))
        settled = slc.file_signature(path)
        assert settled is not None and settled != VOLATILE
        # A fresh write lands inside the racy mtime window: VOLATILE, not a settled
        # signature — the same rule roster.store_signature applies to session stores.
        path.write_bytes(b"v2-longer")
        assert slc.file_signature(path) == VOLATILE


def test_reset_clears_every_instance():
    slc.PROJECTS_TREE.get_or_compute(("k",), (_sig(b"v"),), lambda: {"x": 1})
    slc.reset()
    assert not slc.PROJECTS_TREE._entries
