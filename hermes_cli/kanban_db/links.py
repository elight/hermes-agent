"""Dependency-link verbs for kanban tasks: link/unlink with the cycle guard,
the feature-tag enforcement inside ``link_tasks`` (card t_23b58d2f), and the
link-id readers.

Moved out of ``hermes_cli.kanban_db.__init__`` per the health ratchet's
FILE_LINES remedy (that module is over its line cap and may only shrink;
moved code keeps its caps). ``kanban_db`` re-imports every name here at its
foot, so ``kb.link_tasks`` / ``kb.parent_ids`` stay the canonical attribute
paths — including for monkeypatched tests and late-bound ``_kb`` references.
"""

from __future__ import annotations

import sqlite3
from typing import Optional


def link_tasks(
    conn: sqlite3.Connection,
    parent_id: str,
    child_id: str,
    *,
    expected_child_run_id: Optional[int] = None,
) -> bool:
    """Link ``parent_id -> child_id``. Returns True when the link gated a
    ``ready`` child back to ``todo`` (the new parent is not yet terminal), so
    callers can surface the demotion instead of a silent status flip.

    A running child cannot normally be gated retroactively, so reject the edge
    rather than record a dependency that did not constrain the active run. The
    owning worker may link its own active run for a subsequent dependency-block
    handoff by supplying its trusted ``expected_child_run_id``.

    The feature tag is enforced here too (card t_23b58d2f): a link must not
    assemble the parent set ``create_task`` refuses. Over the child's parents
    INCLUDING the new one, ``resolve_feature`` rejects parents that disagree on
    feature (naming both tags), and an untagged child inherits the tag its
    parents agree on — an existing tag is never renamed. Both checks run before
    the edge is written, inside the same write txn: a refusal leaves no
    half-linked graph and no inherited tag.
    """
    if parent_id == child_id:
        raise ValueError("a task cannot depend on itself")
    from hermes_cli.kanban_db_graph import resolve_feature, set_feature_if_absent

    gated = False
    with _kb.write_txn(conn):
        missing = _kb._missing_task_ids(conn, [parent_id, child_id])
        if missing:
            raise ValueError(f"unknown task(s): {', '.join(missing)}")
        child = conn.execute(
            "SELECT status, current_run_id, feature FROM tasks WHERE id = ?", (child_id,),
        ).fetchone()
        if child["status"] == "running" and (
            expected_child_run_id is None
            or child["current_run_id"] != expected_child_run_id
        ):
            raise ValueError(f"cannot link {parent_id} -> {child_id}: child is already running")
        if _would_cycle(conn, parent_id, child_id):
            raise ValueError(f"linking {parent_id} -> {child_id} would create a cycle")
        parents_after = parent_ids(conn, child_id)
        if parent_id not in parents_after:
            parents_after.append(parent_id)
        # Raises before any write in this txn when the new edge would leave the
        # child under parents that disagree on feature (create's rule, link's
        # copy). The child's own tag rides along as the explicit feature.
        inherited = resolve_feature(conn, tuple(parents_after), child["feature"])
        _kb._link(conn, parent_id, child_id)
        # If child was ready but parent is not yet terminal, demote child to todo
        # (archived counts as terminal, matching _parents_satisfied/recompute_ready).
        if _kb._task_status(conn, parent_id) not in ("done", "archived"):
            cur = conn.execute(
                "UPDATE tasks SET status = 'todo' WHERE id = ? AND status = 'ready'",
                (child_id,),
            )
            gated = cur.rowcount == 1
            if gated:
                _kb._append_event(
                    conn,
                    child_id,
                    "dependency_wait",
                    {"reason": "parent_not_done", "demoted": True, "parent": parent_id},
                )
        linked_payload: dict = {"parent": parent_id, "child": child_id}
        if set_feature_if_absent(conn, child_id, inherited):
            linked_payload["feature_inherited"] = inherited
        _kb._append_event(conn, child_id, "linked", linked_payload)
        _kb._inherit_notify_subs(conn, child_id, (parent_id,))
    return gated


def _would_cycle(conn: sqlite3.Connection, parent_id: str, child_id: str) -> bool:
    """True iff ``parent_id`` is already a descendant of ``child_id``."""
    seen = set()
    stack = [child_id]
    while stack:
        node = stack.pop()
        if node == parent_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        rows = conn.execute(
            "SELECT child_id FROM task_links WHERE parent_id = ?", (node,)
        ).fetchall()
        stack.extend(r["child_id"] for r in rows)
    return False


def unlink_tasks(conn: sqlite3.Connection, parent_id: str, child_id: str) -> bool:
    with _kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM task_links WHERE parent_id = ? AND child_id = ?", (parent_id, child_id),
        )
        removed = cur.rowcount > 0
        if removed:
            _kb._append_event(conn, child_id, "unlinked", {"parent": parent_id, "child": child_id})
    if removed:
        # Re-gate the child now (as complete_task/unblock_task do) instead of
        # leaving it in todo until the next tick.
        _kb.recompute_ready(conn)
    return removed


def _linked_ids(conn: sqlite3.Connection, want: str, where: str, task_id: str) -> list[str]:
    rows = conn.execute(
        f"SELECT {want} FROM task_links WHERE {where} = ? ORDER BY {want}", (task_id,)
    ).fetchall()
    return [r[want] for r in rows]


# Dependency edge removed — re-evaluate promotion eligibility for the child immediately. Matches the
# contract of complete_task and unblock_task; without this the child stays stuck in todo until the next
# dispatcher tick or a manual `hermes kanban recompute` (issue #22459).
def parent_ids(conn: sqlite3.Connection, task_id: str) -> list[str]:
    return _linked_ids(conn, "parent_id", "child_id", task_id)


def child_ids(conn: sqlite3.Connection, task_id: str) -> list[str]:
    return _linked_ids(conn, "child_id", "parent_id", task_id)


# Late-bound: every ``_kb`` reference above runs at CALL time, and kanban_db
# re-imports this module's names at its own foot — the symmetric cycle is the
# established kanban_db_dispatch precedent, not an import loop.
from hermes_cli import kanban_db as _kb
