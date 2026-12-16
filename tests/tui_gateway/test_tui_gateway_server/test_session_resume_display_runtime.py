"""session.resume lineage/deferred-history display, stored runtime overrides, resolve_model."""
import contextlib
import threading
import time
import types
from unittest.mock import Mock, patch
import pytest
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server

from ._helpers import (
    _ResumeStore,
    _fakes_are_handles,
    _replay,
    _stored,
    _stores_open_as,
)


@pytest.mark.parametrize("omit_messages", [False, True])
def test_session_resume_uses_parent_lineage_for_display(monkeypatch, omit_messages):
    captured = {}
    target = "tip-omit" if omit_messages else "tip-full"

    lineage = [{"role": "user", "content": "root prompt"}, {"role": "assistant", "content": "root answer"}]
    tip = [{"role": "user", "content": "tip prompt"}]

    class FakeDB(_ResumeStore):
        def get(self, target):
            return _stored({"id": target})

        def read_resume_conversations(self, session_id):
            captured.setdefault("history_calls", []).append((session_id, True, True))
            return ResumeConversations(model=_replay(tip), display=_replay(lineage))

        def read_conversation(self, target, request):
            captured.setdefault("history_calls", []).append((target, request.include_lineage, request.include_row_ids))
            return _replay(lineage if request.include_lineage else tip)

    monkeypatch.setattr(server, "_get_db", lambda: FakeDB())
    _fakes_are_handles(monkeypatch, FakeDB)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_set_session_context", lambda target: [])
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    monkeypatch.setattr(
        server,
        "_make_agent",
        lambda *args, **kwargs: types.SimpleNamespace(model="test"),
    )
    monkeypatch.setattr(
        server,
        "_session_info",
        lambda agent, *a: {"model": "test", "tools": {}, "skills": {}},
    )
    monkeypatch.setattr(
        server, "_init_session", lambda sid, key, agent, history, cols=80, **_kwargs: None
    )
    # The deferred pre-warm timer is neutered module-wide by the autouse
    # _neuter_agent_prewarm_timer fixture; this test only asserts the
    # returned display history.

    params = {"session_id": target}
    if omit_messages:
        params["omit_messages"] = True
    resp = server.handle_request(
        {"id": "1", "method": "session.resume", "params": params}
    )

    expected = [] if omit_messages else [
        {"role": "user", "text": "root prompt"},
        {"role": "assistant", "text": "root answer"},
    ]
    assert resp["result"]["messages"] == expected
    assert resp["result"]["message_count"] == (1 if omit_messages else 2)
    assert resp["result"]["messages_omitted"] is omit_messages


def test_live_session_payload_reads_profile_db_not_launch_db(monkeypatch, tmp_path):
    """Warm/live reuse for a non-launch profile session must open that
    profile's state.db, not the process launch DB.

    App-global remote mode stores verification candidates in the resumed
    profile's DB. ``_live_session_payload`` previously hard-coded
    ``_get_db()`` (launch), so the display projection missed those rows and
    fell back to collapsed in-memory model history — while eager
    ``session.resume`` against the same profile still showed them.
    """
    launch_home = tmp_path / "launch"
    profile_home = tmp_path / "profile"
    launch_home.mkdir()
    profile_home.mkdir()

    launch_db = storage_handle(launch_home)
    profile_db = storage_handle(profile_home)
    seed_session(profile_db, "s-profile", "tui")
    seed_messages(
        profile_db,
        "s-profile",
        {"role": "user", "content": "do the thing"},
        {"role": "assistant", "content": "long substantive answer", "finish_reason": "verification_required"},
        {"role": "assistant", "content": "terse verified reply", "finish_reason": "stop"},
    )
    resumed = profile_db.messages.read_resume_conversations("s-profile")
    model_history = [m.as_openai_message() for m in resumed.model]
    display_history = [m.as_openai_message() for m in resumed.display]
    assert not any("long substantive" in (m.get("content") or "") for m in model_history)
    assert any("long substantive" in (m.get("content") or "") for m in display_history)

    session = {
        "session_key": "s-profile",
        "profile_home": str(profile_home),
        "agent": None,
        "history": list(model_history),
        "display_history_prefix": [],
        "history_lock": threading.Lock(),
        "created_at": 1.0,
        "last_active": 1.0,
        "running": False,
    }
    # Launch DB has no row for this session — the pre-fix path would miss
    # candidates and fall back to collapsed in-memory history.
    monkeypatch.setattr(server, "_get_db", lambda: launch_db)

    payload = server._live_session_payload("live1", session, touch=False)
    texts = [m.get("text") for m in payload.get("messages") or []]

    assert "long substantive answer" in texts
    assert texts == [m.get("text") for m in server._history_to_messages(display_history)]


