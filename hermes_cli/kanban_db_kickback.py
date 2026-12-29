"""Review-handoff status: whether a run is review-sourced, who a rejected or
reopened card goes back to, and what lifecycle status a handed-off run reports.

Split out of ``hermes_cli.kanban_db`` under the file-line ratchet
(t_327353f1; the split pattern follows t_b13a4839's respawn-guard).
``kanban_db`` re-imports every name in this module at its foot, so
``kb._retry_status_for_run`` / ``kb.goal_run_status`` and the facade attribute
paths keep resolving — including for monkeypatched tests and the late-bound
``_kb`` calls from the dispatcher and gateway. Origin-resident helpers are
reached late-bound via ``_kb`` exactly as in the sibling topic modules.
"""

from __future__ import annotations

import sqlite3
from typing import Optional


def _retry_status_for_run(
    conn: sqlite3.Connection, task_id: str, run_id: Optional[int] = None,
) -> str:
    """``review`` when the run's ``claimed`` event says ``source_status=review``,
    else ``ready`` — one place, so crash/timeout/reclaim can't silently turn a
    reviewer run into an implementation run."""
    if run_id is None:
        run_id = _kb._current_run_id(conn, task_id)
    if run_id is None:
        return "ready"
    event = _kb._latest_event(conn, task_id, "claimed", run_id)
    payload = _kb._json_dict(_kb._row_get(event, "payload"))
    return "review" if payload.get("source_status") == "review" else "ready"


def _kickback_target(
    conn: sqlite3.Connection, task_id: str, *,
    recorded: Optional[str], handed_off_from: Optional[str],
) -> Optional[str]:
    """Resolve who a rejected/reopened card goes to (t_327353f1 kickback loop).

    The ``review_requested`` handoff pointer is trusted only when it is
    non-blank AND does not name the profile being handed off FROM. A
    ``request_review`` mis-issued from the reviewer's own run stamped exactly
    that self-reference, and handing the card back to its reviewer spawns a
    reviewer run to implement the reviewer's own send-back — a loop the worker
    cannot exit (reassign is CLI-fenced from inside the run; t_ee3785a1 cost
    three runs and a human keystroke). Blank or self-referential provenance
    falls back to the LAST run that is neither claimed from the review column
    nor carries the handed-off-from profile — a reviewer run claimed from
    READY (the legacy misroute, t_ee3785a1 run 400) implements nothing; the
    claim column lies about the actor, the profile does not. SOLO-PROFILE
    EXCEPTION: when NO other profile ever ran the card, its reviewer IS its
    coder (the single-operator board, t_327353f1 review round 1 red) and a
    second pass restores the handed-off-from profile's own implement-phase
    run — refusing there would strand the card, which is worse than the loop
    this guard kills. No implement-phase run returns None — the caller keeps
    its loud refusal; routing must never invent provenance."""
    if recorded is not None and recorded != handed_off_from:
        return recorded
    runs = conn.execute(
        "SELECT id, profile FROM task_runs WHERE task_id = ? AND profile IS NOT NULL "
        "ORDER BY id DESC LIMIT 50",
        (task_id,),
    ).fetchall()
    phases = [_retry_status_for_run(conn, task_id, run["id"]) for run in runs]
    for exclude_actor in (True, False):
        for run, phase in zip(runs, phases):
            if phase == "review":
                continue
            if exclude_actor and run["profile"] == handed_off_from:
                continue
            return run["profile"]
    return None


# Run outcome -> lifecycle status a goal loop should report for a handed-off run.
_RUN_OUTCOME_TERMINAL_STATUS = {
    "completed": "done",
    "review_requested": "review",
    "changes_requested": "changes_requested",
    "blocked": "blocked",
    "dependency_wait": "blocked",
}


def goal_run_status(
    conn: sqlite3.Connection, task_id: str, expected_run_id: Optional[int] = None,
) -> Optional[str]:
    """Lifecycle status as seen by ONE run: terminal handoffs bind to that run,
    any other ownership loss is ``superseded`` — otherwise an old goal loop
    would read the successor's live ``running`` and mutate it."""
    task = _kb.get_task(conn, task_id)
    if task is None:
        return None
    if expected_run_id is not None:
        row = conn.execute(
            "SELECT outcome FROM task_runs WHERE id = ? AND task_id = ?",
            (int(expected_run_id), task_id),
        ).fetchone()
        outcome = str(row["outcome"]) if row and row["outcome"] is not None else None
        terminal_status = _RUN_OUTCOME_TERMINAL_STATUS.get(outcome or "")
        if terminal_status is not None:
            return terminal_status
        if outcome is not None or task.current_run_id != int(expected_run_id):
            return "superseded"
    if task.status in {"ready", "todo"}:
        event = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? "
            "ORDER BY id DESC LIMIT 1", (task_id,),
        ).fetchone()
        if event and event["kind"] == "changes_requested":
            return "changes_requested"
    return task.status


# Late-bound: every ``_kb`` / origin reference above runs at CALL time, and
# kanban_db re-imports this module's names at its own foot — the symmetric
# cycle is the established kanban_db_dispatch precedent, not an import loop.
from hermes_cli import kanban_db as _kb
