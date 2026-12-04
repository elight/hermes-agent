"""``list_profiles_cached()``. single-flight plus a short TTL for polled roster callers.

``profiles.list`` runs on every client's 5s roster poll, and each pass resolves gateway
liveness for EVERY profile home (flock + /proc identity per home). Measured on the
2026-12-04 serve box that walk cost ~365-420 ms over 14 homes, uncached, so three
concurrent clients alone kept the 8-worker RPC pool saturated (deployed 050da3090a49).
The cached wrapper must therefore: collapse concurrent callers into ONE walk, serve
inside the TTL without walking, expire, be bypassable with ttl<=0, hand callers a list
they may sort/filter without poisoning the cache, and be droppable when a mutation
(create/delete/rename/meta write) makes the last walk stale.
"""
from __future__ import annotations

import threading
import time

import pytest

from hermes_cli import profiles as profiles_mod


@pytest.fixture(autouse=True)
def _clean_list_cache():
    profiles_mod.invalidate_profile_list_cache()
    yield
    profiles_mod.invalidate_profile_list_cache()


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
    go = lambda: results.append(profiles_mod.list_profiles_cached(ttl=5.0))

    t1 = threading.Thread(target=go)
    t2 = threading.Thread(target=go)
    t1.start()
    assert fake.entered.wait(5)
    t2.start()
    time.sleep(0.1)  # t2 must wait on the in-flight walk, not start its own
    fake.gate.set()
    t1.join(5)
    t2.join(5)

    assert fake.calls == [True]  # exactly one walk, always lazy for polled callers
    assert results == [["row1"], ["row1"]]


def test_second_call_inside_the_ttl_does_not_walk(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    first = profiles_mod.list_profiles_cached(ttl=30.0)
    second = profiles_mod.list_profiles_cached(ttl=30.0)

    assert fake.calls == [True]
    assert first == second == ["row1"]


def test_the_ttl_expires(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    profiles_mod.list_profiles_cached(ttl=0.05)
    profiles_mod.list_profiles_cached(ttl=0.05)  # inside
    time.sleep(0.06)
    third = profiles_mod.list_profiles_cached(ttl=0.05)

    assert len(fake.calls) == 2
    assert third == ["row2"]


def test_ttl_zero_bypasses_entirely(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    for _ in range(3):
        profiles_mod.list_profiles_cached(ttl=0)

    assert len(fake.calls) == 3


def test_invalidation_drops_the_entry(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    profiles_mod.list_profiles_cached(ttl=60.0)
    profiles_mod.invalidate_profile_list_cache()
    profiles_mod.list_profiles_cached(ttl=60.0)

    assert len(fake.calls) == 2


def test_callers_get_a_list_they_may_mutate(monkeypatch):
    fake = _FakeList()
    fake.gate.set()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    first: list = profiles_mod.list_profiles_cached(ttl=60.0)
    first.append("injected")
    first.clear()

    assert profiles_mod.list_profiles_cached(ttl=60.0) == ["row1"]


def test_a_mutation_during_a_walk_is_not_answered_with_a_recached_stale_row(monkeypatch):
    """create/delete/rename can land WHILE a walk is in flight. The walking caller may
    be answered from its own result, but the cache must not re-store a roster that a
    mutation already declared stale — the next caller must re-walk."""
    fake = _FakeList()
    monkeypatch.setattr(profiles_mod, "list_profiles", fake)

    results: list = []
    t1 = threading.Thread(target=lambda: results.append(
        profiles_mod.list_profiles_cached(ttl=60.0)))
    t1.start()
    assert fake.entered.wait(5)          # walk in flight
    profiles_mod.invalidate_profile_list_cache()  # mutation lands mid-walk
    fake.gate.set()
    t1.join(5)

    assert results == [["row1"]]          # walking caller still answered
    assert profiles_mod.list_profiles_cached(ttl=60.0) == ["row2"]  # re-walked, not stale
    assert len(fake.calls) == 2
