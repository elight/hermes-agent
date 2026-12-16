"""session.close teardown, ws-orphan reaping, transport close/rebind, session.init reset hook."""
import threading
import types
from tools import async_delegation as ad
from tui_gateway import server

from ._helpers import (
    _ResumeStore,
    _dispatch_sync,
    _fakes_are_handles,
    _session,
    _stored,
)


def test_session_close_commits_memory_and_fires_finalize_hook(monkeypatch):
    calls = {"hooks": []}

    agent = types.SimpleNamespace(session_id="session-key")
    agent.commit_memory_session = lambda history: calls.setdefault("history", history)
    server._sessions["sid"] = _session(
        agent=agent, history=[{"role": "user", "content": "hello"}]
    )
    monkeypatch.setattr(
        server,
        "_notify_session_boundary",
        lambda event, session_id, *_args: calls["hooks"].append((event, session_id)),
    )

    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.close", "params": {"session_id": "sid"}}
        )
        assert resp["result"]["closed"] is True
        assert calls["history"] == [{"role": "user", "content": "hello"}]
        assert ("on_session_finalize", "session-key") in calls["hooks"]
    finally:
        server._sessions.pop("sid", None)


def test_session_close_releases_resume_lock_before_slow_teardown(monkeypatch):
    """One slow session finalizer must not stall unrelated session.resume RPCs."""
    teardown_started = threading.Event()
    release_teardown = threading.Event()
    response = {}

    def _slow_teardown(_session, *, end_reason="tui_close"):
        assert end_reason == "tui_close"
        teardown_started.set()
        assert release_teardown.wait(timeout=2.0)

    monkeypatch.setattr(server, "_teardown_session", _slow_teardown)
    server._sessions["slow-close"] = _session()

    def _close():
        response.update(
            server.handle_request(
                {
                    "id": "close",
                    "method": "session.close",
                    "params": {"session_id": "slow-close"},
                }
            )
        )

    thread = threading.Thread(target=_close)
    thread.start()
    acquired = False
    try:
        assert teardown_started.wait(timeout=1.0)
        assert "slow-close" not in server._sessions
        acquired = server._session_resume_lock.acquire(timeout=0.2)
        assert acquired, "slow teardown kept the global resume lock held"
    finally:
        if acquired:
            server._session_resume_lock.release()
        release_teardown.set()
        thread.join(timeout=2.0)
        server._sessions.pop("slow-close", None)

    assert not thread.is_alive()
    assert response["result"] == {"closed": True, "messages": []}


def test_session_close_settles_active_turn_before_teardown(monkeypatch):
    """Close must not tear down agent resources while their turn is unwinding."""
    turn_started = threading.Event()
    release_turn = threading.Event()
    teardown_started = threading.Event()
    response = {}

    def _turn():
        turn_started.set()
        assert release_turn.wait(timeout=2.0)

    def _teardown(_session, *, end_reason="tui_close"):
        if end_reason == "tui_close":
            teardown_started.set()

    session = _session()
    run_thread = threading.Thread(target=_turn)
    session["_run_thread"] = run_thread
    server._sessions["settle-close"] = session
    monkeypatch.setattr(server, "_teardown_session", _teardown)
    monkeypatch.setattr(
        server, "_TURN_SETTLE_BEFORE_CLOSE_SECONDS", 1.0, raising=False
    )

    close_thread = threading.Thread(
        target=lambda: response.update(
            server.handle_request(
                {
                    "id": "close",
                    "method": "session.close",
                    "params": {"session_id": "settle-close"},
                }
            )
        )
    )
    run_thread.start()
    close_thread.start()
    try:
        assert turn_started.wait(timeout=1.0)
        assert not teardown_started.wait(timeout=0.1)
        release_turn.set()
        close_thread.join(timeout=2.0)
    finally:
        release_turn.set()
        run_thread.join(timeout=2.0)
        close_thread.join(timeout=2.0)
        server._sessions.pop("settle-close", None)

    assert not close_thread.is_alive()
    assert teardown_started.is_set()
    assert response["result"] == {"closed": True, "messages": []}