def test_lazy_child_watch_resume_serves_candidate_inclusive_display(monkeypatch, tmp_path):
    """The delegated-child watch-window cold resume (lazy=True) must serve the
    verbatim display projection so a persisted verification candidate is not
    collapsed out of the watch window (#65919 sibling of the warm-payload fix).
    """
    db = storage_handle(tmp_path)
    seed_session(db, "child1", "tui")
    seed_messages(
        db, "child1",
        {"role": "user", "content": "child prompt"},
        {"role": "assistant", "content": "child substantive answer", "finish_reason": "verification_required"},
        {"role": "assistant", "content": "child terse reply", "finish_reason": "stop"},
    )

    lease = types.SimpleNamespace(session_id="child1", release=lambda: None)

    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(
        server, "_claim_active_session_slot", lambda *a, **k: (lease, None)
    )
    monkeypatch.setattr(
        server, "_deferred_session_record", lambda *a, **k: {"created_at": 123.0}
    )
    monkeypatch.setattr(server, "_claim_or_reuse_live", lambda *a, **k: None)
    monkeypatch.setattr(server, "_child_run_active", lambda *a, **k: False)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda *a, **k: None)

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.resume",
            "params": {"session_id": "child1", "lazy": True},
        }
    )

    assert "error" not in resp, resp
    texts = [m.get("text") for m in resp["result"]["messages"]]
    assert "child substantive answer" in texts
    assert texts == ["child prompt", "child substantive answer", "child terse reply"]


