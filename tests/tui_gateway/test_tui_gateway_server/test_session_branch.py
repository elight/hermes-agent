"""session.branch seeding, compensation on seed failures, branch history after compaction."""
import contextlib
import threading
import types
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tui_gateway import server

from ._helpers import (
    _HandleRepositories,
    _copied,
    _fakes_are_handles,
    _replay,
    _stored,
    _stores_open_as,
)


def test_teardown_ends_session_in_profile_db(monkeypatch, tmp_path):
    """_teardown_session must end_session on the profile store, not launch."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    seen: dict = {}

    import dataclasses

    from persistence.conversation.sessions import SessionRecord

    record = SessionRecord(**{f.name: None for f in dataclasses.fields(SessionRecord)} | {"source": "tui"})

    class LaunchDB:
        pass

    class ProfileDB:
        def __init__(self, db_path=None):
            seen["db_path"] = db_path

        def close(self):
            seen["closed"] = True

    def handle_for(db):
        profile = isinstance(db, ProfileDB)

        def get(_key):
            seen["profile" if profile else "launch"] = True
            return record

        def end(key, *, session_key, end_reason):
            seen["ended" if profile else "launch_end"] = (key, end_reason)
            return True

        return contextlib.nullcontext(types.SimpleNamespace(
            sessions=types.SimpleNamespace(get=get), runtime=types.SimpleNamespace(end_unless_ledger_busy=end)))

    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    monkeypatch.setattr(server, "_persistence_for", handle_for)
    session = {
        "session_key": "ml-sess",
        "profile_home": str(profile_home),
        "agent": None,
        "history": [],
        "source": "tui",
    }
    server._teardown_session(session, end_reason="closed")
    assert seen.get("ended") == ("ml-sess", "closed")
    assert seen.get("launch_end") is None
    assert seen.get("launch") is None
    assert str(seen.get("db_path")).endswith("state.db")


def test_session_branch_writes_to_parent_profile_db(monkeypatch, tmp_path):
    """session.branch must copy history into the parent's profile state.db."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    seen: dict = {"msgs": []}

    class LaunchDB(_HandleRepositories):
        def get_title(self, _key):
            seen["launch"] = True
            return "L"

        def create(self, _spec):
            seen["launch_create"] = True

        def append_batch(self, *a, **k):
            seen["launch_msg"] = True

        def set_title(self, *a, **k):
            return True

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            seen["db_path"] = db_path
            seen.setdefault("inits", 0)
            seen["inits"] += 1

        def get_title(self, _key):
            return "parent"

        def next_title_in_lineage(self, current):
            return f"{current} (branch)"

        def create(self, spec):
            seen["created"] = spec.session_id
            seen["parent"] = spec.parent_session_id
            seen["profile_name"] = spec.profile_name

        def append_batch(self, session_id, messages, **kwargs):
            seen["msgs"].extend(_copied(session_id, messages))
            return types.SimpleNamespace(outcomes=())

        def set_title(self, key, title):
            seen["title"] = (key, title)
            return True

        def get(self, key):
            return _stored({"id": key, "cwd": str(tmp_path)})

        def update_cwd(self, *a, **k):
            return None

        def close(self):
            seen["closed"] = True

    class FakeAgent:
        def __init__(self):
            self.model = "test-model"
            self.session_id = None

    parent = {
        "session_key": "parent-key",
        "history": [{"role": "user", "content": "hi"}],
        "history_lock": __import__("threading").Lock(),
        "running": False,
        "cols": 80,
        "profile_home": str(profile_home),
        "source": "tui",
        "agent": FakeAgent(),
        "created_at": 1.0,
        "last_active": 1.0,
        "cwd": str(tmp_path),
    }
    server._sessions["parent"] = parent
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB)
    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *a, **k: (None, None))

    def _fake_make_agent(*a, **k):
        seen["agent_session_db"] = k.get("session_db")
        seen["agent_cwd"] = k.get("cwd_override")
        return FakeAgent()

    monkeypatch.setattr(server, "_make_agent", _fake_make_agent)
    monkeypatch.setattr(server, "_set_session_context", lambda *a, **k: {})
    monkeypatch.setattr(server, "_clear_session_context", lambda *a, **k: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_session_cwd", lambda s: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda *a, **k: None)
    monkeypatch.setattr(server, "_attach_worker", lambda *a, **k: None)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.branch_whole",
                "params": {"session_id": "parent", "name": "forked"},
            }
        )
        assert "result" in resp, resp
        assert seen.get("created")
        assert seen.get("parent") == "parent-key"
        # The branch row is self-describing: stamped with the parent's owning
        # profile, not left NULL for aggregators to mis-tag as "default".
        assert seen.get("profile_name") == "mlperf"
        assert resp["result"].get("messages_omitted") is True
        assert "messages" not in resp["result"]
        assert seen.get("title") == (seen["created"], "forked")
        assert len(seen["msgs"]) == 1
        assert seen.get("launch") is None
        assert seen.get("launch_create") is None
        child_sid = resp["result"]["session_id"]
        assert server._sessions[child_sid]["profile_home"] == str(profile_home)
        # The branched AGENT must be bound to the parent profile's state.db —
        # not just the row. Otherwise its own flushes (and a later compression
        # rotation) land on the launch db, splitting the lineage again.
        assert isinstance(seen.get("agent_session_db"), ProfileDB)
        assert seen.get("agent_cwd") == str(tmp_path)
    finally:
        for k in list(server._sessions):
            server._sessions.pop(k, None)


