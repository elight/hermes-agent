"""``subagent.roster``: the sessionless, profile-scoped feed the Desktop sidebar hydrates from."""

import json
import threading

import pytest


@pytest.fixture()
def roster(monkeypatch, tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    from agent.subagents import registry as reg
    from tui_gateway import server

    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "parent-a", "tui")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(reg, "_active_subagents", {})
    monkeypatch.setattr(reg, "_active_subagents_lock", threading.RLock())

    def call():
        resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "subagent.roster", "params": {}})
        return {e["session_id"]: e for e in resp["result"]["sessions"]}

    yield reg._active_subagents, call
    db.close()


def test_roster_reports_live_children_without_an_attached_session(roster):
    """A conversation nobody has open (no live session record, no transport) still reports its running
    top-level children, so its sidebar row can light up after a reload."""
    active, call = roster
    active["c1"] = {"subagent_id": "c1", "depth": 0, "owner_agent_session_id": "parent-a", "status": "running"}
    active["c2"] = {"subagent_id": "c2", "depth": 0, "owner_agent_session_id": "parent-a", "status": "running"}
    active["g1"] = {"subagent_id": "g1", "depth": 1, "owner_agent_session_id": "child-x", "status": "running"}

    assert call() == {"parent-a": {"session_id": "parent-a", "subagents": 2, "background": 0}}


def test_roster_omits_conversations_stored_in_another_profile(roster):
    """One process serves several profiles: a child whose conversation is not in the requested
    profile's state.db is never reported, so its session id does not leak across profiles."""
    active, call = roster
    active["c1"] = {"subagent_id": "c1", "depth": 0, "owner_agent_session_id": "other-profile-sid"}

    assert json.dumps(call()) == "{}"


def test_roster_resolves_a_background_process_route_key_to_its_stored_conversation(roster, monkeypatch):
    """On the gateway path a ``terminal(background=true)`` process carries the conversation's ROUTE
    (``agent:main:local:dm:...``) as its ``session_key``, not the stored id; the roster still reports it
    under the stored conversation that route belongs to, so a background-only row lights after a reload."""
    from tests.fixtures.storage_seed import seed_session
    from terminal_backends.process_registry import ProcessSession, process_registry
    from tui_gateway import server

    _, call = roster
    route = "agent:main:local:dm:desktop-chat-1"
    seed_session(server._get_db(), "local-abc123", "local", session_key=route)
    proc = ProcessSession(id="proc_route", command="sleep 90", session_key=route)
    monkeypatch.setattr(process_registry, "list_sessions", lambda **_: [{"session_id": proc.id}])
    monkeypatch.setattr(process_registry, "get", lambda pid: proc if pid == proc.id else None)

    assert call() == {"local-abc123": {"session_id": "local-abc123", "subagents": 0, "background": 1}}


def _counting_facade(monkeypatch, store, attr, names):
    """Wrap ``store.<attr>.<name>`` verbs with call counters; returns the counter dict."""
    facade = getattr(store, attr)
    counts = dict.fromkeys(names, 0)

    def wrap(name):
        real = getattr(facade, name)

        def counted(*args, **kwargs):
            counts[name] += 1
            return real(*args, **kwargs)
        return counted

    for name in names:
        monkeypatch.setattr(facade, name, wrap(name))
    return counts


def test_roster_resolves_stored_owners_in_one_batched_read(roster, monkeypatch):
    """A swarm of live children costs ONE batched store read per poll, not one point lookup per child.

    ``subagent.roster`` is the app-wide sidebar poll (every client, every tick); the fleet p95 of
    4.5 s was this handler doing one sequential ``sessions.get`` per live-work owner per poll
    (t_984868ae). Deduped owner ids must resolve through ``sessions.get_many`` — one read per
    chunk — with identical membership semantics (present-in-store = ours)."""
    from tests.fixtures.storage_seed import seed_session

    active, call = roster
    store = roster_store(monkeypatch)
    for i in range(40):
        seed_session(store, f"parent-{i}", "tui")
    counts = _counting_facade(monkeypatch, store, "sessions", ["get", "get_many"])
    for i in range(200):
        active[f"c{i}"] = {"subagent_id": f"c{i}", "depth": 0,
                           "owner_agent_session_id": f"parent-{i % 40}", "status": "running"}

    rows = call()

    assert len(rows) == 40 and all(r["subagents"] == 5 for r in rows.values())
    assert counts["get"] == 0, f"per-owner point lookups per poll: {counts['get']}"
    assert counts["get_many"] == 1, f"expected one batched read for 40 deduped ids, got {counts['get_many']}"


def roster_store(monkeypatch):
    from tui_gateway import server

    return server._get_db()


def test_roster_dedupes_route_resolutions(roster, monkeypatch):
    """Background processes sharing a route resolve to their conversation ONCE per poll.

    Route recovery (``latest_session_for_peer``) is the heavy peer-recovery query; the live-work
    list repeats routes whenever several processes belong to one conversation, so the per-distinct-
    route cost must be one lookup per poll, not one per owner."""
    from tests.fixtures.storage_seed import seed_session
    from terminal_backends.process_registry import ProcessSession, process_registry
    from tui_gateway import server

    _, call = roster
    store = server._get_db()
    routes = [f"agent:main:local:dm:chat-{i}" for i in range(3)]
    for i, route in enumerate(routes):
        seed_session(store, f"local-sid{i}", "local", session_key= route)
    procs = {}
    for i in range(30):
        pid = f"proc{i}"
        procs[pid] = ProcessSession(id=pid, command="sleep 90", session_key=routes[i % 3])
    monkeypatch.setattr(process_registry, "list_sessions", lambda **_: [{"session_id": k} for k in procs])
    monkeypatch.setattr(process_registry, "get", procs.get)
    counts = _counting_facade(monkeypatch, store, "routing", ["latest_session_for_peer"])

    rows = call()

    assert {sid: r["background"] for sid, r in rows.items()} == {
        "local-sid0": 10, "local-sid1": 10, "local-sid2": 10}
    assert counts["latest_session_for_peer"] == 3, (
        f"one route lookup per distinct route per poll expected, got {counts['latest_session_for_peer']}")


def test_roster_batches_are_chunked_under_the_sqlite_variable_budget(roster, monkeypatch):
    """More deduped owner ids than one chunk: every id still resolves, and the reads stay bounded."""
    from tests.fixtures.storage_seed import seed_session
    from tui_gateway import server

    active, call = roster
    store = server._get_db()
    n = 1200
    for i in range(n):
        seed_session(store, f"parent-{i}", "tui")
    counts = _counting_facade(monkeypatch, store, "sessions", ["get", "get_many"])
    for i in range(n):
        active[f"c{i}"] = {"subagent_id": f"c{i}", "depth": 0,
                           "owner_agent_session_id": f"parent-{i}", "status": "running"}

    rows = call()

    assert len(rows) == n and all(r["subagents"] == 1 for r in rows.values())
    assert counts["get"] == 0
    assert counts["get_many"] == 2, "1200 ids must split into bounded chunks (budget 1000/read)"