def test_ws_orphan_reap_interrupts_isolated_turn_then_reaps(monkeypatch):
    callbacks = []
    interrupted = []
    torn_down = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    class _Supervisor:
        def interrupt(self, sid, *, request_id=None):
            interrupted.append((sid, request_id))

    session = _session(
        agent=None,
        agent_ready=threading.Event(),
        transport=server._detached_ws_transport,
        running=True,
        _compute_host_active=True,
        history=[{"role": "assistant", "content": "partial"}],
        queued_prompt={"text": "must not run"},
    )
    server._sessions["isolated-sid"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        server, "_load_cfg", lambda: {"dashboard": {"turn_isolation": True}}
    )
    monkeypatch.setattr(
        server, "_get_compute_host_supervisor", lambda _cfg=None: _Supervisor()
    )
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda claimed, *, end_reason: torn_down.append((claimed, end_reason)) or True,
    )

    try:
        server._schedule_ws_orphan_reap("isolated-sid")
        callbacks.pop(0)()

        assert interrupted == [("isolated-sid", "client-gone-isolated-sid")]
        assert session["_turn_cancel_requested"] is True
        assert session["queued_prompt"] is None
        assert session["history"] == [{"role": "assistant", "content": "partial"}]
        assert len(callbacks) == 1

        callbacks.pop(0)()

        assert interrupted == [("isolated-sid", "client-gone-isolated-sid")]
        assert len(callbacks) == 1

        session["running"] = False
        callbacks.pop(0)()

        assert "isolated-sid" not in server._sessions
        assert torn_down == [(session, "ws_orphan_reap")]
    finally:
        server._sessions.pop("isolated-sid", None)


def test_ws_orphan_reap_spares_turn_reattached_within_grace(monkeypatch):
    callbacks = []
    interrupted = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)

        def start(self):
            return None

    class _LiveThread:
        def is_alive(self):
            return True

    class _LiveTransport:
        def write(self, *_args, **_kwargs):
            return True

    disconnecting_transport = _LiveTransport()
    session = _session(
        agent=types.SimpleNamespace(
            interrupt=lambda: interrupted.append("interrupted")
        ),
        transport=disconnecting_transport,
        running=True,
        _run_thread=_LiveThread(),
    )
    server._sessions["reattached-sid"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_load_cfg", dict)

    try:
        server._close_sessions_for_transport(disconnecting_transport)
        assert session["transport"] is server._detached_ws_transport

        session["transport"] = _LiveTransport()
        callbacks.pop(0)()

        assert interrupted == []
        assert "reattached-sid" in server._sessions
        assert callbacks == []
    finally:
        server._sessions.pop("reattached-sid", None)


def test_session_resume_does_not_rebind_after_client_gone_interrupt_claim(monkeypatch):
    class _DB(_ResumeStore):
        def get(self, session_id):
            assert session_id == "stored-sid"
            return _stored({"id": session_id, "cwd": "/tmp"})

    _fakes_are_handles(monkeypatch, _DB)
    live_transport = object()
    session = _session(
        session_key="stored-sid",
        transport=server._detached_ws_transport,
        running=True,
        _client_gone_interrupt_requested=True,
    )
    server._sessions["live-sid"] = session
    monkeypatch.setattr(server, "_get_db", lambda: _DB())
    monkeypatch.setattr(server, "current_transport", lambda: live_transport)

    try:
        response = server.handle_request(
            {
                "id": "resume-after-claim",
                "method": "session.resume",
                "params": {"session_id": "stored-sid"},
            }
        )

        assert response is not None
        assert response["error"]["code"] == 4009
        assert session["transport"] is server._detached_ws_transport
    finally:
        server._sessions.pop("live-sid", None)


def test_ws_orphan_reap_defers_running_turn_for_active_delegation(monkeypatch):
    callbacks = []
    interrupted = []
    delegation_active = iter((True, False, False))

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)

        def start(self):
            return None

    class _LiveThread:
        def is_alive(self):
            return True

    def _interrupt():
        interrupted.append("interrupted")
        session["running"] = False

    session = _session(
        agent=types.SimpleNamespace(interrupt=_interrupt),
        transport=server._detached_ws_transport,
        running=True,
        _run_thread=_LiveThread(),
    )
    server._sessions["delegating-turn"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(
        server,
        "_session_has_active_delegations",
        lambda *_args, **_kwargs: next(delegation_active),
    )
    monkeypatch.setattr(server, "_teardown_popped_session", lambda *_args, **_kwargs: True)

    try:
        server._schedule_ws_orphan_reap("delegating-turn")
        callbacks.pop(0)()

        assert interrupted == []
        assert len(callbacks) == 1

        callbacks.pop(0)()

        assert interrupted == ["interrupted"]
        assert len(callbacks) == 1

        callbacks.pop(0)()
        assert "delegating-turn" not in server._sessions
    finally:
        server._sessions.pop("delegating-turn", None)


def test_ws_orphan_reap_interrupts_in_process_turn(monkeypatch):
    callbacks = []
    interrupted = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)

        def start(self):
            return None

    class _LiveThread:
        def is_alive(self):
            return True

    def _interrupt():
        interrupted.append("interrupted")
        session["running"] = False

    session = _session(
        agent=types.SimpleNamespace(interrupt=_interrupt),
        transport=server._detached_ws_transport,
        running=True,
        _run_thread=_LiveThread(),
    )
    server._sessions["inline-sid"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_load_cfg", dict)

    try:
        server._schedule_ws_orphan_reap("inline-sid")
        callbacks.pop(0)()

        assert interrupted == ["interrupted"]
        assert session["_turn_cancel_requested"] is True
        assert len(callbacks) == 1
    finally:
        server._sessions.pop("inline-sid", None)


def test_ws_disconnect_running_sidecar_still_closes_without_orphan_timer(monkeypatch):
    closed = []
    scheduled = []
    transport = object()
    server._sessions["sidecar-sid"] = _session(
        transport=transport,
        running=True,
        close_on_disconnect=True,
    )
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda session, *, end_reason: closed.append((session["_sid"], end_reason)) or True,
    )
    monkeypatch.setattr(
        server, "_schedule_ws_orphan_reap", lambda sid: scheduled.append(sid)
    )

    try:
        reaped, detached = server._close_sessions_for_transport(transport)

        assert (reaped, detached) == (1, 0)
        assert closed == [("sidecar-sid", "ws_disconnect")]
        assert scheduled == []
    finally:
        server._sessions.pop("sidecar-sid", None)


