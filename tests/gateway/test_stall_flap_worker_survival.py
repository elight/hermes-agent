"""Memory pressure must not reap Kanban-owned work, and stall recovery must not decide (t_a2028186).

Measured 2026-12-06: ``Agent cache pressure: anon RSS 19001MB over budget 13312MB`` fired LRU
evictions whose GIL-heavy release stalled the loop past the ws write deadline; a minute later a
dozen live card attempts were gone. Two owner-side holes pinned here:

* the pressure sweep and the LRU cap ranked every session by recency alone — a session whose card
  attempt is RUNNING in a managed worker looks idle to them (the turn lives in another process), so
  pressure evicted exactly the sessions holding live work;
* a close/reap decision taken while the loop is still recovering from an observed stall acts on
  stale client state — the recovery window must be waited out first.

A client flap on a kanban-bound session additionally must never reach the running managed worker:
the card claim, not the ws link, is the attempt's authority (#145062).
"""

import asyncio
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import loop_stall
from gateway.agent_cache_pressure import AgentCacheBounds
from gateway.session_runtime_workers import live_work_cache_keys


def _cached_agent(messages=2):
    agent = MagicMock()
    agent._session_messages = [{"role": "user", "content": "x"}] * messages
    agent._last_flushed_db_idx = messages
    return agent


def _live_worker():
    return SimpleNamespace(closed=threading.Event(), worker=(4242,), process=SimpleNamespace(pid=4242))


def _stub_authority(managed=(), spawning=(), executing=()):
    """Authority stand-in shaped exactly as ``session_runtime_workers`` reads it."""
    return SimpleNamespace(
        _managed_workers={sid: _live_worker() for sid in managed},
        _managed_spawning={sid: 1 for sid in spawning},
        sessions=dict(executing),
    )


def _executing_live(route="route-x"):
    return SimpleNamespace(
        route=route,
        task=SimpleNamespace(done=lambda: False),
        event_stream=SimpleNamespace(execution={"execution_generation": 7}),
    )


class TestLiveWorkCacheKeys:
    def test_pins_managed_spawning_and_executing_sessions_by_sid_and_route(self):
        runner = SimpleNamespace(session_authorities=[_stub_authority(
            managed=("sid-managed",), spawning=("sid-spawning",),
            executing=(("sid-exec", _executing_live("route-exec")),))])
        keys = live_work_cache_keys(runner)
        assert {"sid-managed", "sid-spawning", "sid-exec", "route-exec"} <= keys

    def test_closed_workers_release_their_pin(self):
        worker = _live_worker()
        worker.closed.set()
        authority = _stub_authority()
        authority._managed_workers["sid-dead"] = worker
        assert "sid-dead" not in live_work_cache_keys(SimpleNamespace(session_authorities=[authority]))

    def test_no_authorities_is_empty_not_fatal(self):
        assert live_work_cache_keys(SimpleNamespace()) == set()


