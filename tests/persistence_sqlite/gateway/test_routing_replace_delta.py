"""A whole-index routing save writes only its difference, in a fixed number of statements.

The save used to delete the scope and re-insert every route, one statement per route, inside the
store's writer transaction. CPython's sqlite3 releases the GIL around every step, so with CPU-busy
sibling threads each route cost a GIL handoff and a 10k-route save held the write lock for seconds
to tens of seconds (#156978, #159886). The contract is unchanged: keys absent from the save go,
retired routes are skipped and their keys returned, empty keys/entries are dropped, other scopes are
untouched. The one deliberate difference: a row the save does not change keeps its ``updated_at``.

Fork rows (65be77ea95, t_a02fffcd #375) keep the whole-index pins that first established this
contract: an unchanged save rewrites nothing, a changed entry rewrites only its own row, a key
leaving the index is deleted and reported, and the case a delta must not break — a fenced route is
still dropped even when its payload is unchanged ("unchanged" must never become "unchecked",
#156978 ``WriterMutexTimeout``). These run through the shared ``backend``/``scope_a`` fixtures.
"""

from __future__ import annotations

import json
import random
import threading
import time

import pytest

from persistence import ProfileScope
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.gateway._routes import ROUTE_FENCE_PREFIX, ROUTE_RETIRED_SQL, route_retired_params

NOW = 1_800_000_000.0
OLD = 1_700_000_000.0
SCOPE, OTHER = "/home/u/.hermes/sessions", ""


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)


@pytest.fixture
def open_store(tmp_path):
    """Open a fresh, empty store per call (each test leg gets its own state.db)."""
    scopes = [ProfileScope(profile_dir=tmp_path / f"p{i}", name=f"p{i}") for i in range(4)]
    backend = SQLiteBackend({s.hermes_home_key: tmp_path / f"p{i}.db" for i, s in enumerate(scopes)})
    pending = iter(scopes)
    try:
        yield lambda: backend.open(next(pending))
    finally:
        backend.close()


def _full_rewrite(store, entries, scope):
    """origin/main's save: DELETE the scope, INSERT every unretired route, report the keys left out."""
    rows = [{"scope": scope, "key": k, **route_retired_params(k, v, NOW)} for k, v in entries.items() if k and v]

    def _do(conn):
        conn.execute("DELETE FROM gateway_routing WHERE scope = ?", (scope,))
        conn.executemany("INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) "
                         "SELECT :scope, :key, :entry, :now WHERE NOT " + ROUTE_RETIRED_SQL, rows)
        kept = {r[0] for r in conn.execute("SELECT session_key FROM gateway_routing WHERE scope = ?", (scope,))}
        return {row["key"] for row in rows} - kept
    return store.holder()._execute_write(_do)