def test_ws_orphan_reap_releases_resume_lock_before_slow_teardown(monkeypatch):
    """Grace reaping claims under the lock but finalizes after releasing it."""
    scheduled = {}
    teardown_started = threading.Event()
    release_teardown = threading.Event()

    class _Timer:
        def __init__(self, _delay, callback):
            scheduled["callback"] = callback

        def start(self):
            return None

    def _slow_teardown(_session, *, end_reason="tui_close"):
        assert end_reason == "ws_orphan_reap"
        teardown_started.set()
        assert release_teardown.wait(timeout=10.0)

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_teardown_session", _slow_teardown)
    # The reap's delegation check reads the session row from the launch store; open that handle
    # before the timer fires so the wait below measures lock release, not a cold state.db open.
    server._get_db()
    server._sessions["slow-orphan"] = _session(
        transport=server._detached_ws_transport,
        running=False,
    )

    server._schedule_ws_orphan_reap("slow-orphan")
    thread = threading.Thread(target=scheduled["callback"])
    thread.start()
    acquired = False
    try:
        assert teardown_started.wait(timeout=10.0)
        assert "slow-orphan" not in server._sessions
        acquired = server._session_resume_lock.acquire(timeout=2.0)
        assert acquired, "orphan teardown kept the global resume lock held"
    finally:
        if acquired:
            server._session_resume_lock.release()
        release_teardown.set()
        thread.join(timeout=10.0)
        server._sessions.pop("slow-orphan", None)

    assert not thread.is_alive()


def test_ws_orphan_reap_reschedules_while_mid_turn_then_reaps(monkeypatch):
    """A detached session that is still running must keep the reap timer (#85578)."""
    callbacks = []
    torn_down = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        server,
        "_teardown_session",
        lambda session, *, end_reason="tui_close": torn_down.append(
            (session, end_reason)
        ),
    )
    live = _session(
        transport=server._detached_ws_transport,
        running=True,
    )
    server._sessions["midturn-sid"] = live

    try:
        server._schedule_ws_orphan_reap("midturn-sid")
        callbacks.pop(0)()

        assert "midturn-sid" in server._sessions
        assert len(callbacks) == 1
        assert torn_down == []

        live["running"] = False
        callbacks.pop(0)()

        assert "midturn-sid" not in server._sessions
        assert len(torn_down) == 1
        assert torn_down[0][1] == "ws_orphan_reap"
    finally:
        server._sessions.pop("midturn-sid", None)


def test_ws_orphan_reap_waits_for_active_delegation_then_reaps(monkeypatch):
    from tools import async_delegation

    callbacks = []
    torn_down = []
    delegation_id = "deleg_ws_orphan_reap_test"

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        server,
        "_teardown_session",
        lambda session, *, end_reason="tui_close": torn_down.append(
            (session, end_reason)
        ),
    )
    server._sessions["delegating-sid"] = _session(
        transport=server._detached_ws_transport,
        running=False,
    )
    with async_delegation._records_lock:
        async_delegation._records[delegation_id] = {
            "status": "running",
            "origin_ui_session_id": "delegating-sid",
        }

    try:
        server._schedule_ws_orphan_reap("delegating-sid")
        callbacks.pop(0)()

        assert "delegating-sid" in server._sessions
        assert len(callbacks) == 1
        assert torn_down == []

        with async_delegation._records_lock:
            async_delegation._records[delegation_id]["status"] = "completed"
        callbacks.pop(0)()

        assert "delegating-sid" not in server._sessions
        assert len(torn_down) == 1
        assert torn_down[0][1] == "ws_orphan_reap"
    finally:
        server._sessions.pop("delegating-sid", None)
        with async_delegation._records_lock:
            async_delegation._records.pop(delegation_id, None)