def test_session_create_persists_seeded_branch_child(monkeypatch):
    """A desktop branch (session.create with parent_session_id + seeded
    messages) must persist its row + transcript immediately (#93959).

    The renderer re-fetches the fresh child via REST and defer_history
    hydration right after create; both read the DB. An unpersisted child
    404s/hydrates empty, the client fail-latch refuses to bind it, and the
    user gets an infinite spinner whose optimistic row vanishes on restart.
    """

    class _FakeAgent:
        def __init__(self):
            self.model = "test-model"

    seen: dict = {}

    class _FakeSessions:
        def get_title(self, key):
            seen["parent_title"] = key
            return "My Parent Session"

        def next_title_in_lineage(self, current):
            return f"{current} #2"

        def get(self, _key):
            return None

        def create(self, spec):
            seen["created"] = spec.session_id
            seen["parent"] = spec.parent_session_id
            seen["branched_from"] = (spec.model_config or {}).get("_branched_from")

        def set_auto_title(self, key, title, *, source):
            seen["title"] = title
            seen["title_source"] = source.value
            return True

    class _FakeMessages:
        def append_batch(self, session_id, messages, **kwargs):
            seen["messages"] = _copied(session_id, messages)
            return types.SimpleNamespace(outcomes=())

    class _FakeDB:
        """The launch store; its writes go through ``persistence``."""

    persistence = types.SimpleNamespace(sessions=_FakeSessions(), messages=_FakeMessages())
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, _FakeDB) else None))
    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kw: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    seeded = [
        {"role": "user", "content": "hello from parent"},
        {"role": "assistant", "content": "parent reply"},
    ]

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.create",
            "params": {
                "cols": 96,
                "source": "desktop",
                "parent_session_id": "20260823_084113_6de211",
                "messages": seeded,
            },
        }
    )

    assert "result" in resp, resp
    key = resp["result"]["stored_session_id"]

    # Row persisted up front with lineage linkage and a lineage title —
    # not deferred to the first prompt.
    assert seen.get("created") == key
    assert seen.get("parent") == "20260823_084113_6de211"
    assert seen.get("branched_from") == "20260823_084113_6de211"
    assert seen.get("title") == "My Parent Session #2"
    assert seen.get("title_source") == "derived"

    # Seeded transcript copied into the durable row so REST prefetch and
    # defer_history hydration both find it immediately.
    assert len(seen.get("messages") or []) == 2
    assert seen["messages"][0]["content"] == "hello from parent"

    # The live record no longer queues the title — the DB already holds it.
    runtime_sid = resp["result"]["session_id"]
    assert server._sessions[runtime_sid]["pending_title"] is None

    server._sessions.pop(runtime_sid, None)


