"""Per-session tombstone fan-out on the change watcher (t_b7739a48).

Evan's ruling: a session-list mutation fans a per-session event out to connected
clients so each refreshes THAT session's partial (a deleted session's partial
resolves to nothing — row removal is the whole update). TTL/poll stays the
backstop, never the primary. The source is the deltas DB's push queue (events
table), read by revision cursor — the cache gate's tombstone consume is untouched
and no path here ever asks a client for a full-list reload.

Real temp stores, real ``deltas`` taps; only the broadcast is captured. Laws
pinned: a boot that already sees a queued past seeds the cursor silently
(connect/resync owns the past) while a file that APPEARS after watching started
fans out from zero; a moved gate emits one ``session.changed`` per queued
session with its revision; the cache gate's consume neither creates nor kills a
fan-out; a deferred read retries next tick; a saturated page continues from the
cursor (no loss, no duplicate); an absent deltas file is watched without being
created; every served profile home is covered; pruning is rate-limited.
"""

from __future__ import annotations

import sqlite3

import pytest

from persistence.sqlite import deltas
from tui_gateway import server


@pytest.fixture(autouse=True)
def _isolate_watcher(tmp_path, monkeypatch):
    frames: list[tuple[str, dict]] = []
    monkeypatch.setattr(server, "_watcher_home", lambda: tmp_path / "home")
    monkeypatch.setattr(server, "_served_profile_homes", [])
    monkeypatch.setattr(server, "_session_event_state", {})
    monkeypatch.setattr(server, "_session_event_pruned_at", {})
    monkeypatch.setattr(
        server, "_broadcast_global_event",
        lambda event, payload=None, *, skip=frozenset(): frames.append((event, payload)))
    yield frames
    deltas._reset_writer_connections_for_tests()


def _home(tmp_path, name="home"):
    home = tmp_path / name
    home.mkdir(exist_ok=True)
    (home / "state.db").touch()
    return home


def _db(home):
    from persistence_assembly import profile_scope, store_location
    db = store_location(profile_scope(home=home))
    assert db is not None
    return db


class _Clock:
    """Ticks far enough apart that no interval ever gates a pass."""

    def __init__(self):
        self.t = iter(range(1_000_000, 1_000_100, 10))

    def tick(self):
        server._broadcast_session_events_if_changed(now=float(next(self.t)))


