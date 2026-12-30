"""Respawn-guard failure-state release (card t_517e3b60).

Moved out of ``kanban_db/__init__.py`` per the health ratchet's FILE_LINES
remedy (that facade is over its line cap and may only shrink; new behaviour
must not land in a facade). There is no re-export here: the facade has no
line budget left, so consumers — ``hermes_cli.kanban.py``'s ``clear-failure``
verb and the guard tests — import this module directly. Package internals are
imported lazily inside the body (house convention for topic modules; see
``deletions.py``).
"""

from __future__ import annotations

import sqlite3


def clear_failure_state(conn: sqlite3.Connection, task_id: str) -> bool:
    """Clear a task's respawn-guard evidence: ``last_failure_error`` and
    ``consecutive_failures`` — without touching its status.

    A stale failure stamp (e.g. a restart artifact once mislabeled ``blocker_auth``)
    holds a *ready* card back via ``check_respawn_guard`` even though the card was
    never blocked, and :func:`unblock_task` only accepts ``blocked``/``scheduled``
    rows — until now the only escape was DB surgery (t_517e3b60). The auth stamp
    additionally self-expires via the respawn guard's TTL; this verb is the
    deliberate, audited shortcut. Logged as a ``failure_cleared`` event.
    """
    from hermes_cli.kanban_db import _append_event, write_txn

    with write_txn(conn):
        cur = conn.execute(
            "UPDATE tasks SET consecutive_failures = 0, last_failure_error = NULL "
            "WHERE id = ?",
            (task_id,),
        )
        if cur.rowcount != 1:
            return False
        _append_event(conn, task_id, "failure_cleared", None)
        return True
