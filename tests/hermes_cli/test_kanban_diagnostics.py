"""Tests for hermes_cli.kanban_diagnostics — rule-engine that produces
structured distress signals (diagnostics) for kanban tasks.

These tests exercise each rule in isolation using minimal in-memory
task/event/run fixtures (no DB) plus a few integration-style cases
that round-trip through the real kanban_db to make sure the rule
engine works on sqlite3.Row objects as well as dataclasses.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_diagnostics as kd


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task(**overrides):
    base = {
        "id": "t_demo00",
        "title": "demo task",
        "assignee": "demo",
        "status": "ready",
        "consecutive_failures": 0,
        "last_failure_error": None,
    }
    base.update(overrides)
    return base


def _event(kind, ts=None, **payload):
    return {
        "kind": kind,
        "created_at": int(ts if ts is not None else time.time()),
        "payload": payload or None,
    }


def _run(outcome="completed", run_id=1, error=None):
    return {
        "id": run_id,
        "outcome": outcome,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Each rule — positive + negative + clearing
# ---------------------------------------------------------------------------
















def test_running_with_open_parents_fires_only_while_running():
    """A running card whose parent is not terminal is flagged; the same graph
    on a ready/todo card (the gate is holding it) and a done parent are not."""
    graph = {"parents": [{"id": "t_parent", "title": "p", "status": "todo"}], "children": []}
    diags = kd.compute_task_diagnostics(_task(status="running", started_at=100), [], [], graph=graph)
    assert [d.kind for d in diags] == ["running_with_open_parents"]
    assert diags[0].data["open_parents"] == [{"id": "t_parent", "status": "todo"}]
    assert "hermes kanban unlink t_parent t_demo00" in diags[0].actions[0].payload["command"]
    assert kd.compute_task_diagnostics(_task(status="todo"), [], [], graph=graph) == []
    done_graph = {"parents": [{"id": "t_parent", "title": "p", "status": "done"}], "children": []}
    assert kd.compute_task_diagnostics(_task(status="running"), [], [], graph=done_graph) == []


def test_stuck_in_blocked_fires_past_threshold():
    now = int(time.time())
    task = _task(status="blocked")
    events = [
        _event("blocked", ts=now - 3600 * 48, reason="needs approval"),
    ]
    diags = kd.compute_task_diagnostics(
        task, events, [], now=now,
    )
    assert len(diags) == 1
    d = diags[0]
    assert d.kind == "stuck_in_blocked"
    assert d.severity == "warning"
    assert d.data["age_hours"] >= 48








# ---------------------------------------------------------------------------
# Severity sorting
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Integration — runs through real kanban_db so sqlite.Row fields work
# ---------------------------------------------------------------------------


def test_engine_works_on_sqlite_row_objects(kanban_home):
    """Regression: the rule functions must handle sqlite3.Row (which
    supports mapping access but not attribute access and isn't a dict)
    as well as dataclass Task / plain dict. The API layer passes Row
    objects directly.
    """
    conn = kbc.connect()
    try:
        parent = kb.create_task(conn, title="p", assignee="w")
        real = kb.create_task(conn, title="r", assignee="x", created_by="w")
        with pytest.raises(kb.HallucinatedCardsError):
            kb.complete_task(
                conn, parent,
                summary="with phantom", created_cards=[real, "t_deadbeef1"],
            )
        # Pull Row objects the way the API helper does.
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (parent,),
        ).fetchone()
        events = list(conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        runs = list(conn.execute(
            "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        diags = kd.compute_task_diagnostics(row, events, runs)
        assert len(diags) == 1
        assert diags[0].kind == "hallucinated_cards"
        assert "t_deadbeef1" in diags[0].data["phantom_ids"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Error-tolerance: a broken rule shouldn't 500 the whole compute call
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# stranded_in_ready
#
# Surfaces ready tasks that nobody has claimed within the threshold.
# Identity-agnostic by design: catches typo'd assignees, deleted profiles,
# down external worker pools, and misconfigured dispatchers in one rule.
# ---------------------------------------------------------------------------


def test_stranded_in_ready_fires_when_age_exceeds_threshold():
    """Default threshold = 30 min. A ready task promoted 45 min ago
    with no claim should fire as a warning."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    # 45 min = 2700s, threshold = 1800s.
    events = [_event("created", ts=now - 45 * 60)]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    stranded = [d for d in diags if d.kind == "stranded_in_ready"]
    assert len(stranded) == 1
    assert stranded[0].severity == "warning"
    assert stranded[0].data["age_seconds"] == 45 * 60
    assert stranded[0].data["assignee"] == "demo"




# ---------------------------------------------------------------------------
# triage_aux_unavailable rule — auto-decompose aware
# ---------------------------------------------------------------------------


def _triage_task():
    return _task(id="t_triage1", status="triage")








def test_severity_at_or_above_uses_threshold_semantics():
    assert kd.severity_at_or_above("warning", "warning") is True
    assert kd.severity_at_or_above("error", "warning") is True
    assert kd.severity_at_or_above("critical", "warning") is True
    assert kd.severity_at_or_above("critical", "error") is True
    assert kd.severity_at_or_above("warning", "error") is False
    assert kd.severity_at_or_above("error", "critical") is False
    assert kd.severity_at_or_above("mystery", "warning") is False
    assert kd.severity_at_or_above("warning", None) is True


# ---------------------------------------------------------------------------
# stale_running — approval_pending heartbeat flag + per-attempt start (t_13f5c0a6)
# ---------------------------------------------------------------------------

_NOW = int(time.time())


def _stale_task(**overrides):
    """The shape ``_rule_stale_running`` names: running, claim expired 2 h ago,
    last beat 3 h ago, no recorded live pid. ``started_at`` is the FIRST
    attempt's start (frozen by design); the active run (#7) started 30 min ago."""
    base = {
        "id": "t_stale01",
        "status": "running",
        "claim_expires": _NOW - 2 * 3600,
        "claim_lock": f"{kb._host_prefix()}4242",
        "last_heartbeat_at": _NOW - 3 * 3600,
        "worker_pid": None,
        "worker_started_at": None,
        "current_run_id": 7,
        "started_at": _NOW - 10 * 86400,
    }
    base.update(overrides)
    return _task(**base)


def _hb(run_id, ts, **payload):
    return {"kind": "heartbeat", "run_id": run_id, "created_at": ts, "payload": payload or None}


_ATTEMPT_RUNS = [{"id": 7, "outcome": None, "started_at": _NOW - 1800}]


def _stale_diag(task, events, runs):
    diags = [d for d in kd.compute_task_diagnostics(task, events, runs, now=_NOW)
             if d.kind == "stale_running"]
    assert len(diags) == 1
    return diags[0]


def test_stale_running_surfaces_approval_pending_and_per_attempt_start():
    """Triage must see WHY a beating slot wedged: the latest heartbeat of the
    ACTIVE run says a human approval was pending, and the age shown is the
    attempt's start, not the frozen ``tasks.started_at`` (a 16-crash storm once
    read as “one worker ran 28 h”)."""
    task = _stale_task()
    events = [_hb(7, _NOW - 4 * 3600), _hb(7, _NOW - 3 * 3600, approval_pending=True)]
    d = _stale_diag(task, events, _ATTEMPT_RUNS)
    assert d.data["approval_pending"] is True
    assert "approval_pending" in d.detail
    assert d.data["active_started_at"] == _NOW - 1800
    assert d.data["active_started_at"] != task["started_at"]


def test_stale_running_flag_clears_when_the_latest_beat_is_plain():
    """A resumed worker's plain beat supersedes an earlier parked one: only the
    LATEST heartbeat of the run speaks."""
    events = [_hb(7, _NOW - 4 * 3600, approval_pending=True), _hb(7, _NOW - 3 * 3600)]
    d = _stale_diag(_stale_task(), events, _ATTEMPT_RUNS)
    assert d.data["approval_pending"] is False
    assert "approval_pending" not in d.detail


def test_stale_running_flag_reads_only_the_active_runs_heartbeats():
    """An earlier attempt's park says nothing about this run (same run-scope rule
    as the recorded pids)."""
    events = [_hb(7, _NOW - 3 * 3600), _hb(6, _NOW - 2 * 3600, approval_pending=True)]
    d = _stale_diag(_stale_task(), events, _ATTEMPT_RUNS)
    assert d.data["approval_pending"] is False


def test_stale_running_active_start_coalesces_like_the_reclaim_query():
    """No run rows, or a run row with NULL started_at: COALESCE falls to
    ``tasks.started_at``, exactly as enforce_max_runtime's expression does."""
    d = _stale_diag(_stale_task(), [], [])
    assert d.data["active_started_at"] == _NOW - 10 * 86400
    d = _stale_diag(_stale_task(), [], [{"id": 7, "outcome": None, "started_at": None}])
    assert d.data["active_started_at"] == _NOW - 10 * 86400
    assert d.data["approval_pending"] is False
