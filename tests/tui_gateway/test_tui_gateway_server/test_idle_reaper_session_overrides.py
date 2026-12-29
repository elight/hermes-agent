"""Idle-session reaping and periodic trim, session model overrides recorded/reset at build time."""
import threading
import time
import types
import pytest
from tui_gateway import server

from ._helpers import (
    _idle_evictable_session,
    _periodic_trim_calls,
    _session,
)


def test_session_is_evictable_when_idle_dead_and_quiescent(monkeypatch):
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    now = time.time()
    assert server._session_is_evictable("s", _idle_evictable_session(now), now) is True


def test_session_not_evictable_violating_each_exemption(monkeypatch):
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    now = time.time()
    live_transport = type("T", (), {"_closed": False})()

    running = _idle_evictable_session(now) | {"running": True}
    assert server._session_is_evictable("s", running, now) is False

    starting = _idle_evictable_session(now)
    starting["agent_ready"] = threading.Event()  # not set -> still starting
    assert server._session_is_evictable("s", starting, now) is False

    on_socket = _idle_evictable_session(now) | {"transport": live_transport}
    assert server._session_is_evictable("s", on_socket, now) is False

    recent = _idle_evictable_session(now) | {"last_active": now}
    assert server._session_is_evictable("s", recent, now) is False

    young = _idle_evictable_session(now) | {"created_at": now}
    assert server._session_is_evictable("s", young, now) is False

    # Pending input request, even when everything else looks idle.
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "input")
    assert server._session_is_evictable("s", _idle_evictable_session(now), now) is False


def test_reap_idle_sessions_closes_only_evictable(monkeypatch):
    closed = []
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    monkeypatch.setattr(
        server, "_close_session_by_id",
        lambda sid, *, end_reason, predicate=None: closed.append((sid, end_reason)),
    )
    now = time.time()
    server._sessions.clear()
    server._sessions["stale"] = _idle_evictable_session(now)
    server._sessions["fresh"] = _idle_evictable_session(now) | {"last_active": now}
    try:
        server._reap_idle_sessions()
        assert closed == [("stale", "idle_timeout")]
    finally:
        server._sessions.clear()


def test_periodic_trim_deferred_while_a_session_is_busy_or_attached(monkeypatch):
    """The gen-2 collect + malloc_trim stalls the loop for its whole duration (#58576): it must not run
    while any session is mid-turn or still holds a live client, whatever the other sessions look like."""
    calls = _periodic_trim_calls(monkeypatch)
    now = time.time()
    live = types.SimpleNamespace(_closed=False)
    for busy in ({"running": True}, {"transport": live}):
        server._sessions.clear()
        server._sessions["idle"] = _idle_evictable_session(now)
        server._sessions["busy"] = _idle_evictable_session(now) | busy
        try:
            server._reap_idle_sessions()
            assert calls == [], busy
        finally:
            server._sessions.clear()


def test_periodic_trim_runs_once_every_session_is_quiescent(monkeypatch):
    """Every quiescent scan trims, even with no victims: no sessions at all, or only recent (not yet
    TTL-evictable) sessions that are detached and idle."""
    calls = _periodic_trim_calls(monkeypatch)
    now = time.time()
    for sessions in ({}, {"parked": _idle_evictable_session(now) | {"last_active": now, "created_at": now}}):
        calls.clear()
        server._sessions.clear()
        server._sessions.update(sessions)
        try:
            server._reap_idle_sessions()
            assert len(calls) == 1, sessions
        finally:
            server._sessions.clear()


def test_turn_completion_trim_skips_while_another_session_is_running(monkeypatch):
    """Only OTHER sessions gate the post-turn trim: a sole session trims at every turn end; a second in-flight turn defers it (#58576)."""
    calls = _periodic_trim_calls(monkeypatch)
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    now = time.time()
    own = _idle_evictable_session(now) | {"running": True, "transport": types.SimpleNamespace(_closed=False)}
    server._sessions.clear()
    server._sessions["own"] = own
    try:
        server._post_turn_housekeeping("own", own, server._TurnRun(agent=None, one_turn_restore=None, terminal_callback=None, receipt_committed=True))
        assert len(calls) == 1

        calls.clear()
        server._sessions["other"] = _idle_evictable_session(now) | {"running": True}
        server._post_turn_housekeeping("own", own, server._TurnRun(agent=None, one_turn_restore=None, terminal_callback=None, receipt_committed=True))
        assert calls == []
    finally:
        server._sessions.clear()