def test_ws_orphan_reap_retries_when_delegation_lookup_fails(monkeypatch):
    from tools import async_delegation

    callbacks = []
    torn_down = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    def _raise_lookup_error(*_args, **_kwargs):
        raise RuntimeError("delegation registry unavailable")

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        async_delegation, "has_live_for_session", _raise_lookup_error
    )
    monkeypatch.setattr(
        server,
        "_teardown_session",
        lambda session, *, end_reason="tui_close": torn_down.append(
            (session, end_reason)
        ),
    )
    server._sessions["lookup-error-sid"] = _session(
        transport=server._detached_ws_transport,
        running=False,
    )

    try:
        server._schedule_ws_orphan_reap("lookup-error-sid")
        callbacks.pop(0)()

        assert "lookup-error-sid" in server._sessions
        assert len(callbacks) == 1
        assert torn_down == []
    finally:
        server._sessions.pop("lookup-error-sid", None)


def test_finalize_session_closes_slash_worker(monkeypatch):
    """_finalize_session closes the slash_worker subprocess itself.

    Regression for #38095: the worker cleanup used to live only in the
    callers (_teardown_session / _shutdown_sessions), so any code path that
    finalized a session without going through them leaked the worker. Folding
    close() into the single _finalized-guarded chokepoint makes the cleanup
    defense-in-depth and idempotent.
    """
    closed = {"count": 0}

    class _FakeWorker:
        def close(self):
            closed["count"] += 1

    monkeypatch.setattr(server, "_notify_session_boundary", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)

    session = _session(slash_worker=_FakeWorker())

    server._finalize_session(session)
    assert closed["count"] == 1
    assert session.get("_finalized") is True

    # Idempotent: a second finalize (or a follow-up teardown) must not
    # re-close the worker — the _finalized guard short-circuits.
    server._finalize_session(session)
    server._teardown_session(session)
    assert closed["count"] == 1


def test_close_transport_rebinds_session_to_remaining_viewer(monkeypatch):
    """Closing a pop-out window's transport must leave the session with the
    still-open window instead of stranding it on the drop sentinel (#83716).

    The rebind #83716 added is gone; multi-client fan-out subsumes it. Both
    windows are attached to the slot at once, so the pop-out is a fan-out peer
    rather than a viewer waiting to be promoted, and closing it detaches that
    peer while retaining the surviving ordered mailbox. This pins the same
    guarantee through the mechanism that replaced the rebind: the session is
    not parked, not reaped, not handed to the orphan reaper, and the surviving
    window keeps receiving frames.
    """
    reap_calls = []
    monkeypatch.setattr(server, "_schedule_ws_orphan_reap", lambda sid: reap_calls.append(sid))

    class _LiveTransport:
        def __init__(self):
            self.frames = []
            self.received = threading.Event()

        def write(self, obj=None, *a, **k):
            self.frames.append(obj)
            self.received.set()
            return True

    main = _LiveTransport()
    popout = _LiveTransport()
    session = _session(transport=None, running=False)
    # Build the state the way production does: every window that resumes goes
    # through _live_session_payload, which attaches it into the slot and then
    # stamps it into the viewers registry.
    server._attach_session_transport(session, main)
    server._attach_session_transport(session, popout)
    session["viewers"] = {main: 100.0, popout: 200.0}
    server._sessions["multi-sid"] = session
    assert isinstance(session["transport"], server.FanoutTransport)

    try:
        reaped, detached = server._close_sessions_for_transport(popout)

        assert reaped == 0 and detached == 0
        assert server._session_transport_contains(session, main)
        assert not server._session_transport_contains(session, popout)
        assert "multi-sid" not in reap_calls
        assert server._ws_session_is_orphaned(session) is False

        # And it is still a working stream, not just a surviving reference.
        server._emit("message.delta", "multi-sid", {"text": "still here"})
        assert main.received.wait(timeout=5)
        assert [(f.get("params") or {}).get("type") for f in main.frames] == [
            "message.delta"
        ]
        assert popout.frames == []
    finally:
        # The fake slot must not outlive the test: _sessions is module state and
        # later sweeps would walk it.
        server._sessions.pop("multi-sid", None)


def test_close_transport_detaches_when_no_viewers_remain(monkeypatch):
    """The last viewer closing still lands the session on the drop sentinel
    and schedules the grace reap (unchanged single-window behavior)."""
    reap_calls = []
    monkeypatch.setattr(server, "_schedule_ws_orphan_reap", lambda sid: reap_calls.append(sid))

    class _LiveTransport:
        def write(self, *a, **k):
            return True

    only = _LiveTransport()
    session = _session(transport=only, running=False)
    session["viewers"] = {only: 100.0}
    server._sessions["solo-sid"] = session

    reaped, detached = server._close_sessions_for_transport(only)

    assert reaped == 0 and detached == 1
    assert session["transport"] is server._detached_ws_transport
    assert reap_calls == ["solo-sid"]


