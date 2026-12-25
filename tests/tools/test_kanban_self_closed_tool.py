"""The worker's own tool surface for a card its run blocked (t_6a1b47ea).

Two invariants pinned here:

* ``kanban_complete`` closes, and ``kanban_block`` amends the reason on, a
  card that THIS session's run blocked — block ends the run, so the old
  run-CAS could never match and every door refused the decided card.
* When the caller's run is no longer the card's current run, the refusal
  names the card's actual state and NEVER echoes a PRIOR attempt's crash
  receipt from ``tasks.last_failure_error`` (the t_6a1b47ea echo sent workers
  chasing a death they had already outlived).
"""
import json

import pytest


@pytest.fixture
def self_blocked_card(monkeypatch, tmp_path):
    """A card blocked by its own claimed run; worker env points at that run."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="verdict", assignee="test-worker")
        assert kb.claim_task(conn, tid) is not None
        run_id = kb._current_run_id(conn, tid)
        assert kb.block_task(conn, tid, reason="FIX-hold", kind="needs_input",
                             expected_run_id=run_id) is True
        kb.add_comment(conn, tid, "worker", "Verdict recorded on-card.\ndeliverable: none")
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return tid, run_id


def test_complete_closes_the_card_the_worker_blocked(self_blocked_card):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    tid, _run_id = self_blocked_card
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "KEEP: filed on-card"}))
    assert out.get("ok") is True, out
    assert out["task_id"] == tid
    conn = kbc.connect()
    try:
        assert kb.get_task(conn, tid).status == "done"
        assert [r.outcome for r in kb.list_runs(conn, tid)] == ["blocked", "completed"]
    finally:
        conn.close()


def test_block_amends_the_reason_from_the_same_session(self_blocked_card):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    tid, _run_id = self_blocked_card
    out = json.loads(kt._handle_block({
        "task_id": tid, "reason": "KEEP — earlier reason superseded", "kind": "needs_input"}))
    assert out.get("ok") is True, out
    assert out["status"] == "blocked"
    assert out["block_kind"] == "needs_input"
    conn = kbc.connect()
    try:
        events = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
        assert len(events) == 2
        raw = events[-1].payload
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        assert payload["amended"] is True
        assert payload["reason"] == "KEEP — earlier reason superseded"
    finally:
        conn.close()


def test_stale_run_refusal_never_quotes_a_prior_crash_receipt(self_blocked_card):
    """After a human unblock + successor dispatch, the blocked worker's late
    kanban_complete is refused by STATE, not by the echo of attempt 1's
    crash receipt sitting in tasks.last_failure_error."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    tid, run_id = self_blocked_card
    receipt = ("pid 1728326 exited with code 130 [owner admission settled "
               "interrupted] Worker's last output: 'Session: local-bf9e07'")
    conn = kbc.connect()
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                         (receipt, tid))
        assert kb.unblock_task(conn, tid) is True
        assert kb.claim_task(conn, tid) is not None
    finally:
        conn.close()

    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "late arrival"}))
    assert out.get("error")
    assert "130" not in out["error"]
    assert "Worker's last output" not in out["error"]
    assert "not the card's current run" in out["error"]
    assert f"your run {run_id}" in out["error"]
    # Nothing moved: the successor still owns the card.
    conn = kbc.connect()
    try:
        task = kb.get_task(conn, tid)
        assert task.status == "running" and task.current_run_id != run_id
    finally:
        conn.close()
