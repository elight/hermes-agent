"""link/unlink dependency-wait events and recompute_ready triggers (split of
tests/hermes_cli/test_kanban_db.py, t_cf477acc)."""

from __future__ import annotations


import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def test_link_tasks_emits_dependency_wait_when_demoting_ready_child(kanban_home):
    """Linking an unfinished parent under a ready child must not be silent.

    The demotion to todo is correct (the ready -> running claim re-checks
    parents), but it used to leave no event: the board showed the card flip
    to todo with no explanation until someone mined claim_rejected events.
    """
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="blocked parent")
        child = kb.create_task(conn, title="support card")
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        conn.commit()

        gated = kb.link_tasks(conn, parent, child)

        assert gated is True, "link_tasks must report the demotion it caused"
        assert kb.get_task(conn, child).status == "todo"
        events = kb.list_events(conn, child)
        wait = [e for e in events if e.kind == "dependency_wait"]
        assert wait, "the demotion must be recorded as a dependency_wait event"
        payload = wait[-1].payload
        assert payload["reason"] == "parent_not_done"
        assert payload["demoted"] is True
        assert payload["parent"] == parent


def test_link_tasks_rejects_unowned_running_child_without_recording_edge(kanban_home):
    """Regression for #113374: an unowned dependency cannot gate an active run."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="unfinished parent")
        child = kb.create_task(conn, title="claimed child")
        assert kb.claim_task(conn, child, claimer="worker") is not None

        with pytest.raises(ValueError, match="child is already running"):
            kb.link_tasks(conn, parent, child)

        assert kb.parent_ids(conn, child) == []
        assert "linked" not in [event.kind for event in kb.list_events(conn, child)]


def test_link_tasks_no_dependency_wait_when_parent_done(kanban_home):
    """A done parent demotes nothing and reports no gate."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="done parent")
        kb.add_comment(conn, parent, "worker", "deliverable: none")  # link-gate fixture ships nothing
        kb.complete_task(conn, parent, result="done")
        child = kb.create_task(conn, title="follower")

        gated = kb.link_tasks(conn, parent, child)

        assert gated is False
        assert kb.get_task(conn, child).status == "ready"
        kinds = [e.kind for e in kb.list_events(conn, child)]
        assert "dependency_wait" not in kinds


def test_create_task_with_open_parent_emits_dependency_wait(kanban_home):
    """create-with-parents is the incident path: a card parked in todo behind an
    unfinished parent must carry the same dependency_wait as a link-time gate."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="blocked parent")
        kb.block_task(conn, parent, reason="waiting on files")

        child = kb.create_task(conn, title="support card", parents=(parent,))

        assert kb.get_task(conn, child).status == "todo"
        wait = [e for e in kb.list_events(conn, child) if e.kind == "dependency_wait"]
        assert wait, "parking behind an open parent must be recorded"
        assert wait[-1].payload["reason"] == "parent_not_done"
        assert wait[-1].payload["parent"] == parent


def test_link_tasks_archived_parent_is_terminal_no_gate(kanban_home):
    """archived is terminal for recompute_ready, so linking under an archived
    parent must not demote a ready child (it would only flap back to ready)."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="archived parent")
        kb.archive_task(conn, parent)
        child = kb.create_task(conn, title="child")
        assert kb.get_task(conn, child).status == "ready"

        gated = kb.link_tasks(conn, parent, child)

        assert gated is False
        assert kb.get_task(conn, child).status == "ready"
        assert "dependency_wait" not in [e.kind for e in kb.list_events(conn, child)]


def test_unlink_tasks_triggers_recompute_ready(kanban_home):
    """Regression test for issue #22459.

    Removing a dependency via unlink_tasks must immediately promote the child
    to ready when all remaining parents are done — same contract as
    complete_task and unblock_task.

    Before the fix, child stayed 'todo' indefinitely after unlink; only the
    next dispatcher tick or a manual 'hermes kanban recompute' would promote it.
    """
    with kbc.connect() as conn:
        # A is done.
        a = kb.create_task(conn, title="parent-done")
        kb.add_comment(conn, a, "worker", "deliverable: none")  # unlink regression fixture ships nothing
        kb.complete_task(conn, a, result="done")

        # C is running (not done) — blocks child B.
        c = kb.create_task(conn, title="parent-running")
        kb.claim_task(conn, c, claimer="worker:1")

        # B depends on both A (done) and C (running) → stays todo.
        b = kb.create_task(conn, title="child", parents=[a, c])
        assert kb.get_task(conn, b).status == "todo"

        # Remove the blocking dependency C → B.
        removed = kb.unlink_tasks(conn, c, b)
        assert removed is True

        # B's only remaining parent is A (done) → must be ready immediately.
        assert kb.get_task(conn, b).status == "ready", (
            "child should promote to ready immediately after unlink_tasks "
            "removes its last blocking dependency"
        )
