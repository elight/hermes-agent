"""Review-lane gates for the merged dispatch queue (t_b670a34c, D2/D3/D4).

Topic module of the ``kanban_db_dispatch`` package (same split pattern as
``spawnability`` / ``suppression``; imports nothing from ``hermes_cli`` at
import time — origin-resident helpers are late-bound inside the functions).

The merged ready+review queue (D1) asks these per review row BEFORE any
claim. Every refusal is parked, never dropped: the row keeps its status,
holds no spawn slot, and the reason lands on the card as an event so the
board explains itself.

D2 DEPENDENCY PARK — a review whose upstream has not shipped (a parent task
    not in a terminal status) reviews code that can still move. Park it with
    a reason naming the parent. PR open/closed state is not observable from
    the kernel (no GitHub client ships in the dispatcher), so the task status
    is the kernel-side record of "shipped"; a reopened parent is exactly the
    drift this gate catches.

D3 UNCHANGED-HEAD DEDUP — a re-review request whose head sha equals the head
    the last verdict (``changes_requested`` / ``review_approved``) acted on,
    with no new evidence event since, is the SAME artifact already reviewed.
    Spawning another reviewer on it burns a worker slot and re-fires the
    report fan-out. Head sha comes from the handoff payload (``request_review``
    promotes ``metadata["head_sha"]``) or the run metadata behind the event;
    nothing discoverable -> fail OPEN and log — parking on a guess would
    silently freeze legitimate re-reviews.

D4 PING-PONG ESCALATION — ``request_changes`` -> ``review_requested`` counted
    twice without a human touch means the reviewer and implementer are
    exchanging the same disagreement, not converging. A third auto-review
    joiner inherits a deadlock it cannot break: escalate once (one
    ``review_deadlock`` event, card reassigned to ``evan``) and stop
    auto-dispatching. A human event (``assigned`` / ``unblocked`` /
    ``promoted_manual`` / ``review_reopened``) resets the count — escalation
    routes the card to a person, it is not a life sentence.
"""

from __future__ import annotations

import re
from typing import Any, Optional

REVIEW_PARKED_EVENT = "review_parked"
REVIEW_DEADLOCK_EVENT = "review_deadlock"
REVIEW_DEADLOCK_ASSIGNEE = "evan"
PINGPONG_ESCALATION_ROUNDS = 2

_VERDICT_KINDS = ("changes_requested", "review_approved")
# Events the review-lane machinery itself produces between a verdict and a
# re-review. They carry no new information, so they never count as evidence.
_NON_EVIDENCE_KINDS = frozenset({"review_requested", REVIEW_PARKED_EVENT})
# Human touches that re-arm the lane: the ping-pong count restarts after any
# of them (D4 docstring).
_HUMAN_INTERVENTION_KINDS = frozenset(
    {"assigned", "unblocked", "promoted_manual", "review_reopened"}
)

# Head-sha provenance keys, in trust order. A handoff that declares its head
# is the contract; the run metadata is what today's workers actually write.
_HEAD_SHA_KEYS = ("head_sha", "head", "commit_sha", "sha", "commit")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")

# Fail-open D3 log dedupe (per process): a card with no declared sha must
# not add a debug line every tick.
_fail_open_logged: set = set()


def _pick_sha(mapping: Any) -> Optional[str]:
    if not isinstance(mapping, dict):
        return None
    for key in _HEAD_SHA_KEYS:
        value = mapping.get(key)
        if isinstance(value, str) and _SHA_RE.match(value.strip()):
            return value.strip().lower()
    return None


def _event_head_sha(conn, event) -> Optional[str]:
    """Best-effort head sha of a ``review_requested`` event: handoff payload
    first, then the ``task_runs`` metadata the event points at."""
    from hermes_cli import kanban_db as _kb

    sha = _pick_sha(_kb._json_dict(_kb._row_get(event, "payload")))
    if sha is not None:
        return sha
    run_id = _kb._row_get(event, "run_id")
    if run_id is None:
        return None
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE id = ?", (run_id,)
    ).fetchone()
    return _pick_sha(_kb._json_dict(row["metadata"])) if row is not None else None


def _request_after(conn, task_id: str, after_id: int, before_id: Optional[int] = None):
    row = conn.execute(
        "SELECT id, kind, payload, run_id FROM task_events "
        "WHERE task_id = ? AND kind = 'review_requested' AND id > ? "
        "AND (? = 0 OR id < ?) ORDER BY id DESC LIMIT 1",
        (task_id, after_id, 0 if before_id is None else 1, before_id or 0),
    ).fetchone()
    return row


def _head_unchanged_since_verdict(conn, task_id: str) -> Optional[str]:
    """Return the repeated head sha when the pending review carries the same
    head the last verdict acted on and no evidence event arrived since;
    ``None`` -> dispatch (including every fail-open leg)."""
    verdict = conn.execute(
        "SELECT id FROM task_events WHERE task_id = ? AND kind IN "
        "('changes_requested', 'review_approved') ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if verdict is None:
        return None  # first review of the card: nothing to dedup against
    current = _request_after(conn, task_id, verdict["id"])
    previous = _request_after(conn, task_id, 0, before_id=verdict["id"])
    if current is None or previous is None:
        return None
    head_now = _event_head_sha(conn, current)
    head_then = _event_head_sha(conn, previous)
    if head_now is None or head_then is None:
        from hermes_cli import kanban_db as _kb

        if task_id not in _fail_open_logged:
            _fail_open_logged.add(task_id)
            _kb._log.debug(
                "kanban review gate (D3): no head sha discoverable for %s — "
                "dispatching fail-open", task_id,
            )
        return None
    # Accept short/full sha spellings of the same commit in either direction.
    if not (head_now.startswith(head_then) or head_then.startswith(head_now)):
        return None
    following = conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? AND id > ?",
        (task_id, verdict["id"]),
    ).fetchall()
    if any(row["kind"] not in _NON_EVIDENCE_KINDS for row in following):
        return None  # a comment, attachment, or claim after the verdict is new input
    return head_now


