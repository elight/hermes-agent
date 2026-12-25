"""Live-claim fence helpers for kanban completions.

Moved verbatim out of ``kanban_db/__init__.py`` per the health ratchet's
FILE_LINES remedy (that module is over its line cap and may only shrink;
moved code keeps its caps). ``hermes_cli.kanban_db`` re-exports all three
names — ``kb.LiveClaimError`` is what tools/kanban_tools.py catches.
"""

from __future__ import annotations

import sqlite3


def _prefence_live_claim(conn: sqlite3.Connection, task_id: str) -> bool:
    """Cheap pre-read of the live-claim fence; the authoritative check re-runs
    inside each write txn. Ownership outranks deliverable evidence ordering."""
    row = conn.execute("SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return bool(row and _claim_is_live(row))


class LiveClaimError(ValueError):
    """``complete_task`` refused: the task is ``running`` under a live claim and
    the caller neither owns its run (``expected_run_id``) nor passed ``force``.
    Completing anyway would close the worker's run row underneath a process
    that is still executing. A ``ValueError`` so tool error handlers treat it
    as recoverable."""

    def __init__(self, task_id: str):
        super().__init__(
            f"{task_id} is running under a live worker claim; pass expected_run_id "
            "(worker ownership) or force=True (explicit operator override) instead "
            "of closing the live run"
        )


def _claim_is_live(trow) -> bool:
    """True when a ``running`` task's claim still protects a run: the worker process
    it spawned exists (PID + start-time fingerprint). A claim whose worker is gone,
    or a library/CLI claim that never spawned one, has no run to protect. TTL expiry
    is deliberately not consulted: ``reclaim_stale_tasks`` extends, not reclaims, the
    claim of a live worker, so the process is the liveness authority here too."""
    from hermes_cli.kanban_db_dispatch import _worker_alive
    return bool(
        trow["status"] == "running"
        and trow["claim_lock"] is not None
        and trow["worker_pid"]
        and _worker_alive(trow["worker_pid"], trow["worker_started_at"])
    )
