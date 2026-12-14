"""session.create/close races, store-unavailable degradation, session.* profile-db routing."""
import types
from pathlib import Path
import pytest
import persistence_assembly
from tui_gateway import server

from ._helpers import (
    _HandleRepositories,
    _capture_session_rows,
    _fakes_are_handles,
    _listing,
    _replay,
    _session,
    _stored,
    _stores_open_as,
)


# ---------------------------------------------------------------------------
# session.create / session.close race: fast /new churn must not orphan the
# agent or the global approval-notify registration. (Slash workers are no
# longer pre-warmed by the build thread — slash.exec spawns them on demand —
# so the build thread must ALSO never construct one here.)
# ---------------------------------------------------------------------------


@pytest.mark.real_agent_prewarm
def test_session_create_close_race_does_not_orphan_resources(monkeypatch):
    """Regression guard: if session.close runs while session.create's
    _build thread is still constructing the agent, the build thread
    must detect the orphan, close the just-built agent, and unregister
    the notify registration it's about to install - avoiding installing
    a slash_worker or notify callback for the dead session.  It must also
    never pre-warm a slash worker (each worker forks the full stdio MCP
    fleet; spawn is on-demand in slash.exec) - a worker constructed here
    would be a regression.  Without the early abort the agent outlives
    the session until gateway shutdown."""
    import threading

    created_workers: list[str] = []
    closed_workers: list[str] = []
    closed_agents: list[str] = []
    registered_keys: list[str] = []
    unregistered_keys: list[str] = []

    class _FakeWorker:
        def __init__(self, key, model, profile_home=None):
            self.key = key
            self._closed = False
            created_workers.append(key)

        def close(self):
            self._closed = True
            closed_workers.append(self.key)

    class _FakeAgent:
        def __init__(self):
            self.model = "x"
            self.provider = "openrouter"
            self.base_url = ""
            self.api_key = ""

        def close(self):
            closed_agents.append("closed")

    # Make _build block until we release it — simulates slow agent init.
    # Also signal when _build actually reaches _make_agent so the test
    # can close the session at the right moment: session.create now
    # defers _start_agent_build behind a 50ms timer (see the
    # `_deferred_build` path in @method("session.create")), so closing
    # before the build thread has even started would skip the orphan
    # detection entirely and the test would race a non-event.
    build_started = threading.Event()
    release_build = threading.Event()
    build_entered = threading.Event()

    def _slow_make_agent(sid, key, session_id=None, session_db=None, **_kwargs):
        build_started.set()
        build_entered.set()
        release_build.wait(timeout=3.0)
        return _FakeAgent()

    # Stub everything _build touches
    monkeypatch.setattr(server, "_make_agent", _slow_make_agent)
    monkeypatch.setattr(server, "_SlashWorker", _FakeWorker)
    monkeypatch.setattr(
        server,
        "_get_db",
        lambda: types.SimpleNamespace(create_session=lambda *a, **kw: None),
    )
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    # Shim register/unregister to observe leaks
    import tools.approval as _approval

    monkeypatch.setattr(
        _approval,
        "register_gateway_notify",
        lambda key, cb: registered_keys.append(key),
    )
    monkeypatch.setattr(
        _approval,
        "unregister_gateway_notify",
        lambda key: unregistered_keys.append(key),
    )
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    # Start: session.create spawns _build thread, returns synchronously
    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.create",
            "params": {"cols": 80},
        }
    )
    assert resp.get("result"), f"got error: {resp.get('error')}"
    sid = resp["result"]["session_id"]
    own_key = resp["result"]["stored_session_id"]
    assert build_entered.wait(timeout=1.0), "deferred build did not start"

    # Wait until the (deferred) build thread has actually entered
    # _make_agent — otherwise session.close pops _sessions[sid] before
    # _build ever runs, _start_agent_build never calls _build, and we
    # never exercise the orphan-cleanup path.
    assert build_started.wait(timeout=2.0), "build thread never entered _make_agent"

    # Build thread is blocked in _slow_make_agent.  Close the session
    # NOW — this pops _sessions[sid] before _build can install the
    # worker/notify.
    close_resp = server.handle_request(
        {
            "id": "2",
            "method": "session.close",
            "params": {"session_id": sid},
        }
    )
    assert close_resp.get("result", {}).get("closed") is True

    # At this point session.close saw agent=None and slash_worker=None (never
    # eagerly installed) so it had nothing to close.  Release the build thread:
    # it must close the agent that finishes late and abort before registering
    # any more session resources - without ever having constructed a worker.
    release_build.set()

    # Give the build thread a moment to run through its finally.
    for _ in range(100):
        if closed_agents:
            break
        import time

        time.sleep(0.02)

    assert closed_agents == ["closed"], (
        "agent built after session.close was never closed - "
        f"closed_agents={closed_agents}"
    )
    assert created_workers == [], (
        f"build thread pre-warmed a slash worker (spawn must stay on-demand "
        f"in slash.exec) — created_workers={created_workers}"
    )
    # Notify may be unregistered by both session.close (unconditional)
    # and the orphan-cleanup path; the key guarantee is that THIS session's
    # key gets unregistered (any prior close already popped the callback; the
    # duplicate is a no-op). Match on our own key, not the global count: the
    # registry is process-wide and a leaked _build thread from another
    # session.create test can append a foreign key here and falsely satisfy
    # a bare `>= 1`.
    assert own_key in unregistered_keys, (
        f"orphan notify registration was not unregistered — "
        f"{own_key} not in unregistered_keys={unregistered_keys}"
    )
    assert own_key not in registered_keys, (
        f"the abandoned build registered {own_key} for a closed session"
    )