def test_session_branch_stored_copies_parent_history_without_returning_transcript(monkeypatch):
    """Whole-session desktop branches read the parent in the gateway, not in the renderer."""

    class _Scope:
        def __init__(self, db):
            self.db = db

        def __enter__(self):
            return self.db

        def __exit__(self, *_args):
            return False

    class _FakeDB(_HandleRepositories):
        def read_resume_conversations(self, key):
            assert key == "parent"
            return ResumeConversations(model=(), display=_replay([
                {"role": "user", "content": "first question", "timestamp": 1},
                {"role": "assistant", "content": "first answer", "timestamp": 2},
            ]))

    class _FakeAgent:
        model = "test-model"

    seen: dict = {}
    db = _FakeDB()
    _fakes_are_handles(monkeypatch, _FakeDB)

    monkeypatch.setattr(server, "_profile_db", lambda _params: _Scope(db))
    monkeypatch.setattr(
        server,
        "_seed_branch_row",
        lambda _record, _key, _parent, history, *_args: seen.update(history=list(history)),
    )
    monkeypatch.setattr(server, "_make_agent", lambda *_args, **_kwargs: _FakeAgent())
    monkeypatch.setattr(server, "_session_info", lambda *_args: {"model": "test-model"})

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.branch_stored",
            "params": {
                "cols": 96,
                "parent_session_id": "parent",
                "source": "desktop",
            },
        }
    )

    assert "result" in resp, resp
    assert [message["content"] for message in seen["history"]] == ["first question", "first answer"]
    assert resp["result"]["message_count"] == 2
    assert resp["result"].get("messages_omitted") is True
    assert "messages" not in resp["result"]


def test_session_create_branch_seed_failure_does_not_break_create(monkeypatch):
    """Best-effort persistence: a broken DB must not fail session.create."""

    class _FakeAgent:
        def __init__(self):
            self.model = "test-model"

    class _BrokenDB:
        pass

    class _BrokenSessions:
        def get_title(self, key):
            raise RuntimeError("db down")

    persistence = types.SimpleNamespace(sessions=_BrokenSessions())
    monkeypatch.setattr(server, "_get_db", lambda: _BrokenDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, _BrokenDB) else None))
    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kw: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.create",
            "params": {
                "source": "desktop",
                "parent_session_id": "parent-1",
                "messages": [{"role": "user", "content": "seed"}],
            },
        }
    )

    # Create itself still succeeds — the lazy first-prompt path remains as
    # the fallback for the seed.
    assert "result" in resp

    server._sessions.pop(resp["result"]["stored_session_id"], None)


def test_session_create_seed_failure_after_row_compensates(monkeypatch):
    """Partial-failure compensation (#93959 review): if the row commits but
    the transcript copy fails, the just-created child is DELETED so the lazy
    first-prompt fallback can retry cleanly. Without this, a durable empty
    row defeats _ensure_session_db_row's INSERT OR IGNORE and the renderer
    fail-latches on a transcript-less session again."""

    class _FakeAgent:
        def __init__(self):
            self.model = "test-model"

    seen: dict = {}

    class _FakeSessions:
        def get_title(self, _key):
            return "Parent"

        def next_title_in_lineage(self, current):
            return f"{current} #2"

        def get(self, _key):
            return None

        def create(self, spec):
            seen["created"] = spec.session_id

        def discard_unadmitted(self, session_id, *, media_root):
            seen["deleted"] = session_id
            return (session_id,)

    class _FakeMessages:
        def append_batch(self, session_id, messages, **kwargs):
            raise RuntimeError("transcript write failed")

    class _FakeDB:
        """The launch store; its writes go through ``persistence``."""

    persistence = types.SimpleNamespace(sessions=_FakeSessions(), messages=_FakeMessages())
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, _FakeDB) else None))
    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kw: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.create",
            "params": {
                "source": "desktop",
                "parent_session_id": "parent-1",
                "title": "My Branch",
                "messages": [{"role": "user", "content": "seed"}],
            },
        }
    )

    assert "result" in resp
    key = resp["result"]["stored_session_id"]
    # The half-written child was rolled back — no durable empty row left to
    # shadow the lazy seed path.
    assert seen.get("deleted") == key
    # pending_title survived: it still lands via the lazy post-turn apply.
    runtime_sid = resp["result"]["session_id"]
    assert server._sessions[runtime_sid]["pending_title"] == "My Branch"

    server._sessions.pop(runtime_sid, None)


