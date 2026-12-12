"""8915 v3 gateway-side gate: ``session_list_cache.observe_gate`` + surfaces (t_5e5c073d).

The stat of a profile's ``session_deltas.db`` is the ONLY session-store invalidation
the polled surfaces consult. Pinned here:

* first observation TRUNCATES before any cold read (startup ordering rule) — events
  committed while the gateway was down are already in ``state.db``; their tombstones
  are discarded, and events created AFTER the truncate survive to invalidate;
* a message storm leaves the signature byte-identical: ResponseCache serves with
  ZERO compute calls across the storm (the card's steady-state acceptance);
* a membership commit from ANY holder (here: a second StoreHolder, standing in for
  the CLI/worker process that shares the file) flips the signature: visible next poll;
* the consumer's own writes never read as an event (empty consumes never touch the
  file at all; the entry stays fresh across the racy window);
* a LOST tombstone (a write that never declared — the audit-drift case) is bounded by
  the backstop TTL and nothing worse;
* TTL 0 still bypasses everything (kill switch unchanged).
"""

from __future__ import annotations

import sqlite3

import pytest

from persistence.sqlite import deltas
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session
from tui_gateway import session_list_cache as slc


@pytest.fixture
def store(tmp_path):
    slc.reset()
    deltas._reset_writer_connections_for_tests()
    h = StoreHolder(tmp_path / "state.db")
    yield tmp_path, h
    h.close()
    slc.reset()
    deltas._reset_writer_connections_for_tests()


def _cache():
    return slc.ResponseCache(max_entries=8)


def test_first_observation_truncates_before_the_cold_read(store):
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "down-under", "cli")  # committed while the gateway was DOWN
    gate = deltas.gate_signature(db)
    assert gate is not None  # a tombstone is pending pre-startup
    sig1 = slc.observe_gate(db)  # first sight = gateway startup
    assert sig1 is not None
    # The startup truncate consumed the pre-startup tombstone: the cold scan that
    # follows includes that row anyway. A NEW event after the truncate must NEVER be
    # silently pending-and-invisible: either the signature moved, or observe_gate
    # consumed it inside the racy window (the cold scan in flight then already
    # includes its row — the ORDERING RULE). A tombstone left pending with an
    # unchanged signature would pin the entry until the backstop: that is the miss
    # this pins red. (A stat-VALUE assertion would be tick-fragile: this fs
    # quantizes mtime ~4 ms and same-tick commits read as unchanged.)
    create_session(h, "after-start", "cli")
    sig2 = slc.observe_gate(db)
    # Whether the signature moved (distinct stat tick) or stayed identical (same-tick
    # commit caught by the racy probe), the tombstone must NOT be silently pending.
    assert deltas.consume_deltas(db)[0] == []
    assert sig2 is not None


def test_storm_leaves_the_signature_and_the_cache_untouched(store):
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "chatty", "cli")
    append_message(h, session_id="chatty", role="user", content="first")
    cache = _cache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    sig = slc.observe_gate(db)
    assert cache.get_or_compute(("k",), sig, compute) == {"n": 1}
    for i in range(500):
        append_message(h, session_id="chatty", role="user", content=f"msg {i}")
        # every message even lands INSIDE the racy window of the previous one
    after = slc.observe_gate(db)
    assert after == sig
    assert cache.get_or_compute(("k",), after, compute) == {"n": 1}  # zero rebuilds


def test_membership_change_from_a_second_holder_is_visible_next_poll(store):
    """Two StoreHolders on one file = two writer processes (gateway + CLI drill)."""
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "first", "cli")
    sig1 = slc.observe_gate(db)
    second = StoreHolder(db)
    try:
        create_session(second, "from-the-cli", "cli")
    finally:
        second.close()
    sig2 = slc.observe_gate(db)
    assert sig2 != sig1


def test_consumers_own_writes_never_read_as_an_event(store):
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "one", "cli")  # tombstone pending
    sig1 = slc.observe_gate(db)  # consumes it (rewrites the file)
    sig2 = slc.observe_gate(db)  # inside the racy window: probe, no consume
    sig3 = slc.observe_gate(db)
    assert sig1 == sig2 == sig3


