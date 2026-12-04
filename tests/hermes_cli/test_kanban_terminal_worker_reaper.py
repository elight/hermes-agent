"""Invariant: a worker that outlives its own terminal transition is still
reachable and gets reaped by the dispatcher (issue #111791).

``complete_task`` wipes ``tasks.worker_pid`` and the ``running``-only reclaim
sweeps never look at a ``done`` card again, so a worker that called
``kanban_complete`` and then hung (holding deleted ``state.db`` sidecar fds)
was invisible to every command. The closed ``task_runs`` row now keeps the pid
and its spawn fingerprint, and ``reap_terminal_workers`` ends such a worker on
the next tick — never a recycled PID, never a legacy row without a fingerprint.

The kill set is every pid the run recorded, not just the broker on the row:
the gateway binds the real agent interpreter (``-m agent.managed_worker``) as
its own child, recorded only in the ``worker_bound`` event, and its
broker-death watchdog is disarmed at run close. A terminal run must leave no
live, tool-capable session behind (t_5574320e run 304: the broker was reaped
while bound pid 732869 kept mutating the board).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _sleeper():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.2)
    return proc


def _completed_card_with_worker(conn, proc, *, ended_ago: int = 600) -> tuple[str, int]:
    tid = kb.create_task(conn, title="finished", assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run_id = kb._current_run_id(conn, tid)
    kbd._set_worker_pid(conn, tid, proc.pid)
    # The reaper tests ship nothing; declare that to the deliverable gate.
    kb.add_comment(conn, tid, "worker", "deliverable: none")
    assert kb.complete_task(conn, tid, result="done", expected_run_id=run_id) is True
    # Default: the run closed long enough ago that the reaper's grace window has passed.
    conn.execute("UPDATE task_runs SET ended_at = ended_at - ? WHERE id=?", (ended_ago, run_id))
    return tid, run_id


def test_worker_alive_after_completion_is_reaped_on_dispatch_tick(conn):
    proc = _sleeper()
    try:
        tid, run_id = _completed_card_with_worker(conn, proc)
        # The evidence the running-only sweeps lost lives on the closed run row.
        run = conn.execute("SELECT worker_pid, worker_started_at, ended_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["ended_at"] is not None and run["worker_pid"] == proc.pid and run["worker_started_at"] is not None

        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 0, dry_run=True, max_spawn=0)

        assert result.reaped_terminal_workers == [tid]
        assert proc.wait(timeout=10) is not None
        run = conn.execute("SELECT worker_pid, worker_started_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] is None and run["worker_started_at"] is None
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))]
        assert "terminal_worker_reaped" in kinds
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_recycled_pid_and_legacy_row_are_never_signalled(conn):
    stranger = _sleeper()
    legacy = _sleeper()
    try:
        _tid, run_id = _completed_card_with_worker(conn, stranger)
        # PID reuse: the recorded fingerprint belongs to a process that no longer exists.
        conn.execute("UPDATE task_runs SET worker_started_at = worker_started_at - 1000000 WHERE id=?", (run_id,))
        _, legacy_run = _completed_card_with_worker(conn, legacy)
        conn.execute("UPDATE task_runs SET worker_started_at = NULL WHERE id=?", (legacy_run,))

        assert kbd.reap_terminal_workers(conn) == []

        assert stranger.poll() is None and legacy.poll() is None
        # Stale evidence is dropped so the row is not rescanned; the legacy row is left alone.
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()["worker_pid"] is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (legacy_run,)).fetchone()["worker_pid"] == legacy.pid
    finally:
        for p in (stranger, legacy):
            p.kill()
            p.wait()


def test_fresh_terminal_run_is_left_alone_until_grace_passes(conn):
    """A worker is still alive for a moment after its own kanban_complete returns
    (final turn, session persistence): a just-closed run is not signalled."""
    proc = _sleeper()
    signals = []

    def signal_fn(pid, sig):
        signals.append((pid, sig))
        os.kill(pid, sig)

    try:
        tid, run_id = _completed_card_with_worker(conn, proc, ended_ago=0)

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == []

        assert signals == [] and proc.poll() is None
        run = conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] == proc.pid  # evidence kept for a later tick
        conn.execute(
            "UPDATE task_runs SET ended_at = ended_at - ? WHERE id=?",
            (kbd.TERMINAL_WORKER_REAP_GRACE_SECONDS, run_id),
        )
        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
        assert [pid for pid, _ in signals] == [proc.pid]
    finally:
        proc.kill()
        proc.wait()


def test_one_failing_row_does_not_abort_the_sweep(conn):
    """A signal failure on one run is logged and skipped; the other rows are still reaped."""
    broken, healthy = _sleeper(), _sleeper()
    try:
        _completed_card_with_worker(conn, broken)
        tid, _ = _completed_card_with_worker(conn, healthy)

        def signal_fn(pid, sig):
            if pid == broken.pid:
                raise RuntimeError("boom")
            healthy.kill()

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
    finally:
        for p in (broken, healthy):
            p.kill()
            p.wait()


def _fingerprint(pid):
    fp = kbd._process_fingerprint(pid)
    assert fp is not None, "test process must be fingerprintable"
    return fp


def _record_worker_bound(conn, tid, run_id, pid, *, started_at):
    """Record ``pid`` the way the gateway's bind does: event only, never as the
    run's pid — that is exactly why the row-only reap missed it (t_5574320e)."""
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "worker_bound",
                         {"pid": int(pid), "started_at": started_at}, run_id=run_id)


def _reap_event_payloads(conn, tid, run_id):
    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND run_id=? "
        "AND kind='terminal_worker_reaped'", (tid, run_id))]