def _corpus(rng, size=80):
    """Sessions, retirement markers (scoped and unscoped), route fences (permanent, expiring, aged out),
    routing rows in the saved scope and another one, and a save mixing kept, changed, new, retired,
    dropped and empty pairs, over *size* routing keys."""
    ids = [f"s{i}" for i in range(60)]
    sessions = [(sid, "cli", OLD) for sid in rng.sample(ids, 30)]
    meta = [(f"gateway.retired_session.v1.{sid}",
             json.dumps({"retired_at": OLD, **({"own": "main"} if rng.random() < 0.5 else {})}))
            for sid in rng.sample(ids, 10)]
    for sid in rng.sample(ids, 12):
        fence = {"retired_at": rng.choice([OLD, NOW - 10]), **({"expires": True} if rng.random() < 0.5 else {})}
        meta.append((f"{ROUTE_FENCE_PREFIX}{rng.choice(['main', 'one'])}:{sid}", json.dumps(fence)))
    keys = [f"agent:{rng.choice(['main', 'one', 'two'])}:local:dm:k{i}" for i in range(size)]
    entry = {k: json.dumps({"session_id": rng.choice(ids), "v": rng.randrange(3)}) for k in keys}
    routing = [(SCOPE, k, entry[k], OLD) for k in rng.sample(keys, size * 5 // 8)]
    routing += [(OTHER, k, entry[k], OLD) for k in rng.sample(keys, size * 5 // 16)]  # same keys in two scopes
    save = {k: entry[k] if rng.random() < 0.6 else json.dumps({"session_id": rng.choice(ids), "v": 9})
            for k in rng.sample(keys, size * 11 // 16)}
    save[""] = entry[keys[0]]
    save[keys[-1]] = ""
    return (sessions, meta, routing), save, rng.sample(ids, 4)


def _seed(store, sessions, meta, routing):
    write = store.holder()._write_sql
    write("INSERT INTO sessions (id, source, started_at) VALUES (?, ?, ?)", sessions, many=True)
    write("INSERT INTO state_meta (key, value) VALUES (?, ?)", meta, many=True)
    write("INSERT INTO gateway_routing VALUES (?, ?, ?, ?)", routing, many=True)


def _table(store):
    return {(r[0], r[1]): (r[2], r[3]) for r in store.holder()._read_all("SELECT * FROM gateway_routing")}


def _entries(table):
    return {key: entry for key, (entry, _) in table.items()}


def _fence(store, ids):
    store.routing.fence_retired_routes(ids[:2], namespace="main")


def _sweep(store, ids):
    store.routing.sweep_routing_entries_for_sessions(ids[2:])


# --- Fork-side whole-index pins (65be77ea95): seeded through the public save, read back raw.
# The fork's helper was named `_seed`; upstream's `_seed` above writes a crafted corpus, so the
# fork one carries the name `_seed_index`. Bodies are the fork's verbatim.

def _entry(session_id: str) -> str:
    return json.dumps({"session_id": session_id})


def _seed_index(store, scope: str, count: int) -> dict[str, tuple[str, float]]:
    """Seed *count* routes through the public save, then read back payload + timestamp per key."""
    store.routing.replace_routing_entries(
        {f"agent:main:cron:job:{i}": _entry(f"s{i}") for i in range(count)}, routing_scope=scope)
    return _stored(store, scope)


def _stored(store, scope: str) -> dict[str, tuple[str, float]]:
    return {row["session_key"]: (row["entry_json"], row["updated_at"]) for row in store.holder()._read_all(
        "SELECT session_key, entry_json, updated_at FROM gateway_routing WHERE scope = ?", (scope,))}


# Two stores whose save spans three statement batches (5,000 routes each), kept/changed/retired on every side.
@pytest.mark.parametrize("seed,size", [(seed, 80) for seed in range(30)] + [(100, 16_000), (101, 16_000)])
def test_delta_save_lands_mains_table_and_return(open_store, seed, size):
    state, save, _ = _corpus(random.Random(seed), size)
    old, new = open_store(), open_store()
    for store in (old, new):
        _seed(store, *state)
    before = _table(new)

    assert new.routing.replace_routing_entries(save, routing_scope=SCOPE) == _full_rewrite(old, save, SCOPE)

    after = _table(new)
    assert _entries(after) == _entries(_table(old))
    # A row the save did not change keeps its stamp; only written rows carry the save's time.
    for key, (entry, stamp) in after.items():
        assert stamp == (before[key][1] if before.get(key, (None,))[0] == entry else NOW)


@pytest.mark.parametrize("seed", range(10))
def test_delta_save_under_concurrent_fence_and_sweep_lands_a_serial_order(open_store, seed):
    # A fence and a sweep racing the save from other threads: the outcome must be one of main's
    # serial orders (each verb is one write transaction, so nothing may interleave inside the save).
    state, save, ids = _corpus(random.Random(seed))
    live = open_store()
    _seed(live, *state)
    start = threading.Barrier(3)
    got = {}

    def run(name, fn):
        start.wait()
        got[name] = fn()
    threads = [threading.Thread(target=run, args=("save", lambda: live.routing.replace_routing_entries(
                   save, routing_scope=SCOPE))),
               threading.Thread(target=run, args=("racer", lambda: (_fence(live, ids), _sweep(live, ids))))]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join()

    outcomes = []
    for order in ([None, _fence, _sweep], [_fence, None, _sweep], [_fence, _sweep, None]):
        ref = open_store()
        _seed(ref, *state)
        returned = None
        for step in order:
            if step is None:
                returned = _full_rewrite(ref, save, SCOPE)
            else:
                step(ref, ids)
        outcomes.append((returned, _entries(_table(ref))))
    assert (got["save"], _entries(_table(live))) in outcomes


def test_sweep_keeps_a_route_a_save_repointed_after_the_sweep_read_it(open_store, monkeypatch):
    # The exact gap: the sweep has read a route naming the swept session, then a save re-points that
    # key at a live session before the sweep deletes. The live route must survive.
    store = open_store()
    key = "agent:main:telegram:dm:1"
    store.routing.replace_routing_entries({key: json.dumps({"session_id": "dead"})}, routing_scope=SCOPE)
    repo = type(store.routing)
    read = repo._routing_entries_for_sessions

    def read_then_repoint(self, ids):
        found = read(self, ids)
        store.routing.replace_routing_entries({key: json.dumps({"session_id": "live"})}, routing_scope=SCOPE)
        return found
    monkeypatch.setattr(repo, "_routing_entries_for_sessions", read_then_repoint)

    assert store.routing.sweep_routing_entries_for_sessions(["dead"]) == 0
    assert store.routing.load_routing_entries(routing_scope=SCOPE) == {key: json.dumps({"session_id": "live"})}


def test_save_round_trips_do_not_grow_with_the_index(open_store):
    # Statements started and rows fetched into Python during the save: each is a GIL handoff while
    # the write lock is held, so their number must not scale with the routes in the scope.
    store = open_store()
    conn = store.holder()._conn

    def trips(count):
        scope = f"scope-{count}"
        entries = {f"agent:main:local:dm:k{i}": json.dumps({"session_id": f"s{i}"}) for i in range(count)}
        store.routing.replace_routing_entries(entries, routing_scope=scope)
        entries["agent:main:local:dm:k0"] = json.dumps({"session_id": "moved"})
        seen = []
        factory = conn.row_factory
        conn.set_trace_callback(seen.append)
        conn.row_factory = lambda cursor, row: seen.append(row) or factory(cursor, row)
        try:
            store.routing.replace_routing_entries(entries, routing_scope=scope)
        finally:
            conn.set_trace_callback(None)
            conn.row_factory = factory
        return len(seen)

    assert trips(3_000) == trips(50)


def test_an_unchanged_save_rewrites_no_row(backend, scope_a):
    store = backend.open(scope_a)
    before = _seed_index(store, "work", 200)
    store.routing.replace_routing_entries(
        {key: payload for key, (payload, _) in before.items()}, routing_scope="work")
    assert _stored(store, "work") == before


def test_a_changed_entry_rewrites_only_its_own_row(backend, scope_a):
    store = backend.open(scope_a)
    before = _seed_index(store, "work", 200)
    changed = "agent:main:cron:job:7"
    store.routing.replace_routing_entries(
        {key: (_entry("s7-moved") if key == changed else payload) for key, (payload, _) in before.items()},
        routing_scope="work")
    after = _stored(store, "work")
    assert set(after) == set(before)
    assert after[changed][0] == _entry("s7-moved")
    assert after[changed][1] >= before[changed][1]
    # Every other row keeps payload and timestamp: they were never written.
    assert {key: row for key, row in after.items() if key != changed} == {
        key: row for key, row in before.items() if key != changed}


def test_a_key_leaving_the_index_is_deleted_and_reported(backend, scope_a):
    store = backend.open(scope_a)
    before = _seed_index(store, "work", 3)
    gone = "agent:main:cron:job:1"
    kept = {key: payload for key, (payload, _) in before.items() if key != gone}
    assert store.routing.replace_routing_entries(kept, routing_scope="work") == set()
    assert set(_stored(store, "work")) == set(kept)


def test_a_fence_drops_a_route_whose_payload_never_changed(backend, scope_a):
    # The delta must not turn "unchanged" into "unchecked": a fence landing between two saves still
    # retires the route on the next save, even though the payload the caller re-sends is identical.
    store = backend.open(scope_a)
    before = _seed_index(store, "work", 3)
    store.routing.fence_retired_routes(["s2"], namespace="main")
    skipped = store.routing.replace_routing_entries(
        {key: payload for key, (payload, _) in before.items()}, routing_scope="work")
    assert skipped == {"agent:main:cron:job:2"}
    assert "agent:main:cron:job:2" not in _stored(store, "work")
    assert store.routing.route_retired("agent:main:cron:job:2", _entry("s2")) is True
