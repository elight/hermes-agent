"""Dispatcher-side reaper for kanban run-owned jobs (t_055dd556, incident step 3).

Invariant: once a kanban run is over — completed, blocked, crashed, reclaimed
or timed out — the background jobs it spawned (``persist_on_release`` included)
must not keep running unowned. The registry checkpoint records which run owns
each job; the dispatcher validates that against the board and kills the job.
Every bookkeeping end clears or replaces ``tasks.current_run_id``, so
``current_run_id != entry.kanban_run_id`` is the single run-end predicate.
Unstamped (intentionally detached, #41225) and foreign-board jobs are never
touched, and a job of a still-current run dies only at its lifetime cap.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import hermes_cli.kanban_db as kb
import hermes_cli.kanban_db_connect as kbc
import hermes_cli.kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch import run_jobs
from tests.waiting import wait_until

GRACE = run_jobs.KANBAN_JOB_REAP_GRACE_SECONDS


@pytest.fixture()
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


NAMED = "hermes-agent"  # a named slug, like the production board on dev/cron hosts


@pytest.fixture()
def named_conn(tmp_path, monkeypatch):
    """Home whose CURRENT board is a named slug.

    This is the shape a bare ``hermes kanban dispatch`` runs on (no ``--board``,
    so the tick passes ``board=None`` and every board authority must come from
    ``current`` / ``HERMES_KANBAN_BOARD``).
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.create_board(NAMED)
    kb.set_current_board(NAMED)
    db_path = kb.kanban_db_path(board=NAMED)
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db(board=NAMED)
    with kbc.connect() as c:  # no board arg: resolves through `current`, like the CLI
        yield c


def _entry(task_id, run_id, *, board="default", started_at=None, pid=None,
           host_start_time=None, systemd_unit=None, session_id=None):
    entry = {
        "session_id": session_id or f"proc_{task_id}_{run_id}",
        "command": "sleep 300",
        "pid": pid,
        "pid_scope": "host",
        "host_start_time": host_start_time,
        "systemd_unit": systemd_unit,
        "cwd": "/tmp",
        "started_at": time.time() if started_at is None else started_at,
        "task_id": "container-key",
        "kanban_task_id": task_id,
        "kanban_run_id": run_id,
        "kanban_board": board,
        "persist_on_release": True,
    }
    return entry


def _write_processes_json(home: Path, entries):
    (home / "processes.json").write_text(json.dumps(entries), encoding="utf-8")