def test_close_transport_skips_dead_remaining_viewers(monkeypatch):
    """A viewer whose socket is already dead must not hold the session open.

    #83716's rebind refused to hand the session to a dead viewer; fan-out
    membership keeps that filter through _transport_is_live_peer, which is what
    decides whether anything survives the departing client. Both windows are
    ATTACHED here, which is the state production builds — a viewer that was
    never attached leaves the slot single-client and exercises the ordinary park
    path instead of this one.
    """
    reap_calls = []
    monkeypatch.setattr(server, "_schedule_ws_orphan_reap", lambda sid: reap_calls.append(sid))

    class _LiveTransport:
        def write(self, *a, **k):
            return True

    dead = _LiveTransport()
    popout = _LiveTransport()
    session = _session(transport=None, running=False)
    server._attach_session_transport(session, dead)
    server._attach_session_transport(session, popout)
    session["viewers"] = {dead: 100.0, popout: 200.0}
    assert isinstance(session["transport"], server.FanoutTransport)
    # The socket goes away without a disconnect reaching the gateway; the latch
    # _transport_is_dead reads is the only trace it leaves behind.
    dead._closed = True
    server._sessions["dead-viewer-sid"] = session

    try:
        reaped, detached = server._close_sessions_for_transport(popout)

        assert reaped == 0 and detached == 1
        assert session["transport"] is server._detached_ws_transport
        assert reap_calls == ["dead-viewer-sid"]
    finally:
        server._sessions.pop("dead-viewer-sid", None)


def test_live_session_payload_registers_transport_as_viewer():
    """Resume/activate through _live_session_payload must register the caller
    as a viewer so the disconnect path has something to re-bind to (#83716)."""
    class _LiveTransport:
        def write(self, *a, **k):
            return True

    t = _LiveTransport()
    session = _session(transport=server._detached_ws_transport, running=False)
    server._live_session_payload("viewer-sid", session, transport=t)

    assert session["transport"] is t
    assert t in session.get("viewers", {})


def test_ws_orphan_reap_spares_reattached_session(monkeypatch):
    """A session that rebinds a live transport is NOT considered orphaned."""

    class _LiveTransport:
        def write(self, *a, **k):
            return True

    # Reattached: transport is a live (non-stdio) transport.
    reattached = _session(transport=_LiveTransport(), running=False)
    assert server._ws_session_is_orphaned(reattached) is False

    # Mid-turn sessions are also spared even if detached.
    mid_turn = _session(transport=server._detached_ws_transport, running=True)
    assert server._ws_session_is_orphaned(mid_turn) is False

    # Already finalized sessions are spared (idempotency).
    done = _session(
        transport=server._detached_ws_transport,
        running=False,
        _finalized=True,
    )
    assert server._ws_session_is_orphaned(done) is False


def test_resume_rebind_cancels_pending_ws_orphan_reap(monkeypatch):
    """Re-binding a live transport via _live_session_payload must cancel the
    pending ws-orphan reap Timer (storm killer, part 1)."""
    cancelled = []

    class _Timer:
        def __init__(self, _delay, fn):
            self.fn = fn

        def start(self):
            return None

        def cancel(self):
            cancelled.append(self)

    class _LiveTransport:
        def write(self, *a, **k):
            return True

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    session = _session(transport=server._detached_ws_transport, running=False)
    server._sessions["cancel-sid"] = session

    try:
        server._schedule_ws_orphan_reap("cancel-sid")
        assert "cancel-sid" in server._pending_ws_reaps

        server._live_session_payload("cancel-sid", session, transport=_LiveTransport())

        assert "cancel-sid" not in server._pending_ws_reaps
        assert len(cancelled) == 1
    finally:
        server._sessions.pop("cancel-sid", None)
        server._pending_ws_reaps.pop("cancel-sid", None)


def test_claim_or_reuse_live_winner_cancels_pending_reap(monkeypatch):
    """The winner's pending reap is cancelled only once guarded reuse is accepted."""
    cancelled = []

    class _Timer:
        def __init__(self, _delay, fn):
            self.fn = fn

        def start(self):
            return None

        def cancel(self):
            cancelled.append(self)

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    agent = types.SimpleNamespace(session_id="stored-claim")
    winner = _session(
        agent=agent,
        session_key="stored-claim",
        transport=server._detached_ws_transport,
        running=False,
    )
    server._sessions["winner-sid"] = winner

    try:
        server._schedule_ws_orphan_reap("winner-sid")
        assert "winner-sid" in server._pending_ws_reaps

        live = server._claim_or_reuse_live(
            "fresh-sid", "stored-claim", _session(), None
        )

        assert live == ("winner-sid", winner)
        assert "winner-sid" in server._pending_ws_reaps
        assert cancelled == []
        assert winner["transport"] is server._detached_ws_transport

        transport = object()
        monkeypatch.setattr(server, "current_transport", lambda: transport)
        ctx = server._Resume(1, {"omit_messages": True}, "stored-claim")
        response = server._resume_reuse_live(ctx, *live)

        assert response["result"]["session_id"] == "winner-sid"
        assert winner["transport"] is transport
        assert "winner-sid" not in server._pending_ws_reaps
        assert len(cancelled) == 1
    finally:
        server._sessions.pop("winner-sid", None)
        server._sessions.pop("fresh-sid", None)
        server._pending_ws_reaps.pop("winner-sid", None)