def test_bound_interpreter_is_reaped_alongside_the_broker(conn):
    """The run's bound interpreter (``worker_bound`` event, not the row pid) is
    terminated in the same reap, and one event per run row carries a per-pid
    outcome map while keeping the broker's top-level keys."""
    broker, bound = _sleeper(), _sleeper()
    signals = []

    def signal_fn(pid, sig):
        signals.append((pid, sig))
        os.kill(pid, sig)

    try:
        tid, run_id = _completed_card_with_worker(conn, broker)
        _record_worker_bound(conn, tid, run_id, bound.pid,
                             started_at=_fingerprint(bound.pid))

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
        assert broker.wait(timeout=10) is not None
        assert bound.wait(timeout=10) is not None
        assert sorted({p for p, _ in signals}) == sorted([broker.pid, bound.pid])
        run = conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] is None
        events = _reap_event_payloads(conn, tid, run_id)
        assert len(events) == 1  # one event per run row, not one per pid
        assert events[0]["pid"] == broker.pid
        assert events[0]["terminated"] is True and events[0]["sigkill"] is False
        pids = events[0]["pids"]
        assert set(pids) == {str(broker.pid), str(bound.pid)}
        assert all(o["terminated"] is True for o in pids.values())
    finally:
        for p in (broker, bound):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_recycled_or_unverified_bound_pid_is_never_signalled(conn):
    """A bound pid whose fingerprint says recycled, or with no proven identity
    at all, is never signalled by number — the same guards the row pid has."""
    recycled, unverified = _sleeper(), _sleeper()
    brokers = [_sleeper(), _sleeper()]
    try:
        tid, run_id = _completed_card_with_worker(conn, brokers[0])
        _record_worker_bound(conn, tid, run_id, recycled.pid,
                             started_at=_fingerprint(recycled.pid) + " 0")
        tid2, run_id2 = _completed_card_with_worker(conn, brokers[1])
        _record_worker_bound(conn, tid2, run_id2, unverified.pid,
                             started_at=kbd.UNVERIFIED_WORKER_FINGERPRINT)
        for broker in brokers:  # the row pids are gone before the sweep: only bound pids remain
            broker.kill()
            broker.wait()

        assert kbd.reap_terminal_workers(conn) == []
        assert recycled.poll() is None and unverified.poll() is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id2,)).fetchone()[0] is None
        assert _reap_event_payloads(conn, tid, run_id) == []  # nothing was killed: no event
        assert _reap_event_payloads(conn, tid2, run_id2) == []
    finally:
        for p in (recycled, unverified):
            p.kill()
            p.wait()


def test_unverified_row_pid_holds_the_whole_row_as_before(conn):
    """The pre-existing guard stands: an unverified ROW pid that is alive skips
    the row entirely — its bound pid waits for a later tick, nothing is signalled."""
    row_proc, bound = _sleeper(), _sleeper()
    try:
        tid, run_id = _completed_card_with_worker(conn, row_proc)
        conn.execute("UPDATE task_runs SET worker_started_at = ? WHERE id=?",
                     (kbd.UNVERIFIED_WORKER_FINGERPRINT, run_id))
        _record_worker_bound(conn, tid, run_id, bound.pid,
                             started_at=_fingerprint(bound.pid))

        assert kbd.reap_terminal_workers(conn) == []
        assert row_proc.poll() is None and bound.poll() is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] == row_proc.pid
    finally:
        for p in (row_proc, bound):
            p.kill()
            p.wait()


def test_bound_interpreter_is_reaped_even_when_the_broker_already_exited(conn):
    """The incident shape (t_6b58ad7b run 462): the broker is gone by reap
    time and only the bound interpreter is alive — the dead row pid must not
    short-circuit the sweep, the bound pid must still die, and the event must
    book both outcomes."""
    broker, bound = _sleeper(), _sleeper()
    signals = []

    def signal_fn(pid, sig):
        signals.append((pid, sig))
        os.kill(pid, sig)

    try:
        tid, run_id = _completed_card_with_worker(conn, broker)
        _record_worker_bound(conn, tid, run_id, bound.pid,
                             started_at=_fingerprint(bound.pid))
        broker.kill()
        broker.wait()

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
        assert bound.wait(timeout=10) is not None
        assert [p for p, _ in signals] == [bound.pid]  # dead broker never signalled
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?",
                            (run_id,)).fetchone()["worker_pid"] is None
        events = _reap_event_payloads(conn, tid, run_id)
        assert len(events) == 1
        assert events[0]["pid"] == broker.pid and events[0]["terminated"] is True
        pids = events[0]["pids"]
        assert pids[str(broker.pid)]["terminated"] is True
        assert pids[str(bound.pid)]["terminated"] is True
    finally:
        for p in (broker, bound):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_tasks_worker_pid_of_the_same_run_is_reaped_too(conn):
    """Partial-state guard: a task row still pointing at this closed run with
    a live pid contributes it to the kill set (the union liveness checks use)."""
    broker, extra = _sleeper(), _sleeper()
    try:
        tid, run_id = _completed_card_with_worker(conn, broker)
        conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = ?, current_run_id = ? WHERE id = ?",
                     (extra.pid, _fingerprint(extra.pid), run_id, tid))
        broker.kill()
        broker.wait()

        assert kbd.reap_terminal_workers(conn) == [tid]
        assert extra.wait(timeout=10) is not None
        events = _reap_event_payloads(conn, tid, run_id)
        assert str(extra.pid) in events[0]["pids"]
    finally:
        for p in (broker, extra):
            if p.poll() is None:
                p.kill()
                p.wait()
