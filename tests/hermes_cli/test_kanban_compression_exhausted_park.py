"""A turn whose context could not be compressed parks the card instead of crashing it.

The failure this covers is real and specific: the compressor could not make the transcript fit, so
the worker gave up with ``compression_exhausted`` and exited 80. The transcript and the session
rows are still in the owner's store, so another attempt starting from scratch helps nobody — the
card waits for a human, and the card's hand-off comment is where the next responder reads that.
Before this, the same exit booked a crash, burned a retry of the identical bloated session, and
then tripped the failure breaker.

The test drives the dispatcher's dead-worker sweep exactly as the daemon tick does: seed the
attempt the way a managed worker books it (``owner_admitted`` + ``worker_bound`` + a
``worker_result`` event carrying exit 80, the shape
``kanban_owner_recovery.managed_run_exit_code`` reads), call ``detect_crashed_workers``, and read
the card and the run back.
"""
import json
import time
from types import SimpleNamespace

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.worker_exit_codes import (
    KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE as EXHAUSTED,
    KANBAN_RATE_LIMIT_EXIT_CODE as RATE_LIMIT,
    KANBAN_TERMINAL_PROVIDER_EXIT_CODE as TERMINAL_PROVIDER,
)
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
CLAIM_LOCK = f"{HOST}:6000001"
BIRTH = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"
SESSION_ID = "local-compression-exhausted"
REQUEST_ID = 'kanban:["default","t_exhausted",1]'
LAST_OUTPUT = (
    "Compressor could not fit the transcript: two summariser timeouts at the cap. "
    "Session retained so the next turn can start from a clean window."
)
# The worker died: a pid beyond the host's pid_max can only be dead, so no real process is named.
DEAD_PID = 4_200_000


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A scratch board plus the scratch admission ledger an owner receipt points at.

    The ledger holds one settled admission for the run — the evidence that nothing can still be
    executing the attempt. Without it the sweep is paused by the owner gate and never reaches the
    booking under test.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    home = tmp_path / ".hermes"
    path = tmp_path / "kanban.db"
    kbc.init_db(path)
    conn = kbc.connect(path)
    store = open_persistence(profile_scope(home=home), eager=True)
    seed_session(store, SESSION_ID, "cli")
    seed_admission(store, SESSION_ID, REQUEST_ID, "terminal", "completed")
    try:
        yield SimpleNamespace(conn=conn, session_db=str(home / "state.db"), home=home)
    finally:
        store.close()
        conn.close()


def _seed_task(conn, tid: str, run_id: int) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires,"
        " worker_pid, worker_started_at, current_run_id, started_at) "
        "VALUES (?, ?, 'code-monkey', 'running', ?, ?, ?, ?, ?, ?, ?)",
        (tid, f"park the exhausted run ({tid})", NOW - 3600, CLAIM_LOCK, NOW + 3600,
         DEAD_PID, BIRTH, run_id, NOW - 3600),
    )


def _event(conn, tid: str, run_id: int, kind: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO task_events (run_id, task_id, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, tid, kind, json.dumps(payload), NOW),
    )


def _dead_attempt(env, *, exit_code: int = EXHAUSTED, write_worker_result: bool = True,
                  output: str | None = LAST_OUTPUT, write_admission: bool = True) -> tuple[str, int]:
    """A run whose worker died on ``exit_code``, booked the way a managed worker books it."""
    conn = env.conn
    tid = "t_exhausted"
    _seed_task(conn, tid, 1)
    conn.execute(
        "INSERT INTO task_runs (id, task_id, profile, status, claim_lock, claim_expires,"
        " worker_pid, started_at) VALUES (1, ?, 'code-monkey', 'running', ?, ?, ?, ?)",
        (tid, CLAIM_LOCK, NOW + 3600, DEAD_PID, NOW - 3600),
    )
    if write_admission:
        # The owner took the turn and bound its interpreter: the managed shape.
        _event(conn, tid, 1, "owner_admitted", {
            "db": env.session_db, "session_id": SESSION_ID,
            "request_id": REQUEST_ID, "pid": DEAD_PID,
        })
        _event(conn, tid, 1, "worker_bound", {
            "pid": DEAD_PID, "claim_lock": CLAIM_LOCK, "started_at": BIRTH,
        })
    if write_worker_result:
        _event(conn, tid, 1, "worker_result", {
            "pid": DEAD_PID, "claim_lock": CLAIM_LOCK, "exit_code": exit_code,
            "last_output": output if output is not None else "",
        })
    conn.commit()
    return tid, 1