def test_superseded_runtime_finalized_without_reclaimed_broadcast(monkeypatch):
    """When a resume mints a fresh runtime for a stored id whose prior runtime
    is sentinel-parked, the old record is finalized quietly with end_reason
    superseded_by_resume — no session.reclaimed broadcast, and its pending
    reap Timer is cancelled (storm killer, part 2)."""
    cancelled = []
    broadcasts = []
    torn_down = []

    class _Timer:
        def __init__(self, _delay, fn):
            self.fn = fn

        def start(self):
            return None

        def cancel(self):
            cancelled.append(self)

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        server,
        "_broadcast_global_event",
        lambda event, payload=None: broadcasts.append((event, payload)),
    )
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda popped, *, end_reason: torn_down.append((popped, end_reason)) or True,
    )
    monkeypatch.setattr(server, "_register_session_cwd", lambda _s: None)

    old_agent = types.SimpleNamespace(session_id="stored-super")
    old = _session(
        agent=old_agent,
        session_key="stored-super",
        transport=server._detached_ws_transport,
        running=False,
    )
    server._sessions["old-sid"] = old
    fresh = _session(session_key="stored-super")

    try:
        server._schedule_ws_orphan_reap("old-sid")
        assert "old-sid" in server._pending_ws_reaps

        # The old runtime looks live to _find_live_session_by_key, so make it
        # invisible the way a real mint path would (its client is gone and the
        # resume slow path only mints after the fast path found no live match:
        # mark it finalized-for-lookup via a different stored key is wrong —
        # instead simulate the mint race by removing it from lookup).
        old["_finalized"] = False
        monkeypatch.setattr(server, "_find_live_session_by_key", lambda _k, *_a: None)

        result = server._claim_or_reuse_live("new-sid", "stored-super", fresh, None)

        assert result is None
        assert server._sessions.get("new-sid") is fresh
        assert "old-sid" not in server._sessions
        assert "old-sid" not in server._pending_ws_reaps
        assert len(cancelled) == 1
        assert torn_down == [(old, "superseded_by_resume")]
        assert broadcasts == []  # no session.reclaimed storm
    finally:
        server._sessions.pop("old-sid", None)
        server._sessions.pop("new-sid", None)
        server._pending_ws_reaps.pop("old-sid", None)
        server._pending_ws_reaps.pop("new-sid", None)


def test_lazy_unpersisted_resume_rebinds_transport_and_cancels_reap(monkeypatch):
    """The lazy/unpersisted resume branch (no state.db row yet — every fresh
    Bot Chat) must ALSO rebind the transport and cancel the pending reap when
    it hands back a sentinel-parked live record. Found by live WS E2E after
    the #93361 merge: the unit-covered paths (_live_session_payload,
    _reuse_live_response, _claim_or_reuse_live) all cancelled, but this branch
    returned the record while leaving it on the drop sentinel with the reap
    Timer armed — the storm survived for unpersisted sessions (storm killer,
    part 3)."""
    cancelled = []

    class _Timer:
        def __init__(self, _delay, fn):
            self.fn = fn

        def start(self):
            return None

        def cancel(self):
            cancelled.append(self)

    class _LiveTransport:
        def write(self, *a, **k):
            return True

    live_transport = _LiveTransport()
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "current_transport", lambda: live_transport)
    # sessions.get/get_by_title miss -> forces the unpersisted branch
    monkeypatch.setattr(server, "_get_db", lambda: _ResumeStore())
    _fakes_are_handles(monkeypatch, _ResumeStore)

    session = _session(
        session_key="stored-lazy",
        transport=server._detached_ws_transport,
        running=False,
        history=[],
        profile_home=None,
    )
    server._sessions["lazy-sid"] = session

    try:
        server._schedule_ws_orphan_reap("lazy-sid")
        assert "lazy-sid" in server._pending_ws_reaps

        resp = _dispatch_sync(
            {
                "id": "lz1",
                "method": "session.resume",
                "params": {"session_id": "stored-lazy", "omit_messages": True},
            },
            transport=live_transport,
        )

        assert resp is not None and resp["result"]["session_id"] == "lazy-sid"
        assert session["transport"] is live_transport
        assert "lazy-sid" not in server._pending_ws_reaps
        assert len(cancelled) == 1
    finally:
        server._sessions.pop("lazy-sid", None)
        server._pending_ws_reaps.pop("lazy-sid", None)