@pytest.mark.real_agent_prewarm
def test_session_create_no_race_keeps_worker_alive(monkeypatch):
    """Regression guard: when session.close does NOT race, the build
    thread must install the notify normally and leave it alone (no
    over-eager cleanup) — and must not pre-warm a slash worker (spawn
    is on-demand in slash.exec)."""
    closed_workers: list[str] = []
    unregistered_keys: list[str] = []

    class _FakeWorker:
        def __init__(self, key, model, profile_home=None):
            self.key = key

        def close(self):
            closed_workers.append(self.key)

    class _FakeAgent:
        def __init__(self):
            self.model = "x"
            self.provider = "openrouter"
            self.base_url = ""
            self.api_key = ""

    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kwargs: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", _FakeWorker)
    monkeypatch.setattr(
        server,
        "_get_db",
        lambda: types.SimpleNamespace(create_session=lambda *a, **kw: None),
    )
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(
        _approval,
        "unregister_gateway_notify",
        lambda key: unregistered_keys.append(key),
    )
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    # Isolate from sibling-test leakage: daemon build threads from prior
    # session.create tests in the same shard process mutate the shared
    # ``server._sessions`` dict under ``_sessions_lock`` and can replace/pop
    # entries mid-run, which would flip this build thread's ``replaced`` check
    # to True and trigger a spurious unregister. Snapshot, clear, and restore
    # so this test sees only its own session regardless of shard composition.
    _saved_sessions = dict(server._sessions)
    server._sessions.clear()

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.create",
                "params": {"cols": 80},
            }
        )
        sid = resp["result"]["session_id"]

        # Wait for the build to finish (ready event inside session dict).
        session = server._sessions[sid]
        built = session["agent_ready"].wait(timeout=10.0)
        assert built, "agent build did not complete within timeout"

        # Build finished without a close race — nothing should have been
        # cleaned up by the orphan check.  Scope the assertions to THIS
        # test's own session_key: a daemon build thread leaked from a prior
        # session.create test in the same shard process can fire close/
        # unregister against its own (foreign) key after we've patched the
        # global hooks, polluting these lists.  Filtering by this session's
        # key keeps the regression intent (this session's worker/notify must
        # survive) while making the test immune to shard composition.
        # (flaky under -j 8: foreign key e.g. 20260629_210208_d4f545)
        own_key = session["session_key"]
        own_closed = [k for k in closed_workers if k == own_key]
        own_unregistered = [k for k in unregistered_keys if k == own_key]
        assert (
            own_closed == []
        ), f"build thread closed its own worker despite no race: {own_closed}"
        assert (
            own_unregistered == []
        ), f"build thread unregistered its own notify despite no race: {own_unregistered}"

        # No pre-warmed worker: slash.exec spawns on demand, so a fresh
        # session that hasn't run a worker-routed command carries None.
        assert session.get("slash_worker") is None
    finally:
        # Cleanup + restore sibling sessions we snapshotted.
        server._sessions.clear()
        server._sessions.update(_saved_sessions)


