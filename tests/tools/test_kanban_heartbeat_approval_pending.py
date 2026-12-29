"""Approval-parked heartbeat flag (t_13f5c0a6, design t_b93ef155 D3).

While an approval-parked worker KEEPS heartbeating ("stamp, do not starve"),
the heartbeat bridge marks the event payload ``approval_pending: true`` so
dispatcher/reclaim/ops triage can tell a live park from a wedged slot that
still beats. The flag lives ONLY in the event payload; heartbeat columns and
reclaim eligibility never move with it (reclaim neutrality is covered in
tests/hermes_cli/test_kanban_owner_receipt_reclaim.py).
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def worker_board(monkeypatch, tmp_path):
    """A dispatcher-spawned worker's view: real scratch board, claimed card,
    ``HERMES_KANBAN_*`` env pinned to this run, claim-lock env absent so both
    bridge writes use the default claimer."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_CLAIM_LOCK", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="parked worker", assignee="test-worker",
                             body="deliverable: none")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    from tools import kanban_tools as kt
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)
    return tid


def _heartbeat_payloads(tid):
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        rows = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'heartbeat' "
            "ORDER BY id", (tid,)).fetchall()
    finally:
        conn.close()
    return [json.loads(r[0]) if r[0] else {} for r in rows]


def test_plain_path_payload_stays_flag_free(worker_board):
    """No open wait -> the auto-heartbeat payload is exactly what it was before."""
    from tools import kanban_tools as kt
    assert kt.heartbeat_current_worker_from_env() is True
    assert _heartbeat_payloads(worker_board) == [{}]


def test_parked_wait_flags_the_heartbeat_and_resume_clears_it(worker_board, monkeypatch):
    from tools import kanban_tools as kt
    from tools.approval_human_wait import human_wait_pending, human_wait_window

    # Hold the approval entry: this is the state the gateway poll loop keeps
    # open (tools/approval_gateway_wait.py:88) for the whole park.
    with human_wait_window():
        assert human_wait_pending() is True
        monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)
        assert kt.heartbeat_current_worker_from_env() is True
        beats = _heartbeat_payloads(worker_board)
        assert beats[-1].get("approval_pending") is True

    # Resume: the answer arrived, the window closed; the next beat is flag-free.
    assert human_wait_pending() is False
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)
    assert kt.heartbeat_current_worker_from_env() is True
    beats = _heartbeat_payloads(worker_board)
    assert len(beats) == 2
    assert "approval_pending" not in beats[-1]


def test_heartbeat_worker_merges_extra_payload_without_touching_columns(worker_board):
    """``heartbeat_worker(extra_payload=...)`` is payload-only: the merge (note +
    marker) lands in the event, the task/task_runs heartbeat columns behave
    exactly as for a plain beat."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        assert kbd.heartbeat_worker(conn, worker_board,
                                    extra_payload={"approval_pending": True}) is True
        plain_ts = conn.execute(
            "SELECT last_heartbeat_at FROM tasks WHERE id = ?", (worker_board,)).fetchone()[0]
        assert plain_ts is not None
        assert kbd.heartbeat_worker(conn, worker_board, note="explicit tool beat",
                                    extra_payload={"approval_pending": True}) is True
        assert kbd.heartbeat_worker(conn, worker_board, note="just a note") is True

        row = conn.execute(
            "SELECT t.last_heartbeat_at, r.last_heartbeat_at "
            "FROM tasks t JOIN task_runs r ON r.id = t.current_run_id WHERE t.id = ?",
            (worker_board,)).fetchone()
        assert row[0] is not None and row[1] is not None  # columns stamped, as always

    payloads = _heartbeat_payloads(worker_board)
    assert payloads[0] == {"approval_pending": True}          # marker alone
    assert payloads[1] == {"note": "explicit tool beat",      # note + marker merge
                           "approval_pending": True}
    assert payloads[2] == {"note": "just a note"}             # plain tool beat unchanged
    # The task's explicit-tool path (kanban_heartbeat note=...) is unaffected by the flag.
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker_board).status == "running"
