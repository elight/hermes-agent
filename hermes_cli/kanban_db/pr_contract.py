"""Operator-side completion-contract rewrite (card t_36018e10).

Lives in a topic module because ``kanban_db/__init__.py`` sits at its
FILE_LINES cap and may only shrink; the facade is untouched and the CLI
``edit`` handler late-imports this module. Package internals (``_append_event``)
are late-bound inside the body, mirroring ``deployer_seat.py``.
"""

from __future__ import annotations

import sqlite3


def set_completion_contract(conn: sqlite3.Connection, task_id: str, value: str) -> bool:
    """Rebind a task's ``completion_contract`` to a validated spelling.

    The URL arm of PR acceptance needs the repository-required check set, and
    the rules API that reports it is a Pro feature on GitHub Free-plan private
    repos — a fully shipped card there can deadlock on the rules read. This is
    the operator escape hatch: re-spell the bound contract (``pr-merged``
    completes on mergedAt alone; ``local-only`` drops the GitHub gate).
    ``validate_contract`` runs before any write: a malformed spelling is
    refused as ValueError and the row keeps its old contract. Only reachable
    from an owner shell — the whole ``edit`` action is fenced from delegated
    children and worker lineages. Returns False for an unknown task id; an
    equal rewrite is a no-op success.
    """
    from hermes_cli.kanban_db_connect import write_txn
    from hermes_cli.kanban_pr_acceptance import validate_contract

    contract = validate_contract(value)
    with write_txn(conn):
        row = conn.execute(
            "SELECT completion_contract FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if row is None:
            return False
        previous = row["completion_contract"]
        if previous != contract:
            conn.execute("UPDATE tasks SET completion_contract=? WHERE id=?",
                         (contract, task_id))
            from hermes_cli import kanban_db as kb  # late-bound: facade owns the event writer
            kb._append_event(conn, task_id, "edited", {
                "fields": ["completion_contract"], "from": previous, "to": contract,
            })
    return True