def test_exhausted_attempt_parks_the_card_with_a_handoff(env):
    """The card lands blocked with the resume material on it; the run is not a crash and the
    retry budget is untouched."""
    tid, run_id = _dead_attempt(env)

    crashed = kbd.detect_crashed_workers(env.conn)

    task = kb.get_task(env.conn, tid)
    assert task is not None
    assert task.status == "blocked"
    assert task.block_kind == "needs_input"
    assert task.consecutive_failures == 0, "an exhausted context must not spend the retry budget"
    assert task.current_run_id is None
    assert task.claim_lock is None
    assert task.worker_pid is None
    assert "exhausted" in (task.last_failure_error or "").lower()

    assert crashed == [], "a park is not a crash: the sweep's crash report must not name it"
    assert getattr(kbd.detect_crashed_workers, "_last_rate_limited", []) == []
    assert tid in getattr(kbd.detect_crashed_workers, "_last_auto_blocked", []), \
        "the park must still reach the dispatcher's parked list"

    run = env.conn.execute(
        "SELECT outcome, metadata FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["outcome"] == "compression_exhausted", run["outcome"]
    assert json.loads(run["metadata"])["compression_exhausted"] is True

    kinds = [row["kind"] for row in env.conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]
    assert "compression_exhausted" in kinds, kinds
    assert "blocked" in kinds, kinds

    comments = env.conn.execute(
        "SELECT author, body FROM task_comments WHERE task_id = ? ORDER BY id", (tid,)).fetchall()
    assert len(comments) == 1, [row["author"] for row in comments]
    assert comments[0]["author"] == "dispatcher"
    body = comments[0]["body"]
    # The whole point of the park: whoever picks this up can find the session and the last step.
    assert SESSION_ID in body
    assert env.session_db in body
    assert "--resume" in body
    assert LAST_OUTPUT in body


def test_exhaustion_parks_from_the_worker_log_route_too(env, monkeypatch):
    """The exit 80 also arrives from the worker-log trailer, with no ``worker_result`` to read.

    The sweep reads that witness on a run whose owner never recorded a result, and the park is the
    same. With no result and no admission receipt the hand-off says ``unknown`` for the session and
    names the reply it does not have, rather than raising: a park must not depend on evidence the
    worker failed to write.
    """
    conn = env.conn
    tid, _ = _dead_attempt(env, write_worker_result=False, write_admission=False)
    log = env.home / f"{tid}.log"
    log.write_text(
        "Compressor gave up after two summariser timeouts at the cap.\n"
        f"{KANBAN_WORKER_EXIT_TRAILER}{EXHAUSTED}\n",
        encoding="utf-8",
    )
    # The board's own log-path resolver is what the witness reads through; point it at the file.
    monkeypatch.setattr("hermes_cli.kanban_db.worker_log_path",
                        lambda _tid, *, board=None: log)

    assert kbd.detect_crashed_workers(conn) == []

    task = kb.get_task(conn, tid)
    assert task is not None
    assert (task.status, task.block_kind, task.consecutive_failures) == (
        "blocked", "needs_input", 0)
    body = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = ?", (tid,)).fetchone()["body"]
    assert "unknown" in body
    assert "the attempt recorded no final reply" in body


@pytest.mark.parametrize(
    "exit_code, outcome, failures, status, rate_limited",
    [
        (1, "crashed", 1, "ready", False),
        (TERMINAL_PROVIDER, "crashed", 1, "blocked", False),
        (RATE_LIMIT, "rate_limited", 0, "ready", True),
    ],
    ids=["plain-crash", "terminal-provider", "rate-limit"],
)
def test_every_other_exit_path_is_untouched(env, exit_code, outcome, failures, status,
                                            rate_limited):
    """Exit 1 still crashes and counts, 78 still blocks, 75 still requeues un-counted."""
    tid, run_id = _dead_attempt(env, exit_code=exit_code)

    crashed = kbd.detect_crashed_workers(env.conn)
    assert crashed == ([tid] if exit_code != RATE_LIMIT else [])
    assert getattr(kbd.detect_crashed_workers, "_last_rate_limited", []) == (
        [tid] if rate_limited else [])

    task = kb.get_task(env.conn, tid)
    assert task is not None
    assert task.status == status
    assert task.consecutive_failures == failures
    run = env.conn.execute("SELECT outcome FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["outcome"] == outcome
    if exit_code != RATE_LIMIT:
        assert env.conn.execute(
            "SELECT id FROM task_comments WHERE task_id = ?", (tid,)).fetchone() is None


def test_the_dead_pid_assumption_holds():
    """The fixture's pid really is dead, or the sweep would never look at the run at all."""
    assert not psutil.pid_exists(DEAD_PID)
