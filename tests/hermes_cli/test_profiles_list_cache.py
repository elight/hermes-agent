"""``list_profiles_cached()``. single-flight plus a short TTL for polled roster callers.

``profiles.list`` runs on every client's 5s roster poll, and each pass resolves gateway
liveness for EVERY profile home (flock + /proc identity per home). Measured on the
2026-12-04 serve box that walk cost ~365-420 ms over 14 homes, uncached, so three
concurrent clients alone kept the 8-worker RPC pool saturated (deployed 050da3090a49).
The cached wrapper must therefore: collapse concurrent callers into ONE walk, serve
inside the TTL without walking, expire, be bypassable with ttl<=0, hand callers a list
they may sort/filter without poisoning the cache, and be droppable when a mutation
(create/delete/rename/meta write) makes the last walk stale.

The fake walk stays patched onto the ``hermes_cli.profiles`` facade: that is the seam
production code reaches through (``roster_cache._walk`` late-imports the facade).
"""
from __future__ import annotations

import threading

import pytest

from hermes_cli import profiles as profiles_mod
from hermes_cli.profiles import roster_cache


class _Clock:
    """Monotonic clock the test advances by hand — TTL expiry without wall-clock waits."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _clean_list_cache():
    roster_cache.invalidate_profile_list_cache()
    yield
    roster_cache.invalidate_profile_list_cache()


class _FakeList:
    """Counts underlying walks; blocks each walk on a gate the test controls."""

    def __init__(self):
        self.calls: list[bool] = []
        self.entered = threading.Event()
        self.gate = threading.Event()

    def __call__(self, *, lazy_skill_count: bool = False):
        self.calls.append(lazy_skill_count)
        self.entered.set()
        self.gate.wait(5)
        return [f"row{len(self.calls)}"]


def test_concurrent_callers_trigger_one_walk(monkeypatch):
    fake = _FakeList()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    results: list = []
    go = lambda: results.append(roster_cache.list_profiles_cached(ttl=5.0))

    t1 = threading.Thread(target=go)
    t2 = threading.Thread(target=go)
    t1.start()
    assert fake.entered.wait(5)  # t1 owns the walk; t2 arrives into a busy cache
    t2.start()
    fake.gate.set()
    t1.join(5)
    t2.join(5)
    assert not t1.is_alive() and not t2.is_alive()

    # Exactly one walk, always lazy for polled callers. A cache that let t2 start its
    # own walk would show two entries here no matter how the threads were scheduled.
    assert fake.calls == [True]
    assert results == [["row1"], ["row1"]]


def test_second_call_inside_the_ttl_does_not_walk(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    first = roster_cache.list_profiles_cached(ttl=30.0)
    second = roster_cache.list_profiles_cached(ttl=30.0)

    assert fake.calls == [True]
    assert first == second == ["row1"]


def test_the_ttl_expires(monkeypatch):
    """Expiry is driven by a fake clock, not by sleeping: the TTL contract is about
    monotonic time, so the test advances exactly that."""
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)
    clock = _Clock()
    monkeypatch.setattr(roster_cache, "time", clock)

    roster_cache.list_profiles_cached(ttl=0.05)     # walks, caches until t=0.05
    roster_cache.list_profiles_cached(ttl=0.05)     # inside the TTL: no walk
    assert len(fake.calls) == 1
    clock.advance(0.06)                             # past the deadline
    third = roster_cache.list_profiles_cached(ttl=0.05)

    assert len(fake.calls) == 2
    assert third == ["row2"]


def test_ttl_zero_bypasses_entirely(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    for _ in range(3):
        roster_cache.list_profiles_cached(ttl=0)

    assert len(fake.calls) == 3


def test_invalidation_drops_the_entry(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    roster_cache.list_profiles_cached(ttl=60.0)
    roster_cache.invalidate_profile_list_cache()
    roster_cache.list_profiles_cached(ttl=60.0)

    assert len(fake.calls) == 2


def test_callers_get_a_list_they_may_mutate(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    first: list = roster_cache.list_profiles_cached(ttl=60.0)
    first.append("injected")
    first.clear()

    assert roster_cache.list_profiles_cached(ttl=60.0) == ["row1"]


def test_a_mutation_during_a_walk_is_not_answered_with_a_recached_stale_row(monkeypatch):
    """create/delete/rename can land WHILE a walk is in flight. The walking caller may
    be answered from its own result, but the cache must not re-store a roster that a
    mutation already declared stale — the next caller must re-walk."""
    fake = _FakeList()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    results: list = []
    t1 = threading.Thread(target=lambda: results.append(
        roster_cache.list_profiles_cached(ttl=60.0)))
    t1.start()
    assert fake.entered.wait(5)          # walk in flight
    roster_cache.invalidate_profile_list_cache()  # mutation lands mid-walk
    fake.gate.set()
    t1.join(5)

    assert results == [["row1"]]          # walking caller still answered
    assert roster_cache.list_profiles_cached(ttl=60.0) == ["row2"]  # re-walked, not stale
    assert len(fake.calls) == 2
