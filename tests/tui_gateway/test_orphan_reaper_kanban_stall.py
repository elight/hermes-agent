"""A Kanban-owned session's attempt is authority; the ws link is not (t_a2028186).

Measured 2026-12-06 06:20:50-06:21:17: a >10 s event-loop stall (memory-pressure release) dropped the
attached sockets of a dozen live card attempts; the WS-orphan reaper then applied the interactive
client-gone semantics — interrupt-at-grace, then reap — to kanban-bound sessions whose owner-side
activity clock reads stale during the storm (the turn runs in a separate interpreter; its mirror ages
while the loop is gone). Twelve managed workers died mid-turn inside three minutes.

Pinned here:
* a kanban-bound RUNNING session is never interrupted or force-reaped for client absence — it ends
  through its own (finite) turn or the dispatcher's reclaim, never through the link;
* after an observed loop stall, every orphan-reap decision waits out a post-stall grace window, so
  the reaper never judges a turn during the recovery that follows its own stall;
* a settled (non-running) kanban session still reaps normally — the exemption covers the attempt,
  not the lifecycle.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from agent import loop_stall
from tui_gateway import server


def _threading_timer_shim(timer_factory):
    """The ``threading`` namespace with ONLY ``Timer`` swapped for ``timer_factory``;
    every other attribute stays the real thing.

    Install this on the ``tui_gateway.server`` module — never on the SHARED
    ``threading`` module (t_b38f0229 recipe, t_121ee3f4 leg for the Timer
    family): ``setattr(server.threading, "Timer", fake)`` wrote the shared
    module, so any unrelated Timer created elsewhere while the window was
    open got the fake too. The reaper's re-arm spawns resolve ``threading``
    through ``server``'s globals (``method_ctx.bind_module`` rebinds the RPC
    bodies), so the namespace shim covers exactly the spawns the old hijack
    did.
    """
    return SimpleNamespace(**{**vars(threading), "Timer": timer_factory})


@pytest.fixture(autouse=True)
def _telemetry_off(monkeypatch):
    """Hermetic telemetry knob: the deployed gateway env exports
    HERMES_PERF_TELEMETRY=1 and every kanban worker shell inherits it, so
    "offline" must be a fixture guarantee, not runner luck (t_b38f0229 pin).
    """
    import perf_telemetry

    monkeypatch.setattr(perf_telemetry, "ENABLED", False)


class _Timers:
    """Captures the reaper's re-arm schedule instead of sleeping."""

    def __init__(self, monkeypatch):
        self.calls = []
        monkeypatch.setattr(server, "threading", _threading_timer_shim(self._Timer))

    class _Timer:
        def __init__(self, delay, callback):
            self.delay = delay
            self.callback = callback
            _Timers.live.append(self)

        def start(self):
            pass

        def cancel(self):
            pass

    live: list = []

    def pop_all(self):
        out, type(self).live = type(self).live, []
        return out


@pytest.fixture
def reaper(monkeypatch):
    """Minimal live world: one session dict, one reap timer slot, short grace, interrupts recorded."""
    timers = _Timers(monkeypatch)
    interrupts = []
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_pending_ws_reaps", {})
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 20.0)
    monkeypatch.setattr(server, "_WS_ORPHAN_ACTIVITY_STALE_S", 600.0)
    monkeypatch.setattr(server, "_session_has_active_delegations", lambda *a: False)
    monkeypatch.setattr(server, "_interrupt_session_turn",
                        lambda sid, session, **kw: interrupts.append((sid, kw.get("request_id"))) or True)
    monkeypatch.setattr(server, "_pop_session_by_id", lambda sid: server._sessions.pop(sid, None))
    monkeypatch.setattr(server, "_teardown_popped_session", lambda popped, **kw: None)
    monkeypatch.setattr(loop_stall, "_last_stall", 0.0)
    return SimpleNamespace(timers=timers, interrupts=interrupts)


def _arm_and_fire(sid, session, reaper):
    reaper.timers.live.clear()
    server._schedule_ws_orphan_reap(sid)
    timer = reaper.timers.live[-1]
    assert server._pending_ws_reaps.get(sid) is timer
    timer.callback()  # the grace elapsed; the reap decides now
    return timer


def test_running_kanban_attempt_is_never_interrupted_for_a_lost_link(reaper):
    sid = "kanban-attempt"
    session = dict(transport=server._detached_ws_transport, running=True, source="kanban", agent=None)
    server._sessions[sid] = session

    _arm_and_fire(sid, session, reaper)

    assert reaper.interrupts == [], "a client flap must never interrupt a card attempt"
    assert not session.get("_client_gone_interrupt_requested")
    assert sid in server._sessions, "the attempt's session must survive for its own settlement"
    assert sid in server._pending_ws_reaps, "the reap stays re-armed while the attempt runs"


def test_kanban_exemption_survives_stale_activity_and_max_polls(reaper):
    """Even with the activity clock stale (the incident's exact shape) the attempt is never touched."""
    sid = "kanban-attempt-stale"
    session = dict(transport=server._detached_ws_transport, running=True, source="kanban", agent=None)
    server._sessions[sid] = session

    for _ in range(server._WS_ORPHAN_INTERRUPT_REAP_MAX_POLLS + 2):
        _arm_and_fire(sid, session, reaper)

    assert reaper.interrupts == []
    assert sid in server._sessions


def test_settled_kanban_session_still_reaps(reaper):
    """The exemption covers the RUNNING attempt: an idle orphaned row follows the normal reap."""
    sid = "kanban-settled"
    session = dict(transport=server._detached_ws_transport, running=False, source="kanban", agent=None)
    server._sessions[sid] = session

    _arm_and_fire(sid, session, reaper)

    assert sid not in server._sessions


def test_post_stall_window_defers_every_reap_decision(reaper, monkeypatch):
    """An interactive session that WOULD be interrupted now waits out the recovery window instead."""
    sid = "interactive-wedged"
    session = dict(transport=server._detached_ws_transport, running=True, source="tui",
                   agent=SimpleNamespace(get_activity_summary=lambda: {"seconds_since_activity": 9999}))
    server._sessions[sid] = session
    monkeypatch.setattr(loop_stall, "_last_stall", time.monotonic())
    monkeypatch.setattr(loop_stall, "POST_STALL_GRACE_S", 60.0)

    _arm_and_fire(sid, session, reaper)

    assert reaper.interrupts == [], "no interrupt decision while the loop is still recovering"
    timers = reaper.timers.pop_all()
    remaining = timers[-1].delay
    assert 0 < remaining <= 60.0, "the re-arm waits only the remainder of the window"


def test_reap_resumes_once_the_loop_is_healthy_again(reaper, monkeypatch):
    """After the window, ordinary client-gone semantics apply unchanged (this is a defer, not an off)."""
    sid = "interactive-after-window"
    session = dict(transport=server._detached_ws_transport, running=True, source="tui",
                   agent=SimpleNamespace(get_activity_summary=lambda: {"seconds_since_activity": 9999}))
    server._sessions[sid] = session
    monkeypatch.setattr(loop_stall, "POST_STALL_GRACE_S", 60.0)
    monkeypatch.setattr(loop_stall, "_last_stall", time.monotonic() - 61.0)

    _arm_and_fire(sid, session, reaper)

    assert reaper.interrupts and reaper.interrupts[0][0] == sid