class TestPressureSweepPinning:
    """Same harness as test_agent_cache_pressure: real GatewayRunner methods, stubbed releases."""

    def _runner(self, bounds=None, authority=None):
        from gateway.run import GatewayRunner

        runner = GatewayRunner.__new__(GatewayRunner)
        runner._agent_cache = OrderedDict()
        runner._agent_cache_lock = threading.Lock()
        runner._running_agents = {}
        runner.session_authorities = [authority] if authority is not None else []
        runner._agent_cache_bounds_cache = bounds or AgentCacheBounds(
            memory_high_mb=1000, max_evictions_per_pass=8, protect_recent=1)
        return runner

    def _at_rss(self, monkeypatch, mb):
        import gateway.agent_cache_pressure as acp
        monkeypatch.setattr(acp, "read_anon_rss_mb", lambda: mb)

    def _wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError("condition never became true")

    def test_pressure_evicts_idle_sessions_before_one_holding_a_managed_worker(self, monkeypatch):
        authority = _stub_authority(managed=("s-card",))
        runner = self._runner(authority=authority)
        self._at_rss(monkeypatch, 4000)
        released = []
        runner._commit_then_release_soft = lambda agent, key: released.append(key)
        for key in ("s-idle", "s-card", "s-recent"):
            runner._agent_cache[key] = (_cached_agent(), "sig")

        runner._sweep_agent_cache_under_pressure()

        self._wait_for(lambda: "s-idle" in released)
        assert released == ["s-idle"], f"only the idle session may be shed, got {released}"
        assert "s-card" in runner._agent_cache and "s-recent" in runner._agent_cache

    def test_pressure_pins_a_managed_turn_still_spawning(self, monkeypatch):
        authority = _stub_authority(spawning=("s-spawn",))
        runner = self._runner(authority=authority)
        self._at_rss(monkeypatch, 4000)
        runner._commit_then_release_soft = lambda agent, key: None
        runner._agent_cache["s-spawn"] = (_cached_agent(), "sig")

        assert runner._sweep_agent_cache_under_pressure() == 0
        assert "s-spawn" in runner._agent_cache

    def test_lru_cap_skips_a_pinned_session(self):
        authority = _stub_authority(managed=("s-card",))
        runner = self._runner(
            bounds=AgentCacheBounds(max_size=2, max_evictions_per_pass=8, protect_recent=0),
            authority=authority)
        released = []
        runner._compact_then_release = lambda key, agent: released.append(key)
        for key in ("s-old", "s-card", "s-new"):
            runner._agent_cache[key] = (_cached_agent(), "sig")

        runner._enforce_agent_cache_cap()

        assert released == ["s-old"]
        assert "s-card" in runner._agent_cache and "s-new" in runner._agent_cache


class TestPostStallOrphanClose:
    """A fire timer that lands during loop recovery re-arms; it never decides then."""

    def _authority(self):
        live = SimpleNamespace(subscribers={}, retiring=None, source=None, route="s1")
        return SimpleNamespace(
            sessions={"s1": live}, orphan_closes={}, pending_closes={}, retiring=set(), retired=False,
            runner=SimpleNamespace(_draining=False), _managed_workers={}, _managed_spawning={},
            executing={})

    def _capture_call_later(self, monkeypatch):
        from gateway import session_viewer_close as vc

        armed = []

        class Handle:
            def __init__(self, delay):
                self.delay = delay

            def cancel(self):
                pass

        def fake(loop, delay, fn):
            armed.append(delay)
            return Handle(delay)

        monkeypatch.setattr(vc, "_call_later", fake)
        return armed

    def test_fire_defers_while_the_loop_is_recovering(self, monkeypatch):
        from gateway import session_viewer_close as vc

        async def scenario():
            armed = self._capture_call_later(monkeypatch)
            monkeypatch.setattr(vc, "close_viewer_session",
                                lambda *a, **k: pytest.fail("close decided during recovery"))
            authority = self._authority()
            loop_stall._last_stall = time.monotonic()
            monkeypatch.setattr(loop_stall, "POST_STALL_GRACE_S", 60.0)
            try:
                vc._fire_orphan_close(authority, "s1", "ws_orphan_reap")
                assert authority.pending_closes == {}
                assert "s1" in authority.orphan_closes, "re-armed for the window remainder"
                assert 0 < armed[0] <= 60.0
                assert authority.orphan_closes["s1"].delay == armed[0]
            finally:
                loop_stall._last_stall = 0.0

        asyncio.run(scenario())

    def test_fire_proceeds_after_the_window(self, monkeypatch):
        from gateway import session_viewer_close as vc

        async def scenario():
            monkeypatch.setattr(vc, "close_viewer_session",
                                lambda *a, **k: pytest.fail("orphan fire must never interrupt delegations"))
            authority = self._authority()
            monkeypatch.setattr(loop_stall, "POST_STALL_GRACE_S", 0.0)
            monkeypatch.setattr(loop_stall, "_last_stall", time.monotonic() - 3600.0)
            vc._fire_orphan_close(authority, "s1", "ws_orphan_reap")
            close = authority.pending_closes.get("s1")
            assert close is not None and close.reason == "ws_orphan_reap"
            for task in list(getattr(authority, "_mutation_tasks", ())):
                task.cancel()

        asyncio.run(scenario())

    def test_close_never_fires_while_managed_work_is_live(self, monkeypatch):
        """A live managed worker (or a turn still spawning) means the card attempt owns the
        session: a viewer-less close must not settle it — it re-arms, and the settlement point
        (the run's own end) decides."""
        from gateway import session_viewer_close as vc

        async def scenario():
            armed = self._capture_call_later(monkeypatch)
            monkeypatch.setattr(vc, "close_viewer_session",
                                lambda *a, **k: pytest.fail("close fired over live managed work"))
            for field in ("_managed_workers", "_managed_spawning"):
                authority = self._authority()
                setattr(authority, field, {"s1": _live_worker()})
                vc._fire_orphan_close(authority, "s1", "ws_orphan_reap")
                assert authority.pending_closes == {}, f"{field} must pin the close"
                assert "s1" in authority.orphan_closes, "re-armed, not cancelled"
            assert len(armed) == 2

        asyncio.run(scenario())