def test_get_db_degrades_cleanly_when_the_store_fails_to_open(monkeypatch):
    def _broken_open(_scope, **_kwargs):
        raise RuntimeError("locking protocol")

    monkeypatch.setattr(persistence_assembly, "open_persistence", _broken_open)
    monkeypatch.setattr(server, "_db", None)
    monkeypatch.setattr(server, "_db_error", None)

    assert server._get_db() is None
    assert server._db_error == "locking protocol"


def test_ensure_session_db_row_false_when_store_unavailable(monkeypatch):
    """Store unavailable → False, so prompt.submit can fail the send loudly
    instead of streaming into a store that will never save it (#98924)."""
    def _broken_open(_scope, **_kwargs):
        raise RuntimeError("utf-8 boom")

    monkeypatch.setattr(persistence_assembly, "open_persistence", _broken_open)
    monkeypatch.setattr(server, "_db", None)
    monkeypatch.setattr(server, "_db_error", None)

    assert server._ensure_session_db_row({"session_key": "k1"}) is False


def test_ensure_session_db_row_true_when_row_persisted(monkeypatch):
    created = _capture_session_rows(monkeypatch, lambda spec: spec.session_id)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")

    assert server._ensure_session_db_row({"session_key": "k1", "cwd": "/tmp"}) is True
    assert created == ["k1"]


def test_prompt_submit_fails_loudly_when_store_unavailable(monkeypatch):
    """A send with no persistable store must fail the RPC with a real error
    (desktop maps it to a toast) instead of streaming the message into a
    store that will never save it (#98924)."""
    monkeypatch.setattr(server, "_load_cfg", lambda: {"dashboard": {}})
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(server, "_db_error", "utf-8 decode failure")

    server._sessions["lost-sid"] = _session()
    try:
        resp = server.handle_request(
            {
                "id": "lost",
                "method": "prompt.submit",
                "params": {"session_id": "lost-sid", "text": "will vanish"},
            }
        )
    finally:
        server._sessions.pop("lost-sid", None)

    assert resp["error"]["code"] == 5072
    msg = resp["error"]["message"]
    assert "utf-8 decode failure" not in msg  # raw cause rides `data.details`, never the lead
    assert resp["error"]["data"]["code"] == "storage_unavailable"
    assert "utf-8 decode failure" in resp["error"]["data"]["details"]


@pytest.mark.real_agent_prewarm
def test_session_create_continues_when_state_db_is_unavailable(monkeypatch):
    class _FakeWorker:
        def __init__(self, key, model, profile_home=None):
            self.key = key

        def close(self):
            return None

    class _FakeAgent:
        def __init__(self):
            self.model = "x"
            self.provider = "openrouter"
            self.base_url = ""
            self.api_key = ""

    emits = []

    monkeypatch.setattr(server, "_make_agent", lambda sid, key, session_db=None, **_kwargs: _FakeAgent())
    monkeypatch.setattr(server, "_SlashWorker", _FakeWorker)
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(server, "_session_info", lambda _a, *a2: {"model": "x"})
    monkeypatch.setattr(server, "_probe_credentials", lambda _a: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: emits.append(a))

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    resp = server.handle_request(
        {"id": "1", "method": "session.create", "params": {"cols": 80}}
    )
    sid = resp["result"]["session_id"]
    session = server._sessions[sid]
    session["agent_ready"].wait(timeout=2.0)

    assert session["agent_error"] is None
    assert session["agent"] is not None
    assert not any(args and args[0] == "error" for args in emits)

    server._sessions.pop(sid, None)


def test_session_create_lazy_info_reports_desktop_contract(monkeypatch):
    """The lazy session.create info payload must carry desktop_contract, else
    the desktop GUI reads it as undefined and falsely warns "Backend out of
    date" on every launch even against a current backend."""

    class _FakeWorker:
        def __init__(self, key, model, profile_home=None):
            self.key = key

        def close(self):
            return None

    monkeypatch.setattr(server, "_SlashWorker", _FakeWorker)
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **kw: None)

    resp = server.handle_request(
        {"id": "1", "method": "session.create", "params": {"cols": 80}}
    )
    info = resp["result"]["info"]

    assert info["desktop_contract"] == server.DESKTOP_BACKEND_CONTRACT

    server._sessions.pop(resp["result"]["session_id"], None)


