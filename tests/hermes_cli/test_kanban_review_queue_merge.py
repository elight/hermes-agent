"""Merged dispatch queue + review-lane gates (t_b670a34c, deltas D1-D4).

The defect: the ready loop consumed the whole shared spawn budget before the
review lane was ever considered, so a p8000 review queued behind p0 ready
cards starved anyway — each lane's ``ORDER BY priority DESC, created_at ASC``
never saw the other lane, and the one-slot reservation only papered over the
gap for a *spawnable, unguarded* review.

D1 merges both lanes into ONE ``(priority DESC, created_at ASC)`` queue fed
by a single budget loop. D2 parks a review whose parent task has not shipped
(naming the parent in the parked event) without holding the budget. D3 parks
a re-review whose head sha is identical to the one the last verdict rejected,
until new evidence lands. D4 escalates a request_changes/review_requested
ping-pong at two round-trips: one ``review_deadlock`` event, reassign to
``evan``, no more auto-dispatch.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

HEAD_A = "a" * 40
HEAD_B = "b" * 40


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def review_lane_on(monkeypatch):
    """Opt in to review dispatch (per-home flag) and pin the memory probe so
    the host's live RAM can never decide how many spawns a tick may grant."""
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {"kanban": {"review_dispatch": True}})
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda *a, **k: "unknown")


def _capture_spawn(spawns):
    def fake_spawn(task, workspace, **kw):
        spawns.append(task.id)
        return 42

    return fake_spawn


def _events(conn, task_id):
    return conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
        (task_id,),
    ).fetchall()


def _set_status(conn, task_id, status):
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))


def _request_review(conn, task_id, *, sha=None, reviewer="reviewer"):
    """Implementer handoff: running/ready -> review, ``reviewer`` seat claimable."""
    metadata = {"head_sha": sha} if sha is not None else None
    assert kb.request_review(
        conn, task_id, summary="handoff", metadata=metadata,
        reviewer=reviewer, force=True,
    )


def _kick_back(conn, task_id, reason="rework requested"):
    """Reviewer verdict: claim from the review lane, then request changes."""
    claim = kb.claim_review_task(conn, task_id)
    assert claim is not None
    ok, err = kb.request_changes(conn, task_id, reason=reason, expected_run_id=claim.current_run_id)
    assert ok, err


# --- D1: one queue, one budget ---------------------------------------------