def _finished_card(conn, tmp_path, *, age=None):
    """A claimed card booked complete, its run aged past the reap grace."""
    tid = kb.create_task(conn, title="finished", assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run_id = kb._current_run_id(conn, tid)
    kb.add_comment(conn, tid, "worker", "deliverable: none")  # declare to the deliverable gate
    assert kb.complete_task(conn, tid, result="done", expected_run_id=run_id) is True
    if age is None:
        age = GRACE + 600
    conn.execute("UPDATE task_runs SET ended_at = ended_at - ? WHERE id = ?", (age, run_id))
    conn.commit()
    return tid, run_id


def _event_kinds(conn, tid):
    return [r[0] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ?", (tid,)).fetchall()]


class TestClassify:
    def test_run_ended_past_grace_is_reaped(self):
        e = _entry("t_a", 5)
        state = {"current_run_id": None, "ended_at": 1000, "max_runtime_seconds": None}
        assert run_jobs.classify_run_job(e, now=1000 + GRACE + 1, run_state=state,
                                         want_board="default") == "run_ended"

    def test_run_ended_within_grace_survives(self):
        e = _entry("t_a", 5)
        state = {"current_run_id": None, "ended_at": 1000, "max_runtime_seconds": None}
        assert run_jobs.classify_run_job(e, now=1000 + 60, run_state=state,
                                         want_board="default") is None

    def test_new_run_on_the_same_card_is_not_orphan(self):
        # current_run_id replaced: the OLD run's jobs are orphans; a record
        # bearing the NEW run id is live.
        old = _entry("t_a", 5)
        live = _entry("t_a", 6)
        state = {"current_run_id": 6, "ended_at": None, "max_runtime_seconds": None}
        assert run_jobs.classify_run_job(old, now=10**12, run_state=state,
                                         want_board="default") == "run_ended"
        assert run_jobs.classify_run_job(live, now=10**9, run_state=state,
                                         want_board="default") is None

    def test_lost_ended_at_evidence_still_counts_as_ended(self):
        e = _entry("t_a", 5)
        state = {"current_run_id": 9, "ended_at": None, "max_runtime_seconds": None}
        assert run_jobs.classify_run_job(e, now=10**9, run_state=state,
                                         want_board="default") == "run_ended"

    def test_current_run_dies_only_at_its_cap(self):
        # Age must be provable: a real started_at, aged past the task's cap.
        state = {"current_run_id": 5, "ended_at": None, "max_runtime_seconds": 3600}
        cap = run_jobs.kanban_job_max_age_seconds(3600)
        base = 1_000_000.0
        e = _entry("t_a", 5, started_at=base)
        assert run_jobs.classify_run_job(e, now=base + cap + GRACE + 10, run_state=state,
                                         want_board="default") == "lifetime_cap"
        assert run_jobs.classify_run_job(e, now=base + 3600, run_state=state,
                                         want_board="default") is None

    def test_unknown_age_current_run_survives(self):
        e = _entry("t_a", 5, started_at=0)
        e["started_at"] = 0
        state = {"current_run_id": 5, "ended_at": None, "max_runtime_seconds": None}
        assert run_jobs.classify_run_job(e, now=10**9, run_state=state,
                                         want_board="default") is None

    def test_detached_foreign_and_unknown_are_never_claimed(self):
        state = {"current_run_id": None, "ended_at": 0, "max_runtime_seconds": None}
        plain = _entry("t_a", 5)
        plain.update(kanban_task_id="", kanban_run_id=0)
        assert run_jobs.classify_run_job(plain, now=10**9, run_state=state,
                                         want_board="default") is None
        foreign = _entry("t_a", 5, board="other-board")
        assert run_jobs.classify_run_job(foreign, now=10**9, run_state=state,
                                         want_board="default") is None
        assert run_jobs.classify_run_job(_entry("t_ghost", 5), now=10**9,
                                         run_state=None, want_board="default") is None


class TestDispatchTick:
    def test_finished_run_job_is_reaped_on_dispatch_tick(self, conn, tmp_path, monkeypatch):
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(conn, tmp_path)
        _write_processes_json(home, [_entry(tid, run_id)])
        killed = []
        result = kbd.dispatch_once(
            conn, spawn_fn=lambda *a, **k: 0, dry_run=True, max_spawn=0,
            reap_homes=[home], kill_fn=killed.append)
        assert tid in result.reaped_run_jobs
        assert killed and killed[0]["kanban_task_id"] == tid
        assert "run_jobs_reaped" in _event_kinds(conn, tid)

    def test_detached_job_survives_its_run_end(self, conn, tmp_path):
        # #41225 must not regress: no stamp, no reap, no event.
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(conn, tmp_path)
        e = _entry(tid, run_id)
        e.update(kanban_task_id="", kanban_run_id=0, kanban_board="")
        _write_processes_json(home, [e])
        killed = []
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 0, dry_run=True,
                                   max_spawn=0, reap_homes=[home], kill_fn=killed.append)
        assert result.reaped_run_jobs == []
        assert killed == []

    def test_foreign_board_record_is_never_touched(self, conn, tmp_path):
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(conn, tmp_path)
        _write_processes_json(home, [_entry(tid, run_id, board="some-other-board")])
        killed = []
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 0, dry_run=True,
                                   max_spawn=0, reap_homes=[home], kill_fn=killed.append)
        assert result.reaped_run_jobs == [] and killed == []