def test_session_activate_lazy_info_reports_desktop_contract():
    """Activating an already-live *lazy* session (agent not built yet) must
    still advertise desktop_contract. _live_session_payload falls back to
    _fallback_session_info while session["agent"] is None; the desktop reads a
    missing field as contract 0 and falsely warns "Backend out of date" against
    a current backend (#68392). The sibling session.create path was fixed in
    #36112; this pins the session.activate path."""
    import threading

    sid = "lazy-activate-contract"
    server._sessions[sid] = {
        "agent": None,
        "created_at": 123.0,
        "history": [],
        "history_lock": threading.RLock(),
        "last_active": 123.0,
        "running": False,
        "session_key": sid,
        "transport": server._stdio_transport,
    }
    try:
        resp = server.handle_request(
            {
                "id": "activate-lazy",
                "method": "session.activate",
                "params": {"session_id": sid},
            }
        )
        info = resp["result"]["info"]
        assert info["lazy"] is True
        assert info["desktop_contract"] == server.DESKTOP_BACKEND_CONTRACT
    finally:
        server._sessions.pop(sid, None)


def test_session_list_returns_clean_error_when_state_db_is_unavailable(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(server, "_db_error", "locking protocol")

    resp = server.handle_request({"id": "1", "method": "session.list", "params": {}})

    assert "error" in resp
    assert resp["error"]["data"]["code"] == "storage_unavailable"
    assert resp["error"]["data"]["details"] == "locking protocol"


# --------------------------------------------------------------------------
# session.delete — TUI resume picker `d` key
# --------------------------------------------------------------------------


def test_session_list_honors_params_profile_opens_profile_db(monkeypatch, tmp_path):
    """Issue #62503: session.list must read the profile's state.db, not launch."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    (profile_home / "state.db").write_bytes(b"")
    seen: dict = {}

    class LaunchDB(_HandleRepositories):
        scope = types.SimpleNamespace(profile_dir=tmp_path)

        def list_sessions(self, _query, _window, *, compact_rows=False):
            seen["launch"] = True
            return _listing([{"id": "launch-1", "source": "tui", "title": "L"}])

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            seen["db_path"] = db_path
            self.scope = types.SimpleNamespace(profile_dir=Path(db_path).parent)

        def list_sessions(self, _query, _window, *, compact_rows=False):
            seen["profile"] = True
            return _listing([
                {
                    "id": "ml-1",
                    "source": "tui",
                    "title": "M",
                    "preview": "",
                    "started_at": 1,
                    "message_count": 1,
                }
            ])

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(server, "_profile_home", lambda p: profile_home if p == "mlperf" else None)
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    monkeypatch.setattr(
        "hermes_cli.web_server_sessions._open_session_db_at_path",
        lambda db_path, *, read_only: ProfileDB(db_path=db_path),
    )
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB)

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.list",
            "params": {"profile": "mlperf", "limit": 5},
        }
    )
    assert "result" in resp, resp
    assert resp["result"]["sessions"][0]["id"] == "ml-1"
    assert seen.get("profile") is True
    assert seen.get("launch") is None
    assert str(seen.get("db_path")).endswith("state.db")
    assert seen.get("closed") is True


def test_session_most_recent_honors_params_profile(monkeypatch, tmp_path):
    """Issue #62503: session.most_recent must not return the launch profile tip."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)

    class LaunchDB(_HandleRepositories):
        def list_sessions(self, _query, _window, *, compact_rows=False):
            return _listing([{"id": "launch-tip", "source": "tui", "title": "L", "started_at": 9}])

    class ProfileDB2(_HandleRepositories):
        def __init__(self, db_path=None):
            self.db_path = db_path

        def list_sessions(self, _query, _window, *, compact_rows=False):
            return _listing([
                {"id": "tool-noise", "source": "tool", "title": "t", "started_at": 9},
                {"id": "ml-tip", "source": "desktop", "title": "M", "started_at": 3},
            ])

        def close(self):
            pass

    monkeypatch.setattr(server, "_profile_home", lambda p: profile_home if p == "mlperf" else None)
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    monkeypatch.setattr(
        "hermes_cli.web_server_sessions._open_session_db_at_path",
        lambda db_path, *, read_only: ProfileDB2(db_path=db_path),
    )
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB2)

    resp = server.handle_request(
        {
            "id": "1",
            "method": "session.most_recent",
            "params": {"profile": "mlperf"},
        }
    )
    assert resp["result"]["session_id"] == "ml-tip"