def test_ws_orphan_reap_still_fires_when_never_resumed(monkeypatch):
    """Nobody re-resumes: the reap fires normally and unregisters its Timer."""
    callbacks = []
    torn_down = []

    class _Timer:
        def __init__(self, _delay, fn):
            callbacks.append(fn)

        def start(self):
            return None

        def cancel(self):
            return None

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda popped, *, end_reason: torn_down.append((popped, end_reason)) or True,
    )
    session = _session(transport=server._detached_ws_transport, running=False)
    server._sessions["lonely-sid"] = session

    try:
        server._schedule_ws_orphan_reap("lonely-sid")
        assert "lonely-sid" in server._pending_ws_reaps
        callbacks.pop(0)()

        assert "lonely-sid" not in server._sessions
        assert "lonely-sid" not in server._pending_ws_reaps
        assert torn_down == [(session, "ws_orphan_reap")]
    finally:
        server._sessions.pop("lonely-sid", None)
        server._pending_ws_reaps.pop("lonely-sid", None)


def test_ws_orphan_reap_spares_detached_session_with_running_async_delegation(monkeypatch):
    """A detached desktop session with live background delegation is parked.

    Regression for Desktop session switches / transient WS detaches: the parent
    turn is idle, but a background delegate_task still owns the session's
    return address. Reaping immediately interrupts the child and turns its
    completion into an unowned orphan.
    """
    timers = []
    closed = []

    class _Timer:
        def __init__(self, _delay, fn):
            self.fn = fn
            timers.append(self)

        def start(self):
            return None

    class _DB:
        def get_session(self, _session_id):
            return {"id": "sess_bg", "source": "desktop"}

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_get_db", lambda: _DB())
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda session, *, end_reason="tui_close": (
            closed.append((session["_sid"], end_reason)) if session is not None else None
        ),
    )

    server._sessions["bg-sid"] = _session(
        transport=server._detached_ws_transport,
        running=False,
        session_key="sess_bg",
    )
    ad._reset_for_tests()
    try:
        with ad._records_lock:
            ad._records["deleg_bg"] = {
                "delegation_id": "deleg_bg",
                "status": "running",
                "session_key": "sess_bg",
                "origin_ui_session_id": "bg-sid",
                "interrupt_fn": lambda: None,
            }

        server._schedule_ws_orphan_reap("bg-sid")
        assert len(timers) == 1

        timers.pop(0).fn()

        assert closed == []
        assert "bg-sid" in server._sessions
        assert len(timers) == 1

        with ad._records_lock:
            ad._records["deleg_bg"]["status"] = "finalizing"
            ad._records["deleg_bg"]["interrupt_fn"] = None

        timers.pop(0).fn()

        assert closed == []
        assert "bg-sid" in server._sessions
        assert len(timers) == 1

        with ad._records_lock:
            ad._records["deleg_bg"]["status"] = "completed"

        timers.pop(0).fn()

        assert closed == [("bg-sid", "ws_orphan_reap")]
    finally:
        ad._reset_for_tests()
        server._sessions.pop("bg-sid", None)


def test_ws_orphan_reap_disabled_when_grace_zero(monkeypatch):
    """Grace=0 disables the reaper entirely (pre-fix park-forever behaviour)."""
    fired = {"timer": False}

    class _Timer:
        def __init__(self, *a, **k):
            fired["timer"] = True

        def start(self):
            pass

    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.0)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    server._schedule_ws_orphan_reap("any-sid")
    assert fired["timer"] is False


