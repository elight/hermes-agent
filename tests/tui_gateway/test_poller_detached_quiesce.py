"""Detached-idle notification-poller quiescence (t_ff797608 review round 1, finding 1).

Production runs ``dashboard.ws_orphan_reap_grace_s: 0``: a detached session parks forever for
resume, the WS-orphan reap returns without scheduling, and the sweep/TTL reapers are never armed —
so ``_finalize_session`` (the only setter of ``_notif_stop``) never runs and every disconnect
permanently pinned its ``tui-notif-poller-<sid>`` thread (measured 26 pollers vs 13 legs on a
live serve; the flap incident grew 109 -> 213 threads in 3h). The fix: the poller retires itself
once its session has sat detached-and-idle past a reconnect bridge — exactly the class the reap
path finalizes outright when grace > 0 — and the first live re-attach revives a fresh poller.

These tests drive the REAL poller thread (its lifecycle is the regression) with a monkeypatched
bridge, and all waits are condition-based.
"""

from __future__ import annotations

import threading
import time
import types

import pytest

from tests.waiting import wait_until
from tui_gateway import server


@pytest.fixture(autouse=True)
def _reap_leaked_notification_pollers():
    """Same contract as test_tui_gateway_server.py: a leaked poller drains the PROCESS-GLOBAL
    completion queue for later tests. Set every registered stop, join on ONE shared budget."""
    yield
    pollers = [(stop, th) for stop, th in list(server._notification_pollers) if th.is_alive()]
    for stop, _th in pollers:
        stop.set()
    deadline = time.time() + 3.0
    for _stop, th in pollers:
        remaining = deadline - time.time()
        if remaining > 0:
            th.join(timeout=remaining)
    server._notification_pollers[:] = [(s, t) for s, t in server._notification_pollers if t.is_alive()]


def _session(transport, **extra):
    rec = {"agent": types.SimpleNamespace(), "session_key": "quiesce-key", "history": [],
           "history_lock": threading.Lock(), "history_version": 0, "running": False,
           "transport": transport, "close_on_disconnect": False}
    rec.update(extra)
    return rec


def _quiesce_fast(monkeypatch, bridge_s: float = 0.05, check_s: float = 0.02):
    """Production config: grace 0 (reap never scheduled, reaper never armed). The poller must
    still stop — that is the whole finding. Shorten bridge + sample interval so the 0.5s queue
    timeout loop crosses them within test budget."""
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)
    monkeypatch.setattr(server, "_POLLER_QUIESCE_DEFAULT_S", bridge_s)
    monkeypatch.setattr(server, "_POLLER_QUIESCE_CHECK_S", check_s)


def _start_poller(sid: str, rec: dict):
    stop = server._start_notification_poller(sid, rec)
    rec["_notif_stop"] = stop
    thread = next(th for s, th in list(server._notification_pollers) if s is stop)
    return stop, thread


def test_detached_idle_poller_quiesces_at_grace_zero(monkeypatch):
    """THE finding-1 regression: grace=0, session parked on the detached sentinel, settled turn,
    no background work -> the stop event gets set by the poller itself and the thread exits,
    while the park itself (record registered, sentinel transport) survives for resume."""
    _quiesce_fast(monkeypatch)
    rec = _session(server._detached_ws_transport)
    server._sessions["q_idle"] = rec
    try:
        stop, thread = _start_poller("q_idle", rec)
        wait_until(lambda: stop.is_set(), timeout=10.0, what="quiesce stop event")
        assert rec.get("_notif_poller_parked") is True
        thread.join(timeout=3.0)
        assert not thread.is_alive(), "quiesced poller thread never exited"
        # Park intent preserved: resume can still find the session on the sentinel.
        assert server._sessions.get("q_idle") is rec
        assert rec["transport"] is server._detached_ws_transport
    finally:
        server._sessions.pop("q_idle", None)


def test_running_detached_session_keeps_its_poller(monkeypatch):
    """A detached session still running a turn IS served by its poller (completion batches,
    wake-ups): the stop must not fire while running=True, and must fire once the turn settles —
    proving the gate is the idle predicate, not just elapsed time."""
    _quiesce_fast(monkeypatch)
    rec = _session(server._detached_ws_transport, running=True)
    server._sessions["q_running"] = rec
    try:
        stop, _thread = _start_poller("q_running", rec)
        # health: allow HX013 -- absence of the stop IS the behaviour; sleep >= 2 loop strides (take_ready 0.5s) so a stripped gate cannot hide in the window.
        time.sleep(1.2)
        assert not stop.is_set(), "a running detached session must keep its poller"
        assert "_notif_poller_parked" not in rec
        rec["running"] = False  # the turn settles
        wait_until(lambda: stop.is_set(), timeout=10.0, what="quiesce after the turn settled")
    finally:
        server._sessions.pop("q_running", None)


def test_live_wakeup_schedule_blocks_quiescence(monkeypatch):
    """Mutation guard for the reap-parity predicate: a parked session owning a /loop|/heartbeat
    schedule must keep its poller — that thread fires the due ticks; quiescing it would silently
    stop background schedules that grace>0 deployments keep alive (reap defers the same class)."""
    _quiesce_fast(monkeypatch)
    monkeypatch.setattr(server, "_session_owns_live_wakeup_schedule", lambda session: True)
    rec = _session(server._detached_ws_transport)
    server._sessions["q_sched"] = rec
    try:
        stop, _thread = _start_poller("q_sched", rec)
        # health: allow HX013 -- absence of the stop IS the behaviour; >= 2 loop strides (take_ready 0.5s) so a stripped predicate cannot hide in the window.
        time.sleep(1.2)
        assert not stop.is_set(), "a live /loop|/heartbeat schedule must keep the poller alive"
        assert "_notif_poller_parked" not in rec
    finally:
        server._sessions.pop("q_sched", None)


def test_live_attach_revives_a_quiesced_poller(monkeypatch):
    """Resume must not resurrect a dead thread: the first successful live attach starts a FRESH
    poller (new stop event, live thread), clears the park marker, and the old thread is gone.
    A second attach must not stack a third (no double poller per session)."""
    _quiesce_fast(monkeypatch)
    rec = _session(server._detached_ws_transport)
    server._sessions["q_resume"] = rec
    try:
        stop, thread = _start_poller("q_resume", rec)
        wait_until(lambda: stop.is_set(), timeout=10.0, what="first poller quiesce")
        thread.join(timeout=3.0)
        assert not thread.is_alive()

        live = object()  # passes _transport_is_live_peer: not a sentinel, no _closed flag
        assert server._attach_session_transport(rec, live) is True
        assert rec["transport"] is live

        def _fresh_stop():
            s = rec.get("_notif_stop")
            return s if (s is not None and s is not stop) else None

        new_stop = wait_until(_fresh_stop, timeout=10.0,
                              what="restart to install a fresh stop event")
        assert not new_stop.is_set()
        assert "_notif_poller_parked" not in rec
        live_threads = [th for s, th in list(server._notification_pollers)
                        if th.name == "tui-notif-poller-q_resume" and th.is_alive()]
        assert len(live_threads) == 1, f"expected exactly one live poller, got {len(live_threads)}"

        assert server._attach_session_transport(rec, live) is True  # idempotent re-attach
        assert rec["_notif_stop"] is new_stop, "a second attach must not stack another poller"
    finally:
        server._sessions.pop("q_resume", None)