def test_lost_tombstone_is_bounded_by_the_backstop(store, monkeypatch):
    """A write whose site forgot its tap moves NOTHING at the gate — the entry serves
    stale — until the TTL backstop crosses. This is the ONLY staleness class the
    backstop exists for (audit drift), and it is bounded by exactly the TTL."""
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "visible", "cli")
    cache = _cache()
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 5.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    sig = slc.observe_gate(db)
    cache.get_or_compute(("k",), sig, compute)
    raw = sqlite3.connect(db)  # a writer that forgot its tap
    raw.execute(
        "INSERT INTO sessions (id, source, started_at, message_count) "
        "VALUES ('drifted', 'cli', 1, 0)"
    )
    raw.commit()
    raw.close()
    sig_after_drift = slc.observe_gate(db)
    assert sig_after_drift == sig  # gate blind (by design)
    assert cache.get_or_compute(("k",), sig_after_drift, compute) == {
        "n": 1
    }  # stale serve
    key, (stored_sig, payload, at) = next(iter(cache._entries.items()))
    cache._entries[key] = (stored_sig, payload, at - (5.0 + 0.1))  # TTL crossing
    assert cache.get_or_compute(("k",), sig_after_drift, compute) == {
        "n": 2
    }  # backstop


def test_kill_switch_ttl_zero_bypasses(store, monkeypatch):
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "one", "cli")
    cache = _cache()
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}  # never None: the cache does not store None

    sig = slc.observe_gate(db)
    cache.get_or_compute(("k",), sig, compute)
    cache.get_or_compute(("k",), sig, compute)
    assert calls == [1]
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)  # TTL 0 semantics: bypass
    cache.get_or_compute(("k",), sig, compute)
    assert calls == [1, 1]


def test_locked_gate_deferral_preserves_the_previous_signature(store):
    """A locked deltas DB mid-move must NOT be recorded as observed: returning the
    PREVIOUS signature keeps serving the fresh-enough entry, and the pending
    tombstone lands on the NEXT poll. (Recording the moved stat while deferring is
    the swallow-until-backstop bug this test reddens.)"""
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "one", "cli")
    sig1 = slc.observe_gate(db)  # consumes 'one'
    create_session(h, "two", "cli")  # a membership commit: tombstone pending
    blocker = sqlite3.connect(deltas.deltas_path_for(db), isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")  # lock the gate away from the poll
    try:
        sig2 = slc.observe_gate(db)
        assert sig2 == sig1  # serves the previous generation
    finally:
        blocker.execute("COMMIT")
        blocker.close()
    sig3 = slc.observe_gate(db)
    assert sig3 != sig1  # the deferred consume lands next poll


def test_consume_quiet_sweeps_a_tapper_that_lands_after_the_consume(store, monkeypatch):
    """A tombstone committing BETWEEN the consume's COMMIT and the gate re-stat is
    still in the table when the stat is recorded. _consume_quiet must sweep until
    quiet — otherwise the slipped id is invisible until the backstop TTL."""
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "now", "cli")
    from persistence.sqlite import deltas as deltas_mod

    real_consume = deltas_mod.consume_deltas
    scripted = {"n": 0}

    def _scripted(path):
        out = real_consume(path)
        scripted["n"] += 1
        if scripted["n"] == 1:
            # simulate: this tapper's state.db commit + tombstone commit both land
            # after our read+clear but before the caller's re-stat
            deltas_mod.tombstone_writes(path, ["slipped"])
        return out

    monkeypatch.setattr(deltas_mod, "consume_deltas", _scripted)
    ids, healthy = slc._consume_quiet(db)
    monkeypatch.undo()
    assert healthy is True and ids is not None
    assert sorted(ids) == ["now"]  # the first consume's ids
    assert scripted["n"] == 2  # the sweep re-consumed the slipped one
    assert deltas.consume_deltas(db)[0] == []  # table quiet: nothing for the next poll


def test_damage_marks_signature_changed_once(store):
    """A damaged deltas DB forces exactly one cold rebuild (healthy=False rides the
    signature); the repaired healthy signature differs, so the entry cannot silently
    carry the damaged-generation payload forward."""
    tmp, h = store
    db = tmp / "state.db"
    create_session(h, "one", "cli")
    slc.observe_gate(db)
    deltas.deltas_path_for(db).write_bytes(b"\x00not a database\xff" * 40)
    sig = slc.observe_gate(db)
    assert sig is not None and sig[-1] is False  # damaged generation: rebuild forced
    sig2 = slc.observe_gate(db)  # recreated clean
    assert sig2 is not None and sig2[-1] is True and sig2 != sig