def test_reap_idle_sessions_logs_trim_failure(monkeypatch, caplog):
    from hermes_cli import mem_trim

    _periodic_trim_calls(monkeypatch)
    monkeypatch.setattr(mem_trim, "trim_memory", lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    server._sessions.clear()
    try:
        with caplog.at_level("DEBUG", logger="tui_gateway.server"):
            server._reap_idle_sessions()
        assert "boom" in caplog.text
    finally:
        server._sessions.clear()


def test_ttl_reaper_spares_session_with_active_delegation(monkeypatch):
    from tools import async_delegation

    closed = []
    delegation_id = "deleg_ttl_reaper_test"
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    monkeypatch.setattr(server, "_enforce_session_cap", lambda: None)
    monkeypatch.setattr(server, "_reclaim_orphaned_leases", lambda: None)
    monkeypatch.setattr(
        server,
        "_close_session_by_id",
        lambda sid, *, end_reason, predicate=None: closed.append((sid, end_reason)),
    )
    now = time.time()
    server._sessions.clear()
    server._sessions["delegating-ttl"] = _idle_evictable_session(now)
    with async_delegation._records_lock:
        async_delegation._records[delegation_id] = {
            "status": "running",
            "origin_ui_session_id": "delegating-ttl",
        }

    try:
        server._reap_idle_sessions()
        assert closed == []
    finally:
        server._sessions.clear()
        with async_delegation._records_lock:
            async_delegation._records.pop(delegation_id, None)


def test_lru_reaper_spares_active_delegation_and_evicts_idle_peer(monkeypatch):
    from tools import async_delegation

    closed = []
    delegation_id = "deleg_lru_reaper_test"
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    monkeypatch.setattr(server, "_max_live_sessions", lambda: 1)
    monkeypatch.setattr(
        server,
        "_close_session_by_id",
        lambda sid, *, end_reason, predicate=None: closed.append((sid, end_reason)),
    )
    now = time.time()
    server._sessions.clear()
    server._sessions["delegating-lru"] = _idle_evictable_session(now) | {
        "last_active": now - 20 * 3600
    }
    server._sessions["idle-peer"] = _idle_evictable_session(now)
    with async_delegation._records_lock:
        async_delegation._records[delegation_id] = {
            "status": "running",
            "origin_ui_session_id": "delegating-lru",
        }

    try:
        server._enforce_session_cap()
        assert closed == [("idle-peer", "lru_evict")]
    finally:
        server._sessions.clear()
        with async_delegation._records_lock:
            async_delegation._records.pop(delegation_id, None)


def test_ttl_reaper_revalidates_session_before_teardown(monkeypatch):
    closed = []
    calls = {"count": 0}
    live_transport = type("T", (), {"_closed": False})()
    original_is_evictable = server._session_is_evictable
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    monkeypatch.setattr(server, "_enforce_session_cap", lambda: None)
    monkeypatch.setattr(server, "_reclaim_orphaned_leases", lambda: None)
    monkeypatch.setattr(
        server,
        "_teardown_session",
        lambda session, *, end_reason: closed.append((session, end_reason)),
    )

    def _reattach_after_scan(sid, session, now):
        calls["count"] += 1
        evictable = original_is_evictable(sid, session, now)
        if calls["count"] == 1:
            session["transport"] = live_transport
        return evictable

    monkeypatch.setattr(server, "_session_is_evictable", _reattach_after_scan)
    now = time.time()
    server._sessions.clear()
    server._sessions["ttl-race"] = _idle_evictable_session(now)

    try:
        server._reap_idle_sessions()
        assert server._sessions["ttl-race"]["transport"] is live_transport
        assert calls["count"] == 2
        assert closed == []
    finally:
        server._sessions.clear()


def test_lru_reaper_revalidates_and_tries_next_candidate(monkeypatch):
    closed = []
    live_transport = type("T", (), {"_closed": False})()
    original_is_evictable = server._session_is_lru_evictable
    monkeypatch.setattr(server, "_session_pending_kind", lambda sid: "")
    monkeypatch.setattr(server, "_max_live_sessions", lambda: 1)
    monkeypatch.setattr(
        server,
        "_teardown_session",
        lambda session, *, end_reason: closed.append((session, end_reason)),
    )

    def _reattach_oldest_after_scan(sid, session):
        evictable = original_is_evictable(sid, session)
        if sid == "lru-race" and session.get("transport") is server._detached_ws_transport:
            session["transport"] = live_transport
        return evictable

    monkeypatch.setattr(server, "_session_is_lru_evictable", _reattach_oldest_after_scan)
    now = time.time()
    server._sessions.clear()
    server._sessions["lru-race"] = _idle_evictable_session(now) | {
        "last_active": now - 20 * 3600
    }
    server._sessions["idle-peer"] = _idle_evictable_session(now)

    try:
        server._enforce_session_cap()
        assert server._sessions["lru-race"]["transport"] is live_transport
        assert "idle-peer" not in server._sessions
        assert [reason for _session, reason in closed] == ["lru_evict"]
    finally:
        server._sessions.clear()


def test_session_create_records_ui_model_as_session_override(monkeypatch):
    """The desktop composer owns its model as plain UI state and ships it on
    session.create. The gateway must record it as a PER-SESSION override (built
    into the agent), never a global config write — picking a model for a new chat
    must not mutate the profile default.
    """
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    # Don't run the real deferred build in this storage-focused test.
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    try:
        resp = server._methods["session.create"](
            "r1",
            {
                "cols": 80,
                "model": "claude-sonnet-4.6",
                "provider": "anthropic",
                "reasoning_effort": "high",
                "fast": True,
            },
        )
        sid = resp["result"]["session_id"]
        sess = server._sessions[sid]
        assert sess["model_override"] == {"model": "claude-sonnet-4.6", "provider": "anthropic"}
        assert sess["create_reasoning_override"] is not None
        assert sess["create_service_tier_override"] == "priority"
        # The immediate response reflects the override (not the global default) so
        # the client never clobbers its sticky pick before the build lands.
        assert resp["result"]["info"]["model"] == "claude-sonnet-4.6"
        assert resp["result"]["info"]["provider"] == "anthropic"

        # Explicit false is not the same as omission: it must suppress a Fast
        # profile default for this session's first request.
        normal = server._methods["session.create"](
            "r2", {"cols": 80, "fast": False}
        )
        normal_sess = server._sessions[normal["result"]["session_id"]]
        assert normal_sess["create_service_tier_override"] == ""

        # No knobs → no overrides; the session builds from the profile default.
        plain = server._methods["session.create"]("r3", {"cols": 80})
        plain_sess = server._sessions[plain["result"]["session_id"]]
        assert plain_sess["model_override"] is None
        assert plain_sess["create_reasoning_override"] is None
        assert plain_sess["create_service_tier_override"] is None
    finally:
        server._sessions.clear()


@pytest.mark.parametrize("service_tier_override", ["priority", ""])
def test_start_agent_build_passes_session_model_override(
    monkeypatch, service_tier_override
):
    """A model staged on the session (e.g. by session.create from the desktop
    composer) must reach _make_agent so the first build runs on it directly —
    no global config, no build-then-switch.
    """
    captured = {}

    class FakeWorker:
        def __init__(self, *_a, **_k):
            pass

        def close(self):
            pass

    def fake_make_agent(sid, key, session_id=None, session_db=None, **kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(model="claude-sonnet-4.6")

    monkeypatch.setattr(
        server, "_set_session_context", lambda target, cwd=None: []
    )
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    monkeypatch.setattr(server, "_make_agent", fake_make_agent)
    monkeypatch.setattr(server, "_SlashWorker", FakeWorker)
    monkeypatch.setattr(server, "_attach_worker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
    monkeypatch.setattr(server, "_start_notification_poller", lambda *a, **k: None)
    monkeypatch.setattr(server, "_notify_session_boundary", lambda *a, **k: None)
    monkeypatch.setattr(server, "_probe_config_health", lambda *_a: None)

    sid = "build-sid"
    override = {"model": "claude-sonnet-4.6", "provider": "anthropic"}
    reasoning = {"enabled": True, "effort": "high"}
    session = {
        "agent": None,
        "agent_ready": threading.Event(),
        "session_key": "k1",
        "profile_home": None,
        "model_override": override,
        "create_reasoning_override": reasoning,
        "create_service_tier_override": service_tier_override,
    }
    server._sessions[sid] = session
    try:
        server._start_agent_build(sid, session)
        assert session["agent_ready"].wait(timeout=3), "agent build did not finish"
        assert captured.get("model_override") == override
        assert captured.get("reasoning_config_override") == reasoning
        assert captured.get("service_tier_override") == service_tier_override
        assert session["agent"].model == "claude-sonnet-4.6"
    finally:
        server._sessions.clear()


# ── billing/subscription state + error serialization ─────────────────


def test_reset_session_agent_clears_session_overrides(monkeypatch):
    """/new is a full conversation boundary: session-scoped /model, /reasoning,
    and /fast overrides do NOT carry into the fresh agent — it re-derives
    everything from config.yaml (#48055, #23131)."""
    captured = {}
    new_agent = types.SimpleNamespace(model="openai/gpt-5.4", service_tier="")
    session = _session(
        agent=types.SimpleNamespace(
            model="openai/gpt-5.4",
            reasoning_config={"enabled": True, "effort": "high"},
            service_tier="",
        ),
        model_override={"model": "openai/gpt-5.4"},
        create_reasoning_override={"enabled": True, "effort": "high"},
        create_service_tier_override="",
    )

    def make_agent(*_args, **kwargs):
        captured.update(kwargs)
        return new_agent

    monkeypatch.setattr(server, "_set_session_context", lambda _key: [])
    monkeypatch.setattr(server, "_clear_session_context", lambda _tokens: None)
    monkeypatch.setattr(server, "_make_agent", make_agent)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("", ""))
    monkeypatch.setattr(server, "_load_show_reasoning", lambda: True)
    monkeypatch.setattr(server, "_load_tool_progress_mode", lambda: "all")
    monkeypatch.setattr(server, "_session_info", lambda *_args: {})
    monkeypatch.setattr(server, "_emit", lambda *_args: None)
    monkeypatch.setattr(server, "_restart_slash_worker", lambda *_args: None)

    server._reset_session_agent("sid", session)

    # No session overrides forwarded — fresh agent builds from config.
    assert "model_override" not in captured
    assert "reasoning_config_override" not in captured
    assert "service_tier_override" not in captured
    # And the session pins are gone so a later rebuild can't resurrect them.
    assert "model_override" not in session
    assert "create_reasoning_override" not in session
    assert "create_service_tier_override" not in session
    assert session["agent"] is new_agent