def test_session_resume_deferred_history_acknowledges_and_reuses(monkeypatch):
    history_started = threading.Event()
    release_history = threading.Event()
    build_started = threading.Event()
    history_calls = []
    auto_continue_calls = []
    ancestor = {"role": "assistant", "content": "ancestor"}
    loaded = {"role": "user", "content": "loaded"}

    class FakeDB:
        """The launch store; its reads go through ``persistence``."""

    class FakeMessages:
        def assert_resume_safe(self, *_args, **_kwargs):
            return 0

        def read_resume_conversations(self, target):
            history_calls.append(("resume", target))
            history_started.set()
            assert release_history.wait(timeout=2.0)
            return ResumeConversations(
                model=(ConversationMessage.from_openai_message(loaded),),
                display=(ConversationMessage.from_openai_message(ancestor), ConversationMessage.from_openai_message(loaded)))

    class FakeLineage:
        def resolve_resume_target(self, target):
            return target

        def ancestor_display_prefix(self, target):
            history_calls.append(("prefix", target))
            return (ConversationMessage.from_openai_message(ancestor),)

    persistence = types.SimpleNamespace(
        sessions=_ResumeStore(), messages=FakeMessages(), lineage=FakeLineage())
    persistence.sessions.get = lambda target: _stored({"id": target, "message_count": 1200})
    monkeypatch.setattr(server, "_get_db", lambda: FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    monkeypatch.setattr(server, "_persistence_beside", lambda db: persistence if isinstance(db, FakeDB) else None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(
        server,
        "_start_agent_build",
        lambda _sid, _session: build_started.set(),
    )
    monkeypatch.setattr(
        server,
        "_maybe_schedule_auto_continue",
        lambda sid, session, stored_id: auto_continue_calls.append(
            (sid, session, stored_id)
        ),
    )

    try:
        first = server._methods["session.resume"](
            "r1",
            {
                "session_id": "large-session",
                "source": "desktop",
                "defer_history": True,
            },
        )

        assert first["result"]["hydrating"] is True
        assert first["result"]["messages"] == []
        assert first["result"]["message_count"] == 1200
        assert history_started.wait(timeout=1.0)

        second = server._methods["session.resume"](
            "r2",
            {"session_id": "large-session", "defer_history": True},
        )
        assert second["result"]["session_id"] == first["result"]["session_id"]
        assert second["result"]["hydrating"] is True
        assert second["result"]["messages"] == []

        release_history.set()
        sid = first["result"]["session_id"]
        assert server._sessions[sid]["resume_history_ready"].wait(timeout=1.0)
        assert build_started.wait(timeout=1.0)
        assert history_calls == [
            ("resume", "large-session"),
            ("prefix", "large-session"),
        ]
        assert server._sessions[sid]["history"] == [loaded]
        assert server._sessions[sid]["display_history_prefix"] == [ancestor]
        assert server._sessions[sid]["resume_message_count"] == 2
        assert auto_continue_calls == [(sid, server._sessions[sid], "large-session")]
    finally:
        release_history.set()
        for sid, session in list(server._sessions.items()):
            if session.get("session_key") == "large-session":
                lease = session.get("active_session_lease")
                if lease is not None:
                    lease.release()
                server._sessions.pop(sid, None)


def test_session_resume_deferred_history_failure_can_retry(monkeypatch):
    first_released = threading.Event()
    build_started = threading.Event()
    attempts = 0

    class FakeDB:
        """The launch store; its reads go through ``persistence``."""

    class FakeMessages:
        def assert_resume_safe(self, *_args, **_kwargs):
            return 0

        def read_resume_conversations(self, _target):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_released.set()
                raise RuntimeError("sqlite read failed")
            loaded = (ConversationMessage.from_openai_message({"role": "user", "content": "retry loaded"}),)
            return ResumeConversations(model=loaded, display=loaded)

    persistence = types.SimpleNamespace(sessions=_ResumeStore(), messages=FakeMessages(), lineage=_ResumeStore())
    persistence.sessions.get = lambda target: _stored({"id": target, "message_count": 1})
    monkeypatch.setattr(server, "_get_db", lambda: FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    monkeypatch.setattr(server, "_persistence_beside", lambda db: persistence if isinstance(db, FakeDB) else None)
    monkeypatch.setattr(
        server,
        "_claim_active_session_slot",
        lambda *_args, **_kwargs: pytest.fail(
            "resume must not claim a session slot before the first prompt"
        ),
    )
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(
        server,
        "_start_agent_build",
        lambda _sid, _session: build_started.set(),
    )

    try:
        first = server._methods["session.resume"](
            "r1",
            {"session_id": "retry-session", "defer_history": True},
        )
        first_sid = first["result"]["session_id"]
        assert first_released.wait(timeout=1.0)
        assert first_sid not in server._sessions

        second = server._methods["session.resume"](
            "r2",
            {"session_id": "retry-session", "defer_history": True},
        )
        second_sid = second["result"]["session_id"]
        assert second_sid != first_sid
        assert server._sessions[second_sid]["resume_history_ready"].wait(timeout=1.0)
        assert build_started.wait(timeout=1.0)
    finally:
        for sid, session in list(server._sessions.items()):
            if session.get("session_key") == "retry-session":
                lease = session.get("active_session_lease")
                if lease is not None:
                    lease.release()
                server._sessions.pop(sid, None)


def test_session_resume_deferred_history_close_cancels_build(monkeypatch):
    history_started = threading.Event()
    release_history = threading.Event()
    build_started = threading.Event()

    class FakeDB:
        """The launch store; its reads go through ``persistence``."""

    class FakeMessages:
        def assert_resume_safe(self, *_args, **_kwargs):
            return 0

        def read_resume_conversations(self, _target):
            history_started.set()
            assert release_history.wait(timeout=2.0)
            loaded = (ConversationMessage.from_openai_message({"role": "user", "content": "late"}),)
            return ResumeConversations(model=loaded, display=loaded)

    persistence = types.SimpleNamespace(sessions=_ResumeStore(), messages=FakeMessages(), lineage=_ResumeStore())
    persistence.sessions.get = lambda target: _stored({"id": target, "message_count": 1})
    monkeypatch.setattr(server, "_get_db", lambda: FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    monkeypatch.setattr(server, "_persistence_beside", lambda db: persistence if isinstance(db, FakeDB) else None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(
        server,
        "_start_agent_build",
        lambda _sid, _session: build_started.set(),
    )

    response = {}
    try:
        response = server._methods["session.resume"](
            "r1",
            {"session_id": "cancel-session", "defer_history": True},
        )
        sid = response["result"]["session_id"]
        session = server._sessions[sid]
        assert history_started.wait(timeout=1.0)

        assert server._close_session_by_id(sid, end_reason="tui_close") is True
        assert session["resume_history_ready"].is_set()
        assert session["resume_history_error"] == "session resume cancelled"

        release_history.set()
        time.sleep(0.05)
        assert not build_started.is_set()
        assert sid not in server._sessions
    finally:
        release_history.set()
        server._sessions.pop(response.get("result", {}).get("session_id", ""), None)


def test_session_resume_follows_compression_tip(monkeypatch, tmp_path):
    """Resuming a rotated-out parent id must load the continuation's messages.

    Regression for the desktop "I came back and the reply isn't there" report:
    auto-compression ends the live session and forks a continuation child, so a
    resume on the parent id (the desktop's routed id when the chat was opened
    before it rotated) used to reload the pre-compression transcript and drop
    the response generated after compression. session.resume must follow the
    compression tip via resolve_resume_session_id.
    """
    db = storage_handle(tmp_path)
    base = int(time.time()) - 10_000
    seed_session(db, "parent_root", "tui")
    seed_messages(db, "parent_root", {"role": "user", "content": "pre-compression turn", "timestamp": base + 10})
    db.sessions.end("parent_root", "compression")
    seed_session(db, "cont_tip", "tui", parent_session_id="parent_root")
    seed_messages(db, "cont_tip", {"role": "assistant", "content": "post-compression reply", "timestamp": base + 110})
    raw_holder(db)._execute_write(lambda conn: (
        conn.execute(
            "UPDATE sessions SET started_at = ?, ended_at = ? WHERE id = 'parent_root'",
            (base, base + 50),
        ),
        conn.execute("UPDATE sessions SET started_at = ? WHERE id = 'cont_tip'", (base + 100,)),
    ))

    captured = {}

    def fake_make_agent(sid, key, session_id=None, session_db=None, **kwargs):
        # Record only the FIRST (synchronous, eager) build. A stray background
        # build leaked from an earlier test's deferred resume could otherwise
        # overwrite this with its own session_id and corrupt the assertion.
        captured.setdefault("agent_session_id", session_id)
        return types.SimpleNamespace(model="test", provider="test")

    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_set_session_context", lambda target, cwd=None: [])
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    monkeypatch.setattr(server, "_make_agent", fake_make_agent)
    monkeypatch.setattr(
        server, "_session_info", lambda agent, *a: {"model": "test", "tools": {}, "skills": {}}
    )
    monkeypatch.setattr(
        server, "_init_session", lambda sid, key, agent, history, cols=80, **_kwargs: None
    )

    try:
        # eager_build: this asserts the synchronously-built agent binds to the
        # resolved tip (captured["agent_session_id"]); the compression-tip
        # resolution itself runs before the build and is mode-agnostic.
        resp = server.handle_request(
            {"id": "1", "method": "session.resume", "params": {"session_id": "parent_root", "eager_build": True}}
        )
    finally:
        db.close()

    # The agent must bind to the continuation tip, and the returned transcript
    # must include the post-compression reply (which lives only in the tip).
    assert resp["result"]["session_key"] == "cont_tip"
    assert captured["agent_session_id"] == "cont_tip"
    texts = [m.get("text") for m in resp["result"]["messages"]]
    assert "post-compression reply" in texts


def test_session_resume_passes_stored_runtime_to_agent(monkeypatch):
    captured = {}

    class FakeDB(_ResumeStore):
        def get(self, target):
            return _stored({
                "id": target,
                "model": "gpt-5.4",
                "billing_provider": "openai-codex",
                "model_config": '{"reasoning_config":{"enabled":true,"effort":"high"},"service_tier":"priority","base_url":"https://custom.example/v1","api_mode":"chat_completions"}',
            })

        def read_resume_conversations(self, _session_id):
            hello = _replay([{"role": "user", "content": "hello"}])
            return ResumeConversations(model=hello, display=hello)

    def fake_make_agent(sid, key, session_id=None, session_db=None, **kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(model="gpt-5.4", provider="openai-codex")

    monkeypatch.setattr(server, "_get_db", lambda: FakeDB())
    _fakes_are_handles(monkeypatch, FakeDB)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(server, "_set_session_context", lambda target, cwd=None: [])
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    monkeypatch.setattr(server, "_make_agent", fake_make_agent)
    monkeypatch.setattr(server, "_session_info", lambda agent, *a: {"model": agent.model, "provider": agent.provider})

    def fake_init_session(sid, key, agent, history, cols=80, **_kwargs):
        server._sessions[sid] = {"agent": agent, "session_key": key}

    monkeypatch.setattr(server, "_init_session", fake_init_session)

    # eager_build: this asserts the synchronous build contract (stored runtime
    # overrides reach _make_agent, info comes from _session_info). The deferred
    # default restores the same overrides via _start_agent_build off-thread.
    resp = server.handle_request(
        {"id": "1", "method": "session.resume", "params": {"session_id": "stored-session", "eager_build": True}}
    )

    assert captured["model_override"] == {
        "model": "gpt-5.4",
        "provider": "openai-codex",
        "base_url": "https://custom.example/v1",
        "api_mode": "chat_completions",
    }
    assert captured["provider_override"] == "openai-codex"
    assert captured["reasoning_config_override"] == {"enabled": True, "effort": "high"}
    assert captured["service_tier_override"] == "priority"
    runtime_sid = resp["result"]["session_id"]
    assert server._sessions[runtime_sid]["model_override"] == captured["model_override"]


def test_session_resume_profile_uses_profile_db_cwd(monkeypatch, tmp_path):
    target = "stored-profile-session"
    launch_cwd = tmp_path / "launch"
    profile_cwd = tmp_path / "worker"
    profile_home = tmp_path / "profiles" / "worker"
    launch_cwd.mkdir()
    profile_cwd.mkdir()
    profile_home.mkdir(parents=True)
    captured = {}

    class ProfileDB(_ResumeStore):
        def get(self, _target):
            return _stored({"id": target, "cwd": str(profile_cwd), "git_branch": "main",
                            "git_repo_root": str(profile_cwd)})

        def read_resume_conversations(self, _session_id):
            hello = _replay([{"role": "user", "content": "hello"}])
            return ResumeConversations(model=hello, display=hello)

        def update_cwd(self, *_args, **_kwargs):
            raise AssertionError("profile row already has cwd")

    class LaunchDB(_ResumeStore):
        def get(self, _target):
            return _stored({"id": target, "cwd": str(launch_cwd)})

        def update_cwd(self, *_args, **_kwargs):
            captured["launch_update"] = True

    profile_db = ProfileDB()
    launch_db = LaunchDB()

    class FakeWorker:
        def __init__(self, *_args, **_kwargs):
            pass

        def close(self):
            pass

    def fake_make_agent(sid, key, session_id=None, session_db=None, **kwargs):
        captured["agent_db"] = session_db
        captured["agent_cwd"] = kwargs.get("cwd_override")
        return types.SimpleNamespace(model="test/model")

    monkeypatch.setenv("TERMINAL_CWD", str(launch_cwd))
    monkeypatch.setattr(server, "_profile_home", lambda _profile: profile_home)
    _stores_open_as(monkeypatch, lambda _path: profile_db)
    monkeypatch.setattr(server, "_get_db", lambda: launch_db)
    _fakes_are_handles(monkeypatch, ProfileDB, LaunchDB)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(
        server,
        "_set_session_context",
        lambda target, cwd=None: captured.setdefault("context_cwd", cwd) or [],
    )
    monkeypatch.setattr(server, "_clear_session_context", lambda tokens: None)
    monkeypatch.setattr(server, "_make_agent", fake_make_agent)
    monkeypatch.setattr(server, "_SlashWorker", FakeWorker)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        server,
        "_session_info",
        lambda _agent, session=None: {"cwd": session.get("cwd") if session else ""},
    )

    from tools import approval

    monkeypatch.setattr(approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(approval, "load_permanent_allowlist", lambda: None)

    try:
        # eager_build: asserts the synchronous build receives the profile's db
        # (the deferred default builds with the same db via _start_agent_build).
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.resume",
                "params": {"session_id": target, "profile": "worker", "eager_build": True},
            }
        )

        assert "error" not in resp
        sid = resp["result"]["session_id"]
        assert captured["agent_db"] is profile_db
        assert captured["context_cwd"] == str(profile_cwd)
        assert captured["agent_cwd"] == str(profile_cwd)
        assert server._sessions[sid]["cwd"] == str(profile_cwd)
        assert resp["result"]["info"]["cwd"] == str(profile_cwd)
        assert "launch_update" not in captured
    finally:
        server._sessions.clear()


def test_session_cwd_set_profile_session_updates_profile_db(monkeypatch, tmp_path):
    target = "stored-profile-session"
    profile_home = tmp_path / "profiles" / "worker"
    profile_home.mkdir(parents=True)
    new_cwd = tmp_path / "new-workspace"
    new_cwd.mkdir()
    captured = {}

    class ProfileDB:
        def close(self):
            captured["profile_closed"] = True

    class LaunchDB:
        pass

    profile_db = ProfileDB()

    class Sessions:
        """The handle beside ``db``: records which store took the cwd write."""

        def __init__(self, db):
            self._db = db

        def update_cwd(self, session_id, cwd, git_branch=None, git_repo_root=None):
            if self._db is profile_db:
                captured["profile_update"] = (session_id, cwd)
            else:
                captured["launch_update"] = True

    monkeypatch.setattr(server, "_persistence_for",
                        lambda db: contextlib.nullcontext(types.SimpleNamespace(sessions=Sessions(db))))

    from tools import terminal_tool_lifecycle

    _stores_open_as(monkeypatch, lambda _path: profile_db)
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    monkeypatch.setattr(terminal_tool_lifecycle, "cleanup_vm", lambda _key: None)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)

    session = {"session_key": target, "profile_home": str(profile_home)}
    assert server._set_session_cwd(session, str(new_cwd)) == str(new_cwd)
    assert session["cwd"] == str(new_cwd)
    assert session["explicit_cwd"] is True
    assert captured["profile_update"] == (target, str(new_cwd))
    assert captured["profile_closed"] is True
    assert "launch_update" not in captured


def test_stored_session_runtime_overrides_skips_bare_billing_provider(monkeypatch):
    """A bare billing bucket ("custom"/"auto") must not be restored as the provider
    identity on resume. A custom endpoint that never used `/model` persists only
    `billing_provider="custom"`; restoring that broke `session.resume` with "No LLM provider
    configured" (agent_init treats it as non-routable). ``"openrouter"`` is NOT a bare bucket
    — it is a fully routable provider; see #57588. A real provider, or an explicit
    `model_config.provider`, is still restored.
    """
    # Bare "custom" bucket, no explicit model_config.provider: no provider override restored.
    ov = server._stored_session_runtime_overrides({"model": "my-model", "billing_provider": "custom"})
    assert "provider_override" not in ov
    assert ov["model_override"]["provider"] is None

    for bare in ("auto", "custom"):
        ov = server._stored_session_runtime_overrides({"model": "m", "billing_provider": bare})
        assert "provider_override" not in ov

    # A real provider in billing_provider is still restored.
    ov = server._stored_session_runtime_overrides({"model": "m", "billing_provider": "anthropic"})
    assert ov["provider_override"] == "anthropic"
    assert ov["model_override"]["provider"] == "anthropic"

    # An explicit ROUTABLE provider in model_config wins over the bare billing
    # bucket. It must actually resolve in the registry — a stale/renamed
    # provider is dropped (see TestStaleProviderNameFallsBack).
    cfg = {
        "custom_providers": [
            {
                "name": "myendpoint",
                "base_url": "https://myendpoint.invalid/v1",
                "api_key": "sk-test",
                "model": "m",
            }
        ]
    }
    import hermes_cli.runtime_provider as rp

    monkeypatch.setattr(rp, "load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    ov = server._stored_session_runtime_overrides(
        {"model": "m", "billing_provider": "custom", "model_config": {"provider": "custom:myendpoint"}}
    )
    assert ov["provider_override"] == "custom:myendpoint"
    assert ov["model_override"]["provider"] == "custom:myendpoint"


def test_stored_session_runtime_overrides_restores_explicit_normal_tier():
    overrides = server._stored_session_runtime_overrides(
        {
            "model": "gpt-5.4",
            "model_config": {"service_tier": "normal"},
        }
    )

    assert "service_tier_override" in overrides
    assert overrides["service_tier_override"] == ""


def test_openrouter_session_resume_restores_provider():
    """OpenRouter is a fully routable provider — sessions that used OpenRouter must
    restore the "openrouter" provider override on resume, not fall through to whatever
    the current global model is.  (#57588)
    """
    # OpenRouter session with no explicit model_config.provider (the common case
    # for sessions that never used /model): billing_provider="openrouter" should
    # be restored as the provider override.
    ov = server._stored_session_runtime_overrides(
        {"model": "anthropic/claude-opus-4.8", "billing_provider": "openrouter"}
    )
    assert ov["provider_override"] == "openrouter"
    assert ov["model_override"]["provider"] == "openrouter"
    assert ov["model_override"]["model"] == "anthropic/claude-opus-4.8"

    # When an explicit model_config.provider exists, it takes precedence over
    # billing_provider (this path was already correct).
    ov = server._stored_session_runtime_overrides(
        {
            "model": "anthropic/claude-opus-4.8",
            "billing_provider": "openrouter",
            "model_config": {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"},
        }
    )
    assert ov["provider_override"] == "openrouter"


def test_persist_live_session_runtime_preserves_resume_metadata(monkeypatch):
    updates = {}

    class FakeSessions:
        def get(self, session_id):
            assert session_id == "stored-session"
            return types.SimpleNamespace(model_config={"_branched_from": "root"})

        def replace_session_config(self, session_id, command):
            updates["meta"] = (session_id, dict(command.model_config), command.model)

    class FakeDB:
        pass

    persistence = types.SimpleNamespace(sessions=FakeSessions())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    agent = types.SimpleNamespace(
        model="gpt-5.4",
        provider="openai-codex",
        base_url="https://custom.example/v1",
        api_mode="chat_completions",
        reasoning_config={"enabled": True, "effort": "high"},
        service_tier="priority",
        _session_db=FakeDB(),
    )

    server._persist_live_session_runtime({"agent": agent, "session_key": "stored-session"})

    assert "model" not in updates
    assert updates["meta"] == (
        "stored-session",
        {
            "_branched_from": "root",
            "model": "gpt-5.4",
            "provider": "openai-codex",
            "base_url": "https://custom.example/v1",
            "api_mode": "chat_completions",
            "reasoning_config": {"enabled": True, "effort": "high"},
            "service_tier": "priority",
        },
        "gpt-5.4",
    )


def test_persist_live_session_runtime_preserves_explicit_normal_tier(monkeypatch):
    updates = {}

    class FakeSessions:
        def get(self, _session_id):
            return types.SimpleNamespace(model_config={"service_tier": "priority"})

        def replace_session_config(self, _session_id, command):
            updates["config"] = dict(command.model_config)

    class FakeDB:
        pass

    persistence = types.SimpleNamespace(sessions=FakeSessions())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    agent = types.SimpleNamespace(
        model="gpt-5.4",
        provider="openai-codex",
        base_url=None,
        api_mode=None,
        reasoning_config=None,
        service_tier="",
        _session_db=FakeDB(),
    )

    server._persist_live_session_runtime(
        {
            "agent": agent,
            "session_key": "stored-session",
            "create_service_tier_override": "",
        }
    )

    assert updates["config"]["service_tier"] == "normal"


def test_status_callback_emits_kind_and_text():
    with patch("tui_gateway.server._emit") as emit:
        cb = server._agent_cbs("sid")["status_callback"]
        cb("context_pressure", "85% to compaction")

    emit.assert_called_once_with(
        "status.update",
        "sid",
        {"kind": "context_pressure", "text": "85% to compaction"},
    )


def test_status_callback_accepts_single_message_argument():
    with patch("tui_gateway.server._emit") as emit:
        cb = server._agent_cbs("sid")["status_callback"]
        cb("thinking...")

    emit.assert_called_once_with(
        "status.update",
        "sid",
        {"kind": "status", "text": "thinking..."},
    )


def test_resolve_model_uses_inference_model_env(monkeypatch):
    monkeypatch.delenv("HERMES_MODEL", raising=False)
    monkeypatch.setenv("HERMES_INFERENCE_MODEL", " anthropic/claude-sonnet-4.6\n")

    assert server._resolve_model() == "anthropic/claude-sonnet-4.6"


def test_resolve_model_strips_config_model(monkeypatch):
    monkeypatch.delenv("HERMES_MODEL", raising=False)
    monkeypatch.delenv("HERMES_INFERENCE_MODEL", raising=False)
    monkeypatch.setattr(
        server, "_load_cfg", lambda: {"model": {"default": " nous/hermes-test "}}
    )

    assert server._resolve_model() == "nous/hermes-test"
