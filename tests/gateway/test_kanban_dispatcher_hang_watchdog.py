"""A hung embedded dispatcher tick must be loud and self-heal (t_8b8889bb).

2026-11-28 incident: one ``await`` inside ``_kanban_dispatcher_watcher`` blocked
forever. Every tick phase ran through ``await asyncio.to_thread(...)`` with no
deadline, and ``_spawn_supervised`` only respawns a loop that DIES — a loop that
HANGS is invisible to it. Result: total silence (zero ``dispatcher [`` lines,
zero stuck warnings — the warning lives in the same frozen coroutine) while
``hermes kanban dispatch --dry-run`` from the CLI kept returning correct
verdicts for hours.

These tests pin the mitigation:
  * per-phase deadlines derived from the tick interval,
  * a LOUD ERROR the moment a phase blows its deadline,
  * ticks skipped (never fanned out concurrently) while the stuck thread is
    still in flight,
  * ticking resumes by itself once the thread returns,
  * the existing "kanban dispatcher stuck" warning keeps counting during a hang
    instead of going silent with the tick.
"""

import asyncio
import logging
import threading
import time
from unittest.mock import patch

import pytest

from gateway.run import GatewayRunner
from gateway import kanban_watchers as kw
from gateway.kanban_watchers_dispatcher import (
    _DispatcherPhaseTimeout,
    _resolve_dispatcher_settings,
)


# ---------------------------------------------------------------------------
# Settings: the per-phase deadline
# ---------------------------------------------------------------------------

class _FakeKb:
    DEFAULT_FAILURE_LIMIT = 2


def _settings(cfg: dict):
    return _resolve_dispatcher_settings(cfg, _FakeKb())


def test_tick_timeout_default_tracks_interval_with_floor():
    # Derived: 10 intervals, floored at 600s so a legitimate multi-minute
    # auto-decompose tick is never mislabelled as hung.
    assert _settings({"dispatch_interval_seconds": 60}).tick_timeout_seconds == 600.0
    assert _settings({"dispatch_interval_seconds": 5}).tick_timeout_seconds == 600.0
    assert _settings({"dispatch_interval_seconds": 120}).tick_timeout_seconds == 1200.0


def test_tick_timeout_explicit_override_and_disable():
    assert _settings({"dispatch_tick_timeout_seconds": 90}).tick_timeout_seconds == 90.0
    # 0 = opt out of the watchdog entirely (pre-fix behaviour).
    assert _settings({"dispatch_tick_timeout_seconds": 0}).tick_timeout_seconds == 0.0


def test_tick_timeout_invalid_falls_back_to_derived():
    bad = _settings({"dispatch_tick_timeout_seconds": "soon", "dispatch_interval_seconds": 60})
    assert bad.tick_timeout_seconds == 600.0
    negative = _settings({"dispatch_tick_timeout_seconds": -5, "dispatch_interval_seconds": 60})
    assert negative.tick_timeout_seconds == 600.0


# ---------------------------------------------------------------------------
# _dispatcher_phase: the deadline primitive
# ---------------------------------------------------------------------------

def _bare_runner():
    runner = GatewayRunner.__new__(GatewayRunner)
    return runner


def test_dispatcher_phase_returns_value_on_fast_path():
    runner = _bare_runner()

    async def scenario():
        return await runner._dispatcher_phase("fast", 5.0, lambda: 42)

    assert asyncio.run(scenario()) == 42


def test_dispatcher_phase_propagates_worker_exceptions():
    """A phase that RAISES keeps the old behaviour: the exception reaches the
    loop's generic handler (this is the death path supervision already covers).
    """

    def boom():
        raise RuntimeError("db on fire")

    async def scenario():
        with pytest.raises(RuntimeError, match="db on fire"):
            await runner._dispatcher_phase("tick_once", 5.0, boom)

    runner = _bare_runner()
    asyncio.run(scenario())
    assert not runner._kanban_dispatcher_inflight


def test_dispatcher_phase_times_out_then_clears_when_thread_returns():
    runner = _bare_runner()
    release = threading.Event()

    def slow():
        release.wait(30)
        return "late"

    async def scenario():
        t0 = time.monotonic()
        with pytest.raises(_DispatcherPhaseTimeout) as ei:
            await runner._dispatcher_phase("tick_once", 0.2, slow)
        assert time.monotonic() - t0 < 10.0
        assert "tick_once" in str(ei.value)
        # The thread is still in flight — tracked, so the loop can skip ticks.
        assert "tick_once" in runner._kanban_dispatcher_inflight
        release.set()
        for _ in range(250):
            await asyncio.sleep(0.02)
            if not runner._kanban_dispatcher_inflight:
                break
        assert not runner._kanban_dispatcher_inflight

    asyncio.run(scenario())


def test_dispatcher_phase_zero_timeout_waits_forever():
    """0 disables the deadline: the phase result is awaited with no timer."""
    runner = _bare_runner()

    async def scenario():
        return await runner._dispatcher_phase("fast", 0.0, lambda: 7)

    assert asyncio.run(scenario()) == 7


# ---------------------------------------------------------------------------
# The loop: hang -> loud ERROR -> skipped ticks -> recovery
# ---------------------------------------------------------------------------