def test_boot_with_queued_past_seeds_silently_then_fans_out(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    deltas.tombstone_writes(db, ["before-boot"])  # queued BEFORE the watcher starts
    clock = _Clock()
    clock.tick()
    assert frames == []  # connect/resync owns the past: nothing replays
    deltas.tombstone_writes(db, ["deleted-now"])
    clock.tick()
    assert frames == [("session.changed", {"session_id": "deleted-now", "revision": 2})]
    clock.tick()
    assert len(frames) == 1  # no rebroadcast without a new event


def test_file_appearing_after_watch_start_fans_out_from_zero(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    clock = _Clock()
    clock.tick()  # watching before any tombstone DB exists
    deltas.tombstone_writes(_db(home), ["first-ever"])
    clock.tick()
    assert frames == [("session.changed", {"session_id": "first-ever", "revision": 1})]


def test_multi_session_mutation_is_one_revision_many_frames(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(_db(home), ["rot-parent", "rot-child"])  # one rotation
    clock.tick()
    assert [f[1]["session_id"] for f in frames] == ["rot-child", "rot-parent"]  # total order (rev, sid)
    assert len({f[1]["revision"] for f in frames}) == 1  # one mutation, one revision


def test_cache_gate_consume_neither_creates_nor_kills_a_fanout(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(db, ["gone"])
    assert deltas.consume_deltas(db) == (["gone"], True)  # the cache gate eats first
    clock.tick()  # the gate moved (its consume wrote the file), the QUEUE still holds it
    assert [f[1]["session_id"] for f in frames] == ["gone"]
    clock.tick()
    assert len(frames) == 1  # nothing new pending


def test_absent_deltas_file_is_watched_without_being_created(tmp_path, _isolate_watcher):
    home = _home(tmp_path)
    _Clock().tick()
    assert not deltas.deltas_path_for(_db(home)).exists()
    assert _isolate_watcher == []


def test_legacy_schema_moves_gate_without_fanning_anything(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    legacy = sqlite3.connect(str(deltas.deltas_path_for(db)))
    legacy.execute("CREATE TABLE deltas(session_id TEXT PRIMARY KEY)")
    legacy.commit()
    legacy.close()
    clock = _Clock()
    clock.tick()  # seeds: the events table opens empty and old writers never fill it
    legacy = sqlite3.connect(str(deltas.deltas_path_for(db)))
    legacy.execute("INSERT INTO deltas VALUES ('old-writer')")
    legacy.commit()
    legacy.close()
    clock.tick()
    assert frames == []  # old-code writer: sessions.changed (the list signal) still covers it


def test_deferred_read_keeps_state_and_retries_next_tick(tmp_path, _isolate_watcher, monkeypatch):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(db, ["held"])
    import persistence_assembly
    # Toggle, never monkeypatch.undo(): undo() reverts EVERY patch on this
    # function-scoped instance — including the autouse fixture's _watcher_home —
    # and the retry tick would watch the real Hermes home.
    blocked = {"v": True}
    real = persistence_assembly.read_session_delta_events
    monkeypatch.setattr(persistence_assembly, "read_session_delta_events",
                        lambda *a: None if blocked["v"] else real(*a))
    clock.tick()
    assert frames == []  # deferred: nothing recorded as seen
    blocked["v"] = False
    clock.tick()
    assert [f[1]["session_id"] for f in frames] == ["held"]


def test_deferred_first_sight_seed_retries_without_replaying_the_past(
        tmp_path, _isolate_watcher, monkeypatch):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    deltas.tombstone_writes(db, ["before-boot"])  # queued BEFORE the watcher starts
    import persistence_assembly
    blocked = {"v": True}
    real = persistence_assembly.session_delta_event_max_rev
    monkeypatch.setattr(persistence_assembly, "session_delta_event_max_rev",
                        lambda *a: None if blocked["v"] else real(*a))
    clock = _Clock()
    clock.tick()  # first sight DEFERRED: no state recorded, nothing broadcast
    assert frames == []
    assert server._session_event_state.get(str(db)) is None  # left UNSEEN, retried
    blocked["v"] = False
    clock.tick()  # seed succeeds: the past is swallowed silently
    assert frames == []  # a blind seed must NOT fabricate a zero cursor
    deltas.tombstone_writes(db, ["deleted-now"])
    clock.tick()
    assert frames == [("session.changed", {"session_id": "deleted-now", "revision": 2})]


def test_saturated_page_continues_from_the_cursor(tmp_path, _isolate_watcher):
    frames = _isolate_watcher
    home = _home(tmp_path)
    db = _db(home)
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(db, ["s1", "s2", "s3"])
    monkey_limit = server._SESSION_EVENT_LIMIT
    server._SESSION_EVENT_LIMIT = 2  # the mutation's three ids do not fit one page
    try:
        clock.tick()
        assert [f[1]["session_id"] for f in frames] == ["s1", "s2"]
        clock.tick()  # saturated: the pass is not marked seen -> continues
        assert [f[1]["session_id"] for f in frames] == ["s1", "s2", "s3"]
        clock.tick()
        assert len(frames) == 3  # drained: stable after the continuation
    finally:
        server._SESSION_EVENT_LIMIT = monkey_limit


def test_every_served_profile_home_is_watched(tmp_path, _isolate_watcher, monkeypatch):
    frames = _isolate_watcher
    home = _home(tmp_path)
    sibling = _home(tmp_path, "sibling")
    monkeypatch.setattr(server, "_served_profile_homes", [sibling])
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(_db(home), ["mine"])
    deltas.tombstone_writes(_db(sibling), ["theirs"])
    clock.tick()
    assert sorted(f[1]["session_id"] for f in frames) == ["mine", "theirs"]


def test_prune_hook_fires_once_per_interval(tmp_path, _isolate_watcher, monkeypatch):
    home = _home(tmp_path)
    db = _db(home)
    clock = _Clock()
    clock.tick()
    deltas.tombstone_writes(db, ["s1"])
    import persistence_assembly
    prunes = []
    monkeypatch.setattr(persistence_assembly, "prune_session_delta_events",
                        lambda *a, **k: prunes.append(k))
    clock.tick()  # the fan-out tick prunes
    clock.tick()  # gate quiet: no prune storm
    assert len(prunes) == 1
    assert prunes[0]["up_to_rev"] >= 1