def test_session_create_seed_disk_full_keeps_row_for_retry(monkeypatch):
    """Disk-full is NOT compensated: the row stays (deleting data on a full
    disk can make things worse), create still succeeds, and the failure is
    observable at warning level (#93959 review)."""

    import logging as _logging

    class _FakeAgent:
        def __init__(self):
            self.model = "test-model"

    class _FakeDB:
        def create_session(self, key, **kwargs):
            pass

        def append_messages_batch(self, session_id, messages, **kwargs):
            raise OSError(28, "No space left on device")

    persistence = types.SimpleNamespace(sessions=types.SimpleNamespace(
        get_title=lambda _key: "Parent", next_title_in_lineage=lambda current: f"{current} #2"))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, _FakeDB) else None))
    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kw: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    records: list = []

    class _Capture(_logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Capture(level=_logging.WARNING)
    root = _logging.getLogger()
    root.addHandler(handler)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.create",
                "params": {
                    "source": "desktop",
                    "parent_session_id": "parent-1",
                    "messages": [{"role": "user", "content": "seed"}],
                },
            }
        )
    finally:
        root.removeHandler(handler)

    assert "result" in resp
    # The failure surfaced at WARNING (observable), not buried at debug.
    warnings = [r for r in records if r.levelno >= _logging.WARNING]
    assert warnings

    server._sessions.pop(resp["result"]["stored_session_id"], None)


def test_session_create_without_parent_still_defers_row(monkeypatch):
    """Plain drafts keep the lazy-row contract: no parent + no explicit branch
    intent means no eager persistence (the original draft-hygiene invariant)."""

    class _FakeAgent:
        def __init__(self):
            self.model = "test-model"

    calls: dict = {"create": 0}

    class _FakeDB:
        def create_session(self, *a, **k):
            calls["create"] += 1

    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kw: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", lambda *a, **k: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    resp = server.handle_request(
        {"id": "1", "method": "session.create", "params": {"cols": 80}}
    )
    sid = resp["result"]["session_id"]
    server._sessions[sid]["agent_ready"].wait(timeout=2.0)

    assert calls["create"] == 0, "plain drafts must not persist eagerly"

    server._sessions.pop(sid, None)


def test_session_branch_installs_parent_profile_secret_scope(monkeypatch, tmp_path):
    """The branched agent must be built under the parent profile's secrets.

    session.branch already binds the parent's HERMES_HOME and state.db, but the
    secret scope is what makes get_secret() resolve that profile's .env. Without
    it the build falls through to process os.environ — the LAUNCH profile's
    credentials — which is exactly the cross-profile resolution #67605 fixed for
    session.create / session.resume.
    """
    import threading

    from agent.secret_scope import current_secret_scope

    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (profile_home / ".env").write_text(
        "PROXMOX_TOKEN=mlperf-secret\n", encoding="utf-8"
    )
    seen: dict = {"msgs": []}

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            pass

        def get_title(self, _key):
            return "parent"

        def next_title_in_lineage(self, current):
            return f"{current} (branch)"

        def create(self, spec):
            seen["created"] = spec.session_id

        def append_batch(self, session_id, messages, **kwargs):
            seen["msgs"].extend(_copied(session_id, messages))
            return types.SimpleNamespace(outcomes=())

        def set_title(self, key, title):
            return True

        def get(self, key):
            return _stored({"id": key, "cwd": str(tmp_path)})

        def update_cwd(self, *a, **k):
            return None

        def close(self):
            return None

    class FakeAgent:
        def __init__(self):
            self.model = "test-model"
            self.session_id = None

    parent = {
        "session_key": "parent-key",
        "history": [{"role": "user", "content": "hi"}],
        "history_lock": threading.Lock(),
        "running": False,
        "cols": 80,
        "profile_home": str(profile_home),
        "source": "tui",
        "agent": FakeAgent(),
        "created_at": 1.0,
        "last_active": 1.0,
        "cwd": str(tmp_path),
    }
    server._sessions["parent"] = parent
    monkeypatch.setattr(server, "_get_db", lambda: ProfileDB())
    _stores_open_as(monkeypatch, ProfileDB)
    _fakes_are_handles(monkeypatch, ProfileDB)
    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *a, **k: (None, None))

    def _fake_make_agent(*a, **k):
        scope = current_secret_scope()
        seen["scope"] = dict(scope) if scope else None
        return FakeAgent()

    monkeypatch.setattr(server, "_make_agent", _fake_make_agent)
    monkeypatch.setattr(server, "_set_session_context", lambda *a, **k: {})
    monkeypatch.setattr(server, "_clear_session_context", lambda *a, **k: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_session_cwd", lambda s: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda *a, **k: None)
    monkeypatch.setattr(server, "_attach_worker", lambda *a, **k: None)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.branch",
                "params": {"session_id": "parent", "name": "forked"},
            }
        )
        assert "result" in resp, resp
        assert seen.get("scope") == {"PROXMOX_TOKEN": "mlperf-secret"}
    finally:
        for k in list(server._sessions):
            server._sessions.pop(k, None)