def test_handoff_request_uses_session_profile_home(monkeypatch, tmp_path):
    """Handoff validation must read the owning session's gateway config."""
    import contextlib

    from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
    from hermes_cli.config import get_hermes_home
    from tui_gateway import methods_session

    methods_session.register(server)
    profile_home = tmp_path / "profiles" / "coder"
    profile_home.mkdir(parents=True)
    seen_homes = []

    def load_config():
        home = get_hermes_home()
        seen_homes.append(home)
        config = GatewayConfig()
        if home == profile_home:
            config.platforms[Platform.DISCORD] = PlatformConfig(
                enabled=True,
                home_channel=HomeChannel(
                    platform=Platform.DISCORD,
                    chat_id="discord-home",
                    name="Hermes / #chat-coding",
                ),
            )
        return config

    class ProfileDB(_HandleRepositories):
        def get(self, _key):
            return _stored({"id": _key})

        def request_handoff(self, *, session_id, platform):
            return platform == "discord"

    @contextlib.contextmanager
    def profile_db(_session):
        yield ProfileDB()

    monkeypatch.setattr("gateway.config.load_gateway_config", load_config)
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda _session: None)
    monkeypatch.setattr(server, "_session_db", profile_db)
    _fakes_are_handles(monkeypatch, ProfileDB)
    server._sessions["handoff-profile"] = {
        "running": False,
        "session_key": "desktop-coder-session",
        "profile_home": str(profile_home),
    }
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "handoff.request",
                "params": {
                    "session_id": "handoff-profile",
                    "platform": "discord",
                },
            }
        )
    finally:
        server._sessions.pop("handoff-profile", None)

    assert "result" in resp, resp
    assert resp["result"]["queued"] is True
    assert seen_homes == [profile_home]
    assert get_hermes_home() != profile_home


def test_session_create_reports_requested_profile_name(monkeypatch, tmp_path):
    """Issue #62503: session.create info.profile_name must not always be launch."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)

    def _clear():
        for session in list(server._sessions.values()):
            server._teardown_session(session)
        server._sessions.clear()

    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda *a, **k: None)
    monkeypatch.setattr(server, "_completion_cwd", lambda params=None: str(tmp_path))
    monkeypatch.setattr(server, "_profile_home", lambda p: profile_home if p == "mlperf" else None)
    monkeypatch.setattr(server, "_current_profile_name", lambda: "default")
    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *a, **k: (None, None))
    _clear()
    try:
        resp = server._methods["session.create"]("r1", {"profile": "mlperf", "cols": 80})
        assert "result" in resp, resp
        assert resp["result"]["info"]["profile_name"] == "mlperf"
        sid = resp["result"]["session_id"]
        assert server._sessions[sid]["profile_home"] == str(profile_home)
    finally:
        _clear()


def test_session_title_uses_session_profile_db_not_launch(monkeypatch, tmp_path):
    """session.title on a non-launch profile session must not touch launch DB."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    seen: dict = {}

    class LaunchDB(_HandleRepositories):
        def get_title(self, _key):
            seen["launch_read"] = True
            return "from-launch"

        def set_title(self, _key, _title):
            seen["launch_write"] = True
            return True

        def get(self, _key):
            return _stored({"id": _key, "title": "from-launch"})

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            self.db_path = db_path
            seen["db_path"] = db_path

        def get_title(self, _key):
            return seen.get("title")

        def get(self, _key):
            if "title" in seen:
                return _stored({"id": _key, "title": seen["title"]})
            return None

        def set_title(self, _key, title):
            seen["title"] = title
            seen["profile_write"] = True
            return True

        def close(self):
            seen["closed"] = True

    server._sessions["sid"] = {
        "session_key": "ml-sess",
        "history": [],
        "history_lock": __import__("threading").Lock(),
        "running": False,
        "pending_title": None,
        "profile_home": str(profile_home),
        "agent": None,
        "created_at": 1.0,
        "last_active": 1.0,
    }
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB)
    try:
        set_resp = server.handle_request(
            {
                "id": "1",
                "method": "session.title",
                "params": {"session_id": "sid", "title": "profile-title"},
            }
        )
        assert "result" in set_resp, set_resp
        assert set_resp["result"]["title"] == "profile-title"
        assert seen.get("profile_write") is True
        assert seen.get("launch_write") is None
        assert str(seen.get("db_path")).endswith("state.db")

        get_resp = server.handle_request(
            {"id": "2", "method": "session.title", "params": {"session_id": "sid"}}
        )
        assert get_resp["result"]["title"] == "profile-title"
        assert seen.get("launch_read") is None
    finally:
        server._sessions.pop("sid", None)