def test_ws_orphan_reap_defers_running_turn_with_fresh_activity(monkeypatch):
    """#98028/#100325: a client-absent turn whose activity clock is fresh is
    NOT interrupted — it keeps running detached and the reaper re-polls at the
    grace interval. Once the clock goes stale the wedged-turn interrupt fires,
    and after the turn settles the session is reaped as before."""
    callbacks = []
    delays = []
    interrupted = []
    torn_down = []

    class _Timer:
        def __init__(self, delay, callback):
            delays.append(delay)
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    activity = {"seconds_since_activity": 1.0}
    agent = types.SimpleNamespace(
        get_activity_summary=lambda: dict(activity),
        interrupt=lambda message=None: interrupted.append("interrupted"),
    )

    class _DeadThread:
        def is_alive(self):
            return False

    session = _session(
        agent=agent,
        transport=server._detached_ws_transport,
        running=True,
        _run_thread=_DeadThread(),
    )
    server._sessions["fresh-sid"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server, "_WS_ORPHAN_ACTIVITY_STALE_S", 300.0)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(
        server,
        "_teardown_popped_session",
        lambda claimed, *, end_reason: torn_down.append((claimed, end_reason)) or True,
    )

    try:
        server._schedule_ws_orphan_reap("fresh-sid")

        # Two grace cycles with fresh activity: no interrupt, reschedule at
        # the GRACE interval (not the 1s interrupt-settle poll).
        for _ in range(2):
            callbacks.pop(0)()
            assert interrupted == []
            assert not session.get("_client_gone_interrupt_requested")
            assert delays[-1] == server._WS_ORPHAN_REAP_GRACE_S
            assert "fresh-sid" in server._sessions

        # Activity goes stale (turn wedged) -> interrupt fires on next poll.
        activity["seconds_since_activity"] = 301.0
        callbacks.pop(0)()
        assert interrupted == ["interrupted"]
        assert session["_client_gone_interrupt_requested"] is True

        # Turn settles -> reap proceeds exactly as today.
        session["running"] = False
        callbacks.pop(0)()
        assert "fresh-sid" not in server._sessions
        assert torn_down == [(session, "ws_orphan_reap")]
    finally:
        server._sessions.pop("fresh-sid", None)


def test_ws_orphan_activity_gate_zero_restores_interrupt_at_grace(monkeypatch):
    """ws_orphan_activity_stale_s=0 opts out: fresh activity no longer defers
    the client-gone interrupt (pre-#98028 behaviour)."""
    callbacks = []
    interrupted = []

    class _Timer:
        def __init__(self, _delay, callback):
            callbacks.append(callback)
            self.daemon = False

        def start(self):
            return None

    class _LiveThread:
        def is_alive(self):
            return True

    agent = types.SimpleNamespace(
        get_activity_summary=lambda: {"seconds_since_activity": 0.5},
        interrupt=lambda message=None: interrupted.append("interrupted"),
    )
    session = _session(
        agent=agent,
        transport=server._detached_ws_transport,
        running=True,
        _run_thread=_LiveThread(),
    )
    server._sessions["optout-sid"] = session
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0.01)
    monkeypatch.setattr(server, "_WS_ORPHAN_ACTIVITY_STALE_S", 0.0)
    monkeypatch.setattr(server.threading, "Timer", _Timer)
    monkeypatch.setattr(server, "_load_cfg", dict)

    try:
        server._schedule_ws_orphan_reap("optout-sid")
        callbacks.pop(0)()
        assert interrupted == ["interrupted"]
        assert session["_client_gone_interrupt_requested"] is True
    finally:
        server._sessions.pop("optout-sid", None)


def test_ws_orphan_activity_gate_unreadable_summary_stays_eligible(monkeypatch):
    """A broken/opaque activity summary must fail CLOSED (not fresh): the
    wedged-turn interrupt-at-grace safety net is preserved."""

    def _boom():
        raise RuntimeError("summary unavailable")

    agent = types.SimpleNamespace(get_activity_summary=_boom)
    monkeypatch.setattr(server, "_WS_ORPHAN_ACTIVITY_STALE_S", 300.0)
    assert server._ws_orphan_turn_activity_is_fresh({"agent": agent}) is False
    # No agent / no summary method: same conservative answer.
    assert server._ws_orphan_turn_activity_is_fresh({"agent": None}) is False
    assert (
        server._ws_orphan_turn_activity_is_fresh(
            {"agent": types.SimpleNamespace()}
        )
        is False
    )
    # Never-stamped clock (None) is not fresh either.
    agent2 = types.SimpleNamespace(
        get_activity_summary=lambda: {"seconds_since_activity": None}
    )
    assert server._ws_orphan_turn_activity_is_fresh({"agent": agent2}) is False


def test_init_session_fires_reset_hook(monkeypatch):
    hooks = []

    class _FakeWorker:
        def __init__(self, key, model, profile_home=None):
            self.key = key

        def close(self):
            return None

    monkeypatch.setattr(server, "_SlashWorker", _FakeWorker)
    monkeypatch.setattr(server, "_wire_callbacks", lambda _sid: None)
    monkeypatch.setattr(server, "_emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        server,
        "_notify_session_boundary",
        lambda event, session_id, *_args: hooks.append((event, session_id)),
    )

    import tools.approval as _approval

    monkeypatch.setattr(_approval, "register_gateway_notify", lambda key, cb: None)
    monkeypatch.setattr(_approval, "load_permanent_allowlist", lambda: None)

    sid = "sid"
    try:
        server._init_session(
            sid,
            "session-key",
            types.SimpleNamespace(model="x"),
            history=[],
            cols=80,
        )
        assert ("on_session_reset", "session-key") in hooks
    finally:
        server._sessions.pop(sid, None)
