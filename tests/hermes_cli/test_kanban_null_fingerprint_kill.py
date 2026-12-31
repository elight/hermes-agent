"""t_f9d1e6b0 item 3: a NULL worker fingerprint verifies nothing — never signal it.

``tasks.worker_started_at`` is NULL on rows written before fingerprinting existed.
Feeding that NULL into the reclaim paths used to answer "not recycled" and then
SIGTERM/SIGKILL the bare number — a kill with no proof of process identity (the
silent-kill family, t_e2ff1836). The UNVERIFIED marker already had the right
doctrine (#99558: unknown identity is a refusal, not permission); NULL joins it.

Liveness decisions (extend/defer the claim) keep the pre-fingerprint existence
answer: releasing a claim beside a possibly-live worker would spawn a duplicate.
"""

import signal
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        yield conn
    finally:
        conn.close()


def _claimed_running(conn, *, pid: int, started_at, max_runtime=None) -> str:
    tid = kb.create_task(conn, title="job", assignee="worker", max_runtime_seconds=max_runtime)
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, pid)
    old = int(time.time()) - 3600
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_started_at = ?, started_at = ?, claim_expires = ? WHERE id = ?",
                     (started_at, old, old, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
                     (old, tid))
    return tid


def test_null_fingerprint_live_worker_is_never_signalled(monkeypatch):
    """_terminate_reclaimed_worker on a live pid with NULL fingerprint: refuse,
    log, hold the claim — the shape the UNVERIFIED marker already has."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    killed = []
    info = kbd._terminate_reclaimed_worker(4242, kb._host_prefix() + "1",
                                           signal_fn=killed.append, started_at=None)
    assert killed == []
    assert info["host_local"] is True
    assert info["signal_refused"] is True
    assert info["terminated"] is False


def test_null_fingerprint_dead_worker_counts_gone_without_signal(monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    killed = []
    info = kbd._terminate_reclaimed_worker(4242, kb._host_prefix() + "1",
                                           signal_fn=killed.append, started_at=None)
    assert killed == []
    assert info["signal_refused"] is True
    assert info["terminated"] is True


def test_null_fingerprint_legacy_row_still_reads_alive(monkeypatch):
    """Invariant: liveness keeps the existence answer, or a legacy live worker
    would have its claim released beside it (duplicate spawn loop)."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    assert kbd._worker_alive(4242, None) is True


def test_live_null_fingerprint_worker_is_not_killed_by_reclaim_paths(board, monkeypatch):
    """End-to-end: max-runtime enforcement and stale-claim release must not touch
    a live worker whose fingerprint is NULL; the task stays running (claim held)."""
    conn = board
    killed = []
    sig = lambda pid, s: killed.append((pid, s))
    tid = _claimed_running(conn, pid=4242, started_at=None, max_runtime=1)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)

    assert kbd.enforce_max_runtime(conn, signal_fn=sig) == []
    assert kb.release_stale_claims(conn, signal_fn=sig) == 0
    assert killed == []
    task = kb.get_task(conn, tid)
    assert task.status == "running" and task.worker_pid == 4242

    # Once the process is gone the row reclaims normally — still with no signal.
    # (The live phase above deferred, pushing claim_expires forward; age it again.)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    old = int(time.time()) - 3600
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (old, tid))
    assert kb.release_stale_claims(conn, signal_fn=sig) == 1
    assert killed == []
    assert kb.get_task(conn, tid).status == "ready"