def test_session_history_uses_session_profile_db(monkeypatch, tmp_path):
    """session.history must read durable messages from the profile state.db."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    seen: dict = {}

    class LaunchDB(_HandleRepositories):
        def read_conversation(self, _key, _request):
            seen["launch"] = True
            return _replay([{"role": "user", "content": "launch"}])

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            seen["db_path"] = db_path

        def read_conversation(self, _key, _request):
            seen["profile"] = True
            return _replay([{"role": "user", "content": "from-profile"}])

        def close(self):
            seen["closed"] = True

    server._sessions["sid"] = {
        "session_key": "ml-sess",
        "history": [{"role": "user", "content": "mem"}],
        "history_lock": __import__("threading").Lock(),
        "running": False,
        "profile_home": str(profile_home),
        "agent": None,
        "created_at": 1.0,
        "last_active": 1.0,
    }
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB)
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.history", "params": {"session_id": "sid"}}
        )
        assert "result" in resp, resp
        assert seen.get("profile") is True
        assert seen.get("launch") is None
        # Count comes from profile-backed conversation (1 msg), not bare mem list alone.
        assert resp["result"]["count"] == 1
    finally:
        server._sessions.pop("sid", None)


def test_session_history_ships_durable_row_ids(monkeypatch):
    """session.history must request row-id stamps — clients resolve truncation
    targets by content against this projection (#87059 client half)."""
    seen: dict = {}

    class _Db(_HandleRepositories):
        def read_conversation(self, _key, request):
            seen["include_row_ids"] = request.include_row_ids

            return _replay([
                {"role": "user", "content": "hello", "_row_id": 41},
                {"role": "assistant", "content": "hi"},
            ])

    server._sessions["rowid-hist-sid"] = {
        "session_key": "rowid-sess",
        "history": [],
        "history_lock": __import__("threading").Lock(),
        "running": False,
        "agent": None,
        "created_at": 1.0,
        "last_active": 1.0,
    }
    monkeypatch.setattr(server, "_get_db", lambda: _Db())
    _fakes_are_handles(monkeypatch, _Db)
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.history", "params": {"session_id": "rowid-hist-sid"}}
        )
        assert "result" in resp, resp
        assert seen.get("include_row_ids") is True
        user_rows = [m for m in resp["result"]["messages"] if m.get("role") == "user"]
        assert user_rows and user_rows[0].get("row_id") == 41
    finally:
        server._sessions.pop("rowid-hist-sid", None)


def test_session_status_uses_session_profile_db(monkeypatch, tmp_path):
    """session.status must load meta from the session profile state.db."""
    profile_home = tmp_path / "profiles" / "mlperf"
    profile_home.mkdir(parents=True)
    seen: dict = {}

    class LaunchDB(_HandleRepositories):
        def get(self, _key):
            seen["launch"] = True
            return _stored({"id": _key, "title": "launch-title", "started_at": 1})

    class ProfileDB(_HandleRepositories):
        def __init__(self, db_path=None):
            seen["db_path"] = db_path

        def get(self, _key):
            seen["profile"] = True
            return _stored({"id": _key, "title": "profile-title", "started_at": 42})

        def close(self):
            seen["closed"] = True

    server._sessions["sid"] = {
        "session_key": "ml-sess",
        "history": [],
        "history_lock": __import__("threading").Lock(),
        "running": False,
        "profile_home": str(profile_home),
        "agent": None,
        "created_at": 1.0,
        "last_active": 1.0,
    }
    monkeypatch.setattr(server, "_get_db", lambda: LaunchDB())
    _stores_open_as(monkeypatch, ProfileDB)
    _fakes_are_handles(monkeypatch, LaunchDB, ProfileDB)
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.status", "params": {"session_id": "sid"}}
        )
        assert "result" in resp, resp
        assert "profile-title" in resp["result"]["output"]
        assert seen.get("profile") is True
        assert seen.get("launch") is None
    finally:
        server._sessions.pop("sid", None)