class _StubDispatcher:
    """tick_once blocks on ``gate``; clear the gate to simulate the 2026-11-28 hang."""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.tick_calls = 0
        self.ready_calls = 0

    def tick_once(self):
        self.tick_calls += 1
        self.gate.wait(30)
        return [("gpud", None)]

    def ready_nonempty(self):
        self.ready_calls += 1
        return True  # queue-backed every tick: the stuck warning must stay armed

    def auto_decompose_tick(self, per_tick):
        return 0


def _run_loop_with_hang(monkeypatch, caplog):
    stub = _StubDispatcher()
    cfg = {
        "kanban": {
            "dispatch_in_gateway": True,
            "auto_decompose": False,
            "dispatch_interval_seconds": 1,
            # 1.0s: stub phases finish in <<1ms, the hung phase blocks 30s.
            # A tighter (0.2s) deadline misfires when the box runs 24
            # concurrent pytest workers and starves the event loop.
            "dispatch_tick_timeout_seconds": 1.0,
        }
    }
    runner = _bare_runner()
    runner._running = True

    sleep_calls = []

    async def fake_sleep(delay, *a, **k):
        sleep_calls.append(delay)
        n = len(sleep_calls)
        # Initial boot sleep is call #1; then exactly one slice per loop
        # iteration (_sleep_between_ticks with interval=1).
        if n == 2:
            stub.gate.clear()   # hang the NEXT tick_once (iteration 2)
        if n == 5:
            stub.gate.set()     # the stuck thread finally returns
        if n >= 14:
            runner._running = False
        elif n >= 6 and stub.tick_calls >= 3:
            runner._running = False  # recovery tick banked; stop cleanly

    # The stuck warning + hang ERROR cadences are wall-clock minutes; collapse
    # the health window and warn cadence so they arm within a handful of
    # iterations (both are read at call time from this module).
    monkeypatch.setattr(kw, "_HEALTH_WINDOW", 2)
    monkeypatch.setattr(kw, "_HUNG_WARN_SECONDS", 0.0)

    import hermes_cli.kanban_db_dispatch as kbd

    with patch("hermes_cli.config.load_config", return_value=cfg), \
            patch("gateway.kanban_watchers._acquire_singleton_lock",
                  return_value=(None, "unavailable")), \
            patch("gateway.kanban_watchers._kanban_dispatch_allowed", lambda: True), \
            patch("gateway.kanban_watchers._KanbanDispatcher", lambda kb, s: stub), \
            patch.object(kbd, "reap_worker_zombies", list), \
            patch("asyncio.sleep", side_effect=fake_sleep):
        caplog.set_level(logging.DEBUG, logger="gateway.run")
        asyncio.run(runner._kanban_dispatcher_watcher())

    return runner, stub, sleep_calls


def test_hang_is_loud_skips_ticks_and_self_heals(monkeypatch, caplog):
    runner, stub, _sleep_calls = _run_loop_with_hang(monkeypatch, caplog)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    error_text = "\n".join(r.getMessage() for r in errors)

    # LOUD: the hang fires an ERROR naming the phase within seconds, instead
    # of the 2026-11-28 behaviour (total silence for hours).
    assert "hung" in error_text.lower()
    assert "tick_once" in error_text

    # SKIPPED + SELF-HEAL: iterations 3-4 run while the thread is stuck and
    # must NOT fan out another tick_once; after the gate opens (sleep #5) the
    # loop ticks by itself again. Exactly 3 tick_once calls proves both halves.
    assert stub.tick_calls == 3, (
        f"expected 1 healthy + 1 hung + 1 post-recovery tick, got {stub.tick_calls}"
    )

    # The health warning kept counting DURING the hang (it is the signal that
    # went silent on 2026-11-28 because it lived inside the frozen tick).
    warnings = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "stuck" in warnings

    # Recovery was recorded on the heartbeat for any external consumer.
    assert runner._kanban_dispatcher_heartbeat["last_tick_completed_at"] > 0


def test_stuck_warning_text_names_the_cli_workaround(monkeypatch, caplog):
    _run_loop_with_hang(monkeypatch, caplog)
    all_text = "\n".join(r.getMessage() for r in caplog.records)
    # The operator-proven workaround must be spelled out where the operator
    # reads: the hang ERROR itself.
    assert "hermes kanban" in all_text and "dispatch" in all_text


def test_hang_then_late_return_is_logged_as_discarded(monkeypatch, caplog):
    """When the stuck thread finally returns, say so — the gap between the
    deadline ERROR and this line IS the hang duration forensics need."""
    runner = _bare_runner()
    release = threading.Event()

    def slow():
        release.wait(30)
        return "late"

    async def scenario():
        caplog.set_level(logging.DEBUG, logger="gateway.run")
        with pytest.raises(_DispatcherPhaseTimeout):
            await runner._dispatcher_phase("tick_once", 0.1, slow)
        release.set()
        for _ in range(250):
            await asyncio.sleep(0.02)
            if not runner._kanban_dispatcher_inflight:
                break

    asyncio.run(scenario())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "finally returned" in text