class TestNamedCurrentBoard:
    """``board=None`` ticks on a host whose current board is a named slug.

    ``kanban_ops._cmd_dispatch`` calls ``dispatch_once`` with no ``board`` at all,
    so the reaper's board authority has to be resolved the same way the spawn
    resolves the stamp it writes into ``HERMES_KANBAN_BOARD``. Demanding a literal
    "default" made the durable sweep blind to the workers this very tick stamped
    on every named-current host.
    """

    def test_board_none_tick_reaps_the_current_board_stamp(self, named_conn, tmp_path):
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(named_conn, tmp_path)
        # Exactly what _default_spawn stamps for a board=None tick on this host:
        # ``_normalize_board_slug(board) or get_current_board()``.
        stamp = kb._normalize_board_slug(None) or kb.get_current_board()
        assert stamp == NAMED
        _write_processes_json(home, [_entry(tid, run_id, board=stamp)])
        killed = []
        result = kbd.dispatch_once(
            named_conn, spawn_fn=lambda *a, **k: 0, dry_run=True, max_spawn=0,
            reap_homes=[home], kill_fn=killed.append)
        assert result.reaped_run_jobs == [tid]
        assert killed and killed[0]["kanban_board"] == NAMED
        assert "run_jobs_reaped" in _event_kinds(named_conn, tid)

    def test_board_none_tick_spares_a_default_stamp_on_a_named_host(self, named_conn, tmp_path):
        # The mirror image, and the dangerous half: run ids are per-board, so a
        # "default"-stamped job belonging to the DEFAULT board can carry a run id
        # that also exists on THIS board. A named host's tick has no authority
        # over it — matching on a literal would burn a live job.
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(named_conn, tmp_path)
        _write_processes_json(home, [_entry(tid, run_id, board=kb.DEFAULT_BOARD)])
        killed = []
        result = kbd.dispatch_once(
            named_conn, spawn_fn=lambda *a, **k: 0, dry_run=True, max_spawn=0,
            reap_homes=[home], kill_fn=killed.append)
        assert result.reaped_run_jobs == [] and killed == []
        assert "run_jobs_reaped" not in _event_kinds(named_conn, tid)

    def test_explicit_named_board_tick_is_unchanged(self, named_conn, tmp_path):
        # The gateway's per-board ticks pass the slug explicitly: same outcome.
        home = Path(os.environ["HERMES_HOME"])
        tid, run_id = _finished_card(named_conn, tmp_path)
        _write_processes_json(home, [_entry(tid, run_id, board=NAMED)])
        killed = []
        result = kbd.dispatch_once(
            named_conn, board=NAMED, spawn_fn=lambda *a, **k: 0, dry_run=True,
            max_spawn=0, reap_homes=[home], kill_fn=killed.append)
        assert result.reaped_run_jobs == [tid]
        assert killed and killed[0]["kanban_board"] == NAMED


class TestRealKill:
    def test_live_orphan_dies_and_recycled_pid_is_spared(self, conn, tmp_path):
        from terminal_backends.process_registry import ProcessRegistry

        home = Path(os.environ["HERMES_HOME"])
        stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        tid, run_id = _finished_card(conn, tmp_path)
        orphans = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL) for _ in range(2)]
        wait_until(lambda: all(p.poll() is None for p in orphans), timeout=5.0,
                   what="orphans to start")
        entries = [_entry(tid, run_id, pid=p.pid, session_id=f"proc_orphan_{i}",
                          host_start_time=ProcessRegistry._safe_host_start_time(p.pid))
                   for i, p in enumerate(orphans)]
        # A legacy row's fingerprint can point at a recycled PID: the stranger
        # must never be signalled, and its record reports no kill.
        entries.append(_entry(tid, run_id, pid=stranger.pid, session_id="proc_recycled",
                              host_start_time=(ProcessRegistry._safe_host_start_time(stranger.pid) or 0) - 10**6))
        _write_processes_json(home, entries)
        try:
            reap = run_jobs.reap_run_jobs(conn, board=None, homes=[home])
            assert tid in reap
            for p in orphans:
                assert p.wait(timeout=10) is not None, "run-orphan survived its reap"
            assert stranger.poll() is None, "recycled PID was signalled"
            payloads = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'run_jobs_reaped'",
                (tid,)).fetchall()]
            assert payloads and payloads[0]["count"] == 2
            # Idempotent next tick: nothing alive remains, so no second event.
            assert run_jobs.reap_run_jobs(conn, board=None, homes=[home]) == []
            assert conn.execute("SELECT count(*) FROM task_events WHERE kind = 'run_jobs_reaped'"
                                ).fetchone()[0] == 1
        finally:
            for p in orphans + [stranger]:
                p.kill()


class TestWiring:
    def test_terminal_worker_reaper_reexport_is_the_same_function(self):
        # The move to the subpackage module must not fork the public surface.
        assert kbd.reap_terminal_workers is run_jobs.reap_terminal_workers
        assert hasattr(kbd, "TERMINAL_WORKER_REAP_GRACE_SECONDS")

    def test_tick_activity_reports_run_jobs(self):
        assert "reaped_run_jobs" in kb._TICK_ACTIVITY_FIELDS
        assert "reaped_run_jobs" in kbd.DispatchResult.__dataclass_fields__