def _round_trips(conn, task_id: str) -> tuple:
    """``(round_trips, escalated)``. The FIRST review request of a card is
    ordinary work, not a round trip: a round trip is a ``review_requested``
    that re-opens review AFTER a ``changes_requested`` verdict already exists
    — i.e. the reviewer asked for rework and the implementer handed the same
    fight back. Any human touch resets the count (D4 docstring)."""
    rows = conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()
    trips = 0
    # ``awaiting_re_request`` can only be armed by a changes_requested, so a
    # counted trip is by construction a re-request made AFTER a verdict — the
    # card's FIRST review_requested never counts.
    awaiting_re_request = False
    escalated = False
    for row in rows:
        kind = row["kind"]
        if kind in _HUMAN_INTERVENTION_KINDS:
            trips = 0
            awaiting_re_request = False
            escalated = False
        elif kind == "changes_requested":
            awaiting_re_request = True
        elif kind == REVIEW_DEADLOCK_EVENT:
            escalated = True
        elif kind == "review_requested" and awaiting_re_request:
            trips += 1
            awaiting_re_request = False
    return trips, escalated


def _park_event(conn, task_id: str, payload: dict) -> None:
    """One-shot park event (t_14777936 discipline: the refusal repeats every
    tick, the event must not — re-append only when the latest event is not an
    identical park)."""
    from hermes_cli import kanban_db as _kb

    with _kb.write_txn(conn):
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,),
        ).fetchone()
        if (last is None or last["kind"] != REVIEW_PARKED_EVENT
                or last["payload"] != _kb._json_or_null(payload)):
            _kb._append_event(conn, task_id, REVIEW_PARKED_EVENT, payload)


def _escalate_review_deadlock(conn, task_id: str, trips: int) -> None:
    """One event + one reassignment to the human seat, inside a single write
    txn. A live claim (rowcount 0) must not swallow the signal: the gate stops
    auto-dispatch either way, and the event is what the board reads."""
    from hermes_cli import kanban_db as _kb

    payload = {
        "reason": (
            f"review ping-pong: {trips} request_changes -> review_requested "
            "round trips without a human touch"
        ),
        "round_trips": trips,
        "reassigned_to": REVIEW_DEADLOCK_ASSIGNEE,
    }
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET assignee = ? "
            "WHERE id = ? AND status = 'review' AND claim_lock IS NULL",
            (REVIEW_DEADLOCK_ASSIGNEE, task_id),
        )
        _kb._append_event(conn, task_id, REVIEW_DEADLOCK_EVENT, payload)


def run_review_lane_gates(conn, task_id: str, result, *, dry_run: bool,
                          skip_pingpong: bool = False) -> bool:
    """Per-row review-lane policy, BEFORE any claim (t_b670a34c D2/D3/D4).

    Returns True when the row must NOT spawn this tick. A refusal never
    consumes the shared spawn budget (the caller simply continues to the next
    queue row) and never changes the task status: parked, not dropped.

    ``skip_pingpong`` stands D4 down for this call (t_1f2a243c: in fan-out
    mode the review auditor's 3-strikes ladder — 3 no-go rounds → block +
    page Evan — is the escalation of record, and D4's 2-trip reassign would
    preempt it a round early). D2/D3 stay on: they gate the artifact, not the
    escalation. Default False keeps single-reviewer behaviour unchanged.

    Reported in ``DispatchResult.escalated_review_deadlocks`` /
    ``parked_review_rows`` and written as task events unless ``dry_run`` (a
    dry tick reports intent only)."""
    from hermes_cli import kanban_db as _kb

    # D4 first: a deadlock is terminal, its park reason must not be masked
    # by a dependency or head park.
    trips, escalated = _round_trips(conn, task_id)
    if not skip_pingpong and trips >= PINGPONG_ESCALATION_ROUNDS:
        if not escalated:
            result.escalated_review_deadlocks.append(task_id)
            if not dry_run:
                _escalate_review_deadlock(conn, task_id, trips)
        return True

    # D2: name the FIRST unshipped parent; kernel status is the record of
    # shipping (see module docstring for why PR state is not consulted).
    blockers = _kb.unsatisfied_parents(conn, task_id)
    if blockers:
        parent_id, parent_status = blockers[0]
        reason = f"upstream unshipped: {parent_id} (status {parent_status})"
        result.parked_review_rows.append((task_id, reason))
        if not dry_run:
            _park_event(conn, task_id, {"reason": reason, "parent": parent_id})
        return True

    # D3: same head as the last verdict, no new evidence -> same artifact.
    head = _head_unchanged_since_verdict(conn, task_id)
    if head is not None:
        reason = "head unchanged since verdict"
        result.parked_review_rows.append((task_id, f"{reason}: {head}"))
        if not dry_run:
            _park_event(conn, task_id, {"reason": reason, "head": head})
        return True

    return False