def test_high_priority_review_spawns_first_under_one_slot(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Acceptance 1: p0 ready + p8000 review, budget 1 -> the review spawns."""
    spawns = []
    with kbc.connect() as conn:
        ready_id = kb.create_task(conn, title="p0 ready", assignee="alice")
        review_id = kb.create_task(
            conn, title="p8000 review", assignee="reviewer", priority=8000
        )
        _set_status(conn, review_id, "review")

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

    assert [tid for tid, _, _ in res.spawned] == [review_id]
    assert spawns == [review_id]
    assert ready_id  # parked for the next tick; NOT dropped


def test_merged_queue_still_respects_created_at_within_priority(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Equal priority orders by age across lanes — the sort key is the
    documented ``(priority DESC, created_at ASC)``, not a lane bias. The
    review is stamped one second younger so the assertion tests created_at
    order itself (the clock is second-granular; exact ties keep ready first)."""
    spawns = []
    with kbc.connect() as conn:
        first = kb.create_task(conn, title="ready first", assignee="alice")
        second = kb.create_task(conn, title="review second", assignee="reviewer")
        conn.execute(
            "UPDATE tasks SET created_at = created_at + 1 WHERE id = ?", (second,)
        )
        _set_status(conn, second, "review")

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

    assert [tid for tid, _, _ in res.spawned] == [first]


# --- D2: dependency park -----------------------------------------------------

def test_unshipped_parent_parks_review_and_next_row_spawns(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Acceptance 2: review under a parent that has not shipped -> parked
    event naming the parent; the parked row holds no budget, so the next
    queue row gets the single slot."""
    spawns = []
    with kbc.connect() as conn:
        # A blocked parent is the kernel-side record of "upstream has not
        # shipped": non-terminal, and not itself a lane row the reclaim phase
        # would touch.
        parent = kb.create_task(
            conn, title="parent", assignee="alice", initial_status="blocked"
        )
        review_id = kb.create_task(
            conn, title="child under review", assignee="reviewer",
            priority=8000, parents=[parent],
        )
        _set_status(conn, review_id, "review")
        ready_id = kb.create_task(conn, title="p0 ready", assignee="bob")

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

        parked_events = [
            e for e in _events(conn, review_id) if e["kind"] == "review_parked"
        ]
        row_status = conn.execute(
            "SELECT status, assignee FROM tasks WHERE id = ?", (review_id,)
        ).fetchone()
        parked_rows = list(res.parked_review_rows)

    # The parked review held no budget: the next queue row got the slot.
    assert [tid for tid, _, _ in res.spawned] == [ready_id]
    assert spawns == [ready_id]
    assert parked_events, "expected a review_parked event on the child"
    assert "upstream unshipped" in parked_events[-1]["payload"]
    assert parent in parked_events[-1]["payload"]
    assert any(tid == review_id for tid, _ in parked_rows)
    # Parked, not demoted: the card waits in review for the parent to ship.
    assert row_status["status"] == "review"


def test_done_parent_releases_the_review(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Control for D2: parent done (archived/done release the child) -> no
    park, the review spawns normally."""
    spawns = []
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        _set_status(conn, parent, "done")
        review_id = kb.create_task(
            conn, title="child under review", assignee="reviewer",
            priority=8000, parents=[parent],
        )
        _set_status(conn, review_id, "review")

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

        parked = [e for e in _events(conn, review_id) if e["kind"] == "review_parked"]

    assert [tid for tid, _, _ in res.spawned] == [review_id]
    assert parked == []


# --- D3: unchanged-head dedup -------------------------------------------------

def _seed_one_round_trip(conn, *, first_sha, second_sha):
    """Handoff -> verdict -> re-handoff (exactly one ping-pong round trip)."""
    tid = kb.create_task(conn, title="impl", assignee="alice")
    _request_review(conn, tid, sha=first_sha)
    _kick_back(conn, tid)
    _request_review(conn, tid, sha=second_sha)
    return tid


def test_identical_head_second_review_is_parked(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Acceptance 3: identical head sha twice with no new evidence since the
    verdict -> second review spawn refused, parked event."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_one_round_trip(conn, first_sha=HEAD_A, second_sha=HEAD_A)

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

        parked = [
            e for e in _events(conn, tid) if e["kind"] == "review_parked"
        ]

    assert spawns == []
    assert [tid for tid, _, _ in res.spawned] == []
    assert parked, "expected a review_parked event for the unchanged head"
    assert "head unchanged since verdict" in parked[-1]["payload"]
    assert HEAD_A in parked[-1]["payload"]


def test_new_head_second_review_spawns(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Control for D3: a different head sha after the verdict dispatches."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_one_round_trip(conn, first_sha=HEAD_A, second_sha=HEAD_B)

        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)

    assert spawns == [tid]


def test_missing_head_sha_fails_open(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Control for D3: no discoverable sha anywhere -> dispatch normally
    (never park on a guess)."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_one_round_trip(conn, first_sha=None, second_sha=None)

        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)

    assert spawns == [tid]


def test_new_evidence_releases_an_identical_head(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """D3 releases on new evidence: after the park, a worker comment lands
    (evidence after the verdict) -> the next tick dispatches the review."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_one_round_trip(conn, first_sha=HEAD_A, second_sha=HEAD_A)
        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)
        assert spawns == []

        kb.add_comment(conn, tid, author="alice", body="pushed a fixup, re-requesting")
        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)

    assert spawns == [tid]


# --- D4: ping-pong escalation --------------------------------------------------

def _seed_two_round_trips(conn):
    """Two full request_changes -> review_requested round trips, card back in
    review awaiting its third review dispatch."""
    tid = kb.create_task(conn, title="ping pong", assignee="alice")
    _request_review(conn, tid)
    _kick_back(conn, tid)
    _request_review(conn, tid)
    _kick_back(conn, tid, reason="still broken")
    _request_review(conn, tid)
    return tid


def test_two_round_trips_escalate_to_evan(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Acceptance 4: at two round trips the third review dispatch is refused,
    a review_deadlock event lands once, and the card belongs to evan."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_two_round_trips(conn)

        res1 = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )
        # A second tick must not spam events or re-escalate.
        res2 = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1
        )

        deadlock = [e for e in _events(conn, tid) if e["kind"] == "review_deadlock"]
        row = conn.execute(
            "SELECT assignee, status FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        escalated = list(res1.escalated_review_deadlocks)

    assert spawns == []
    assert [tid for tid, _, _ in res1.spawned] == []
    assert escalated == [tid]
    assert deadlock, "expected a review_deadlock event"
    assert row["assignee"] == "evan"
    assert row["status"] == "review"
    # Idempotent escalation: exactly one event, second tick reports nothing new.
    assert len(deadlock) == 1
    assert res2.escalated_review_deadlocks == []


def test_one_round_trip_does_not_escalate(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """Control for D4: one round trip is normal rework, not a deadlock."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_one_round_trip(conn, first_sha=None, second_sha=None)

        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)

        deadlock = [e for e in _events(conn, tid) if e["kind"] == "review_deadlock"]

    assert spawns == [tid]
    assert deadlock == []


def test_human_reassignment_reopens_the_review_lane(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """D4 escape hatch: evan (or anyone) reassigning the card is an
    intervention — the ping-pong count resets and the lane resumes."""
    spawns = []
    with kbc.connect() as conn:
        tid = _seed_two_round_trips(conn)
        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)
        assert spawns == []

        assert kb.assign_task(conn, tid, "reviewer")
        kbd.dispatch_once(conn, spawn_fn=_capture_spawn(spawns), max_in_progress=1)

    assert spawns == [tid]


def test_dry_run_gates_report_intent_without_writes(
    kanban_home, all_assignees_spawnable, review_lane_on
):
    """A dry tick must surface the escalation verdict (operators see what the
    next real tick would do) while touching nothing: no event, no reassign."""
    with kbc.connect() as conn:
        tid = _seed_two_round_trips(conn)

        res = kbd.dispatch_once(
            conn, spawn_fn=_capture_spawn([]), max_in_progress=1, dry_run=True
        )

        events = [e["kind"] for e in _events(conn, tid)]
        row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (tid,)).fetchone()

    assert res.escalated_review_deadlocks == [tid]  # intent reported
    assert "review_deadlock" not in events           # nothing written
    assert row["assignee"] == "reviewer"
