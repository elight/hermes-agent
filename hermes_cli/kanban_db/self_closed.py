"""Self-closed-block authority: a worker can finish the card its own block parked.

Lifted out of ``hermes_cli/kanban_db/__init__.py`` (incident t_6a1b47ea).
``block_task`` ends the caller's run inside the same call, so a worker that
blocked its card has no open run left — yet it is the only session that knows
why the card is parked, whether that decision still stands, and whether the
stored reason went stale. This module owns the whole predicate; the facade
functions only ride it.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

# The CAS tail ``complete_task`` appends instead of ``current_run_id = ?``
# when the caller owns its own block: no successor may have claimed since
# (``current_run_id`` still NULL) and this run is still the card's latest.
CLOSE_CAS_CLAUSE = (
    " AND current_run_id IS NULL AND status = 'blocked'"
    " AND (SELECT MAX(id) FROM task_runs WHERE task_id = tasks.id) = ?"
)


def owns_self_closed_block(
    conn: sqlite3.Connection, task_id: str, expected_run_id: Optional[int],
) -> bool:
    """True when *expected_run_id* is this card's own block, run and all.

    The predicate admits exactly the session whose run produced the block:
    card ``blocked``, no current run, and the LATEST run is the caller's with
    outcome ``blocked`` (the worker's own verb). A failure-breaker park leaves
    outcome ``crashed``/``spawn_failed`` and stays refused (the dead worker
    cannot speak after death), and any successor dispatch (human unblock +
    re-claim) repopulates ``current_run_id`` or moves ``MAX(id)`` — a
    superseded worker stays refused too. Incident t_6a1b47ea: without this,
    a decided card could only be parked, and ``kanban_complete`` answered the
    worker with the PREVIOUS attempt's crash receipt instead of its actual
    state.
    """
    if expected_run_id is None:
        return False
    return conn.execute(
        """SELECT 1 FROM tasks
            WHERE id = ?
              AND status = 'blocked'
              AND current_run_id IS NULL
              AND (SELECT MAX(id) FROM task_runs WHERE task_id = tasks.id) = ?
              AND (SELECT outcome FROM task_runs
                    WHERE id = ? AND task_runs.task_id = tasks.id) = 'blocked'""",
        (task_id, int(expected_run_id), int(expected_run_id)),
    ).fetchone() is not None


def amend_blocked_reason(
    conn: sqlite3.Connection, cur_row: Any, task_id: str, *,
    reason: Optional[str], kind: Optional[str], expected_run_id: Optional[int],
) -> bool:
    """Correct the stored reason on a card the caller's own run blocked.

    The ONE already-blocked card ``block_task`` may act on again is the one
    the caller's run blocked (see :func:`owns_self_closed_block`): the same
    ``reason`` channel amends the stored reason in place — one corrected
    ``blocked`` audit event with ``amended: true``, never a re-type, status
    flap, or ``block_recurrences`` bump (the #117363 classify-in-place
    invariant stays). A worker that blocked a card ended its run doing it, so
    without this the wrong reason it wrote is permanent for the only party
    that knows it is wrong. A re-type is still refused by the caller.
    """
    from hermes_cli.kanban_db import _append_event, _row_get

    if (
        reason is not None
        and expected_run_id is not None
        and (kind is None or _row_get(cur_row, "block_kind") == kind)
        and owns_self_closed_block(conn, task_id, expected_run_id)
    ):
        _append_event(conn, task_id, "blocked", {
            "kind": _row_get(cur_row, "block_kind"),
            "reason": reason,
            "amended": True,
        }, run_id=int(expected_run_id))
        return True
    return False