def test_session_branch_uses_persisted_display_history_after_compaction(monkeypatch, tmp_path):
    """A live branch must copy the complete visible transcript, not the compacted model tail."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    seen: dict = {"msgs": []}

    display_history = [
        {"role": "user", "content": "first question", "timestamp": 1.0},
        {"role": "assistant", "content": "first answer", "timestamp": 2.0},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1"}]},
        {"role": "tool", "content": "tool output", "tool_call_id": "call-1"},
        {"role": "user", "content": "second question", "timestamp": 3.0},
        {"role": "assistant", "content": "second answer", "timestamp": 4.0},
    ]

    class LaunchDB:
        def get_session_title(self, _key):
            return "launch"

    class ProfileSessions:
        def get_title(self, _key):
            return "parent"

        def next_title_in_lineage(self, current):
            return f"{current} (branch)"

        def get(self, _key):
            return types.SimpleNamespace(cwd=str(tmp_path), git_branch=None, git_repo_root=None, system_prompt=None)

        def update_cwd(self, *args, **kwargs):
            return None

        def create(self, _spec):
            return None

        def set_title(self, _key, _title):
            return True

        def set_auto_title(self, _key, _title, *, source):
            seen["title_source"] = source.value
            return True

    class ProfileMessages:
        def append_batch(self, session_id, messages, **kwargs):
            seen["msgs"].extend(_copied(session_id, messages))
            return types.SimpleNamespace(outcomes=())

        def read_resume_conversations(self, key):
            assert key == "parent-key"
            # The model projection has already been compacted to a summary + tail;
            # the display projection still contains every visible turn.
            return ResumeConversations(
                model=(ConversationMessage.from_openai_message({"role": "assistant", "content": "compact summary"}),),
                display=tuple(ConversationMessage.from_openai_message(message) for message in display_history),
            )

    class ProfileDB:
        """The parent profile's store; its reads and writes go through ``persistence``."""

        def __init__(self, db_path=None):
            seen.setdefault("inits", 0)
            seen["inits"] += 1

        def close(self):
            return None

    class FakeAgent:
        model = "test-model"
        session_id = None

    parent = {
        "session_key": "parent-key",
        # This is the model-fed projection after compaction: the old turns are
        # absent here even though the display projection above retains them.
        "history": [
            {"role": "assistant", "content": "compact summary"},
            {"role": "user", "content": "second question"},
            {"role": "assistant", "content": "second answer"},
        ],
        "history_lock": threading.Lock(),
        "running": False,
        "cols": 80,
        "profile_home": str(profile_home),
        "source": "tui",
        "agent": FakeAgent(),
        "created_at": 1.0,
        "last_active": 1.0,
        "cwd": str(tmp_path),
    }
    server._sessions["parent"] = parent
    persistence = types.SimpleNamespace(sessions=ProfileSessions(), messages=ProfileMessages())
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, ProfileDB) else None))
    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(server, "_make_agent", lambda *args, **kwargs: FakeAgent())
    monkeypatch.setattr(server, "_set_session_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(server, "_clear_session_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_session_cwd", lambda _session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_attach_worker", lambda *args, **kwargs: None)

    try:
        response = server.handle_request(
            {
                "id": "1",
                "method": "session.branch",
                "params": {"session_id": "parent", "count": 4},
            }
        )

        assert "result" in response, response
        assert seen.get("title_source") == "derived"
        assert [message["content"] for message in seen["msgs"]] == [
            "first question",
            "first answer",
            "second question",
            "second answer",
        ]
        assert [message["text"] for message in response["result"]["messages"]] == [
            "first question",
            "first answer",
            "second question",
            "second answer",
        ]
    finally:
        for key in list(server._sessions):
            server._sessions.pop(key, None)
