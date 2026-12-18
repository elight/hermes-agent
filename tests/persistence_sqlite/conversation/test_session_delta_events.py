"""Per-session event queue beside the tombstones (t_b7739a48: push, not TTL).

Evan's ruling: a session-list mutation must make connected clients refresh THAT
session's partial immediately — not wait on a poll. The tombstone table cannot
carry that push: it is a read+clear queue with exactly ONE consumer (the
session-list cache gate), and the watcher must not race it. So every tap writes
a SECOND, non-destructive table in the same transaction::

    events(session_id TEXT PRIMARY KEY, rev INTEGER NOT NULL, ts INTEGER NOT NULL)

The gateway's change watcher reads it by revision cursor (SELECT only, never a
delete on the read path); pruning keeps the newest row so ``rev`` never regresses.
Law pinned here:

1. every list-visible mutation lands an event row with a revision, alongside
   its tombstone; message traffic lands NEITHER;
2. one mutation = one revision; a re-tombstoned session keeps ONE row at the
   newest rev (latest-wins);
3. the cache gate's consume clears ``deltas`` but NEVER the ``events`` rows
   (two consumers, one writer transaction, zero race);
4. reads are by cursor, ordered, limit-capped, and DEFER (None) on a lock —
   a reader never damages the DB it watches;
5. the truncate (startup ordering rule) leaves events intact; prune never
   drops the newest row and never drops a young row.
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from persistence.sqlite import deltas
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import (
    create_session,
    delete_session,
    set_session_pinned,
)


@pytest.fixture
def holder(tmp_path):
    h = StoreHolder(tmp_path / "state.db")
    yield h
    h.close()
    deltas._reset_writer_connections_for_tests()


def _events(h: StoreHolder, after: tuple[int, str] = (0, ""), limit: int = 256):
    rows = deltas.read_delta_events(h.db_path, after, limit)
    assert rows is not None  # a fresh unlocked DB never defers
    return rows


# ── 1. mutations land events; messages do not ────────────────────────────────


def test_create_and_delete_land_event_rows_with_revisions(holder):
    create_session(holder, "s1", "cli")
    assert _events(holder) == [("s1", 1)]
    delete_session(holder, "s1", media_root="/tmp/does-not-matter")
    assert _events(holder, after=(1, "")) == [("s1", 2)]
    assert _events(holder) == [("s1", 2)]  # latest-wins: one row per session


def test_message_traffic_lands_no_events(holder):
    create_session(holder, "s1", "cli")
    for i in range(50):
        append_message(holder, session_id="s1", role="user", content=f"m{i}")
    assert sorted(sid for sid, _ in _events(holder)) == ["s1"]  # create only


# ── 2. one revision per mutation, monotonic across mutations ─────────────────


def test_revisions_are_monotonic_across_sessions(holder):
    create_session(holder, "a", "cli")
    create_session(holder, "b", "cli")
    set_session_pinned(holder, "b", True)
    rows = _events(holder)  # ordered by rev; exact rev counts per mutation are the
    assert [sid for sid, _ in rows] == ["a", "b"]  # mutation-audit family's contract
    assert rows[0][1] == 1 and rows[1][1] > rows[0][1]  # a first, b later, one row each
    assert deltas.max_delta_event_rev(holder.db_path) == rows[1][1]  # b latest-wins


# ── 3. the two consumers never eat each other's queue ────────────────────────


def test_cache_gate_consume_leaves_events_intact(holder):
    create_session(holder, "s1", "cli")
    ids, healthy = deltas.consume_deltas(holder.db_path)
    assert healthy and ids == ["s1"]  # the gate ate its queue...
    assert deltas.consume_deltas(holder.db_path) == ([], True)
    # ...the push queue is untouched: the watcher still sees the event.
    assert _events(holder) == [("s1", 1)]


def test_truncate_leaves_events_intact(holder):
    create_session(holder, "s1", "cli")
    deltas.truncate_deltas(holder.db_path)  # the STARTUP ORDERING RULE pass
    assert deltas.consume_deltas(holder.db_path)[0] == []  # tombstones cleared
    assert _events(holder) == [("s1", 1)]  # events survive (connect/resync owns the past)


# ── 4. cursor reads: ordered, capped, deferring ──────────────────────────────


def test_read_events_is_ordered_and_limit_capped(holder):
    for sid in ("c", "a", "b", "d"):
        create_session(holder, sid, "cli")
    assert _events(holder, limit=2) == [("c", 1), ("a", 2)]
    # resume = the LAST ROW READ (rev, sid) pair, not "after rev N"
    assert _events(holder, after=(2, "a")) == [("b", 3), ("d", 4)]


def test_a_page_splitting_a_shared_revision_continues_exactly(holder):
    # One rotation = one revision shared by parent+child+... : a LIMIT page that
    # cuts inside a revision must resume the SAME revision by session id.
    deltas.tombstone_writes(holder.db_path, ["s1", "s2", "s3"])
    page1 = _events(holder, limit=2)
    assert page1 == [("s1", 1), ("s2", 1)]
    assert _events(holder, after=(1, "s2")) == [("s3", 1)]  # no loss, no duplicate


def test_read_events_defers_on_a_lock(tmp_path):
    db = tmp_path / "state.db"
    deltas_path = deltas.deltas_path_for(db)
    deltas.tombstone_writes(db, ["s1"])
    blocker = sqlite3.connect(str(deltas_path), timeout=0.1)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        assert deltas.read_delta_events(db, (0, ""), 256) is None  # deferred, nothing lost
        assert deltas.max_delta_event_rev(db) is None
    finally:
        blocker.rollback()
        blocker.close()
    assert deltas.read_delta_events(db, (0, ""), 256) == [("s1", 1)]  # readable again


# ── 5. prune keeps the monotonicity anchor and young rows ────────────────────


def test_prune_keeps_newest_and_young_rows(tmp_path):
    db = tmp_path / "state.db"
    deltas.tombstone_writes(db, ["old1", "old2"])
    now_ns = time.time_ns()
    conn = sqlite3.connect(str(deltas.deltas_path_for(db)))
    conn.execute("UPDATE events SET ts = ? WHERE session_id LIKE 'old%'", (now_ns - 72 * 3_600**2 * 10**9,))
    conn.commit()
    conn.close()
    deltas.tombstone_writes(db, ["young"])
    rows = _events_path(db)
    assert deltas.max_delta_event_rev(db) == rows[-1][1]
    deltas.prune_delta_events(db, up_to_rev=3, older_than_ns=now_ns - 24 * 3_600**2 * 10**9)
    assert _events_path(db) == [("young", 2)]  # old rows gone, newest stays


def test_prune_never_drops_the_newest_row_even_if_stale(tmp_path):
    db = tmp_path / "state.db"
    deltas.tombstone_writes(db, ["only"])
    conn = sqlite3.connect(str(deltas.deltas_path_for(db)))
    conn.execute("UPDATE events SET ts = 1")  # ancient
    conn.commit()
    conn.close()
    deltas.prune_delta_events(db, up_to_rev=1, older_than_ns=time.time_ns())
    assert _events_path(db) == [("only", 1)]  # rev anchor stays: rev cannot regress


# ── schema: old (deltas-only) files self-migrate under the new tap ───────────


def test_pre_events_schema_self_migrates_on_the_next_tap(tmp_path):
    db = tmp_path / "state.db"
    deltas_path = deltas.deltas_path_for(db)
    legacy = sqlite3.connect(str(deltas_path))
    legacy.execute("CREATE TABLE deltas(session_id TEXT PRIMARY KEY)")  # the 8915 v3 schema
    legacy.execute("INSERT INTO deltas VALUES ('pending-from-old-code')")
    legacy.commit()
    legacy.close()
    deltas.tombstone_writes(db, ["after-deploy"])
    consumed = deltas.consume_deltas(db)[0]
    assert consumed is not None and sorted(consumed) == ["after-deploy", "pending-from-old-code"]
    assert _events_path(db) == [("after-deploy", 1)]  # migrated + queued


def _events_path(db, after: tuple[int, str] = (0, "")):
    rows = deltas.read_delta_events(db, after, 256)
    assert rows is not None
    return rows