class TestWorkerSurvivesClientFlap:
    @pytest.mark.asyncio
    async def test_worker_client_detach_does_not_stop_the_running_managed_worker(
            self, tmp_path, monkeypatch):
        """Synthetic incident repro. A Kanban-bound session is watched only by its worker client;
        the client's socket drops mid-turn (ws teardown closes the connection, which detaches each
        subscription with ``orphaned=True`` and arms the orphan close). The managed worker must
        keep running: no stop frame, no latched cause, no close settling the live attempt, and the
        row stays open."""
        from gateway import run
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from gateway.session_authority import initialize_session_authority
        from gateway.session_controls import AuthorityConnection
        from gateway.session_local import create_local_session
        from gateway.session_viewer_close import _fire_orphan_close
        from tests.fixtures.storage_read import session_row
        from tests.fixtures.storage_seed import seed_messages

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        runner = SimpleNamespace(
            session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
            _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None,
            _finalize_session_off_loop=lambda **kw: [])
        authority = await initialize_session_authority(
            runner, profile_id=str(tmp_path), instance_id="owner")

        viewer = AuthorityConnection(
            authority, SimpleNamespace(write=lambda frame: None), {"user_id": "owner"})
        ref = create_local_session(authority, viewer.actor, {
            "request_id": "card-run", "source": "cli",
            "cwd": str(authority.persistence.scope.profile_dir), "model": "m", "toolsets": []})
        seed_messages(authority.persistence, ref.session_id, {"role": "user", "content": "work"})
        reply = await viewer.dispatch({"id": 1, "method": "session.resume",
                                       "params": {"session_id": ref.session_id}})
        assert "result" in reply, reply

        controls = []
        worker = SimpleNamespace(closed=threading.Event(), stop=threading.Event(),
                                 stop_cause=None, control=controls.append,
                                 process=SimpleNamespace(pid=4321))
        # Lazy on the real authority (created at first spawn); set it as the seam would.
        authority._managed_workers = {ref.session_id: worker}
        live = authority.sessions[ref.session_id]
        live.event_stream.execution = {"execution_generation": 1}

        await viewer.close()  # the worker client's socket drops mid-turn

        assert not worker.stop.is_set() and controls == [], "the flap itself must not signal the worker"

        _fire_orphan_close(authority, ref.session_id, "ws_orphan_reap")

        assert not worker.stop.is_set(), "the armed orphan close must not signal the running worker"
        assert worker.stop_cause is None and controls == []
        assert ref.session_id not in authority.pending_closes, "no close settles while the attempt lives"
        assert authority.sessions.get(ref.session_id) is live
        row = session_row(authority.persistence, ref.session_id)
        assert row is not None and row["ended_at"] is None

        for handle in authority.orphan_closes.values():
            handle.cancel()
