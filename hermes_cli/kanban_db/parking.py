"""Block/schedule parking transitions for kanban task rows (§3(a) fence lives here).

Moved out of ``kanban_db/__init__.py`` per the health ratchet's FILE_LINES remedy
(that module is over its line cap and may only shrink; moved code keeps its caps).
``hermes_cli.kanban_db`` re-exports ``block_task``, ``schedule_task`` and the fence
error, imported last so ``LiveClaimError`` — this module's fence base — exists.

Shared helpers (``write_txn``, ``_append_event``, ``_claim_is_live``, ...) are
resolved through the parent module at CALL time, not snapshot-imported: tests
monkeypatch those internals on ``hermes_cli.kanban_db`` and the fence must honour
the patch (same lazy pattern as ``hermes_cli.kanban_terminal_reap``).
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from hermes_cli.kanban_db import LiveClaimError


class BlockLiveClaimError(LiveClaimError):
    """``block_task``/``schedule_task`` refused: the task is ``running`` under a
    live claim and the caller neither owns its run (``expected_run_id``) nor
    passed ``force``. Parking anyway would close the worker's run row with a
    healthy-class outcome and blind every ``running``-only detection lane — the
    2026-12-04 cluster's unauthenticated door (kernel path map H1/H3).
    Subclasses ``LiveClaimError`` so handlers that catch the completion fence
    catch this one too."""

    def __init__(self, task_id: str, *, verb: str = "block") -> None:
        self.task_id = task_id
        ValueError.__init__(self, (
            f"{task_id} is running under a live worker claim; pass expected_run_id "
            "(worker ownership) or force=True (explicit operator override) instead of "
            f"{verb}ing the live run's card"
        ))


def _ownership_stamp(expected_run_id: Optional[int], current_run_id) -> dict:
    """Provenance stamped onto every accepted park payload (§3(a), t_a6219277):
    which run the caller claimed, and whether that matches the card's current
    run. ``matched`` = the author of the live run parked its own card; ``none``
    = unattributed (claim-less operator/library write); ``mismatched`` = a
    ``force`` override that named a foreign run — the only way a mismatch can
    land at all, since a non-forced mismatch fails the run-guard CAS. The
    orphan-detector lane must trust these stamps, never text forensics."""
    if expected_run_id is None:
        return {"owner_run_id": None, "ownership": "none"}
    claimed = int(expected_run_id)
    matched = current_run_id is not None and claimed == int(current_run_id)
    return {"owner_run_id": claimed, "ownership": "matched" if matched else "mismatched"}


def _route_block(
    kind: Optional[str], reason: Optional[str], source_status: str, *,
    prev_kind: Optional[str], prev_recurrences: int,
) -> tuple[str, str, str, tuple, dict]:
    """``(new_status, event_kind, set_sql, params, payload)`` for :func:`block_task`.

    ``dependency`` never enters the human ``blocked`` bucket: it waits in
    ``todo`` for ``recompute_ready``, so a cron never sees a dependency-wait
    as something to "unblock". Callers that pass ``dependency`` with no
    incomplete parent are re-kinded to ``needs_input`` before this runs
    (see :func:`block_task`). Every other kind counts unblock-loop
    recurrences: block_task only fires from running/ready (AFTER an unblock
    returned the task to the pool), so a stored ``block_kind`` equal to the
    incoming one means blocked -> unblocked -> re-block for the same cause
    (un-typed None compares equal to a prior un-typed block). At
    ``BLOCK_RECURRENCE_LIMIT`` the task routes to ``triage`` for a human.
    """
    from hermes_cli import kanban_db as kb

    payload = {"reason": reason, "kind": kind, "source_status": source_status}
    if kind == "dependency":
        return "todo", "dependency_wait", "block_kind    = ?", (kind,), payload
    recurrences = prev_recurrences + 1 if prev_kind == kind else 1
    set_sql = "block_kind    = ?,\n                       block_recurrences = ?"
    payload = {"reason": reason, "kind": kind, "recurrences": recurrences, "source_status": source_status}
    if recurrences >= kb.BLOCK_RECURRENCE_LIMIT:
        payload["limit"] = kb.BLOCK_RECURRENCE_LIMIT
        return "triage", "block_loop_detected", set_sql, (kind, recurrences), payload
    return "blocked", "blocked", set_sql, (kind, recurrences), payload


def block_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    kind: Optional[str] = None, expected_run_id: Optional[int] = None,
    force: bool = False,
) -> bool:
    """``running``/``ready`` -> ``blocked`` (or ``todo`` / ``triage``, see
    :func:`_route_block`). ``kind='dependency'`` with no incomplete parent is
    re-kinded to ``needs_input`` (sticky) so ``recompute_ready`` cannot
    promote it into a context-free respawn. ``transient`` still counts
    toward the loop breaker so a forever-flaky task escalates. True on any
    transition.

    An already-``blocked`` card that the failure breaker parked UNTYPED
    (``block_kind IS NULL``, no live run) is classified in place when *kind*
    is supplied: ``block_kind``/``block_recurrences`` are set and a ``blocked``
    audit event is appended, while status, failure evidence and the terminal
    runs stay exactly as the breaker left them. A typed block, a card with a
    live run, or a kind-less call on a blocked card are still refused.

    Ownership (``running``-claim fence, §3(a) — the 2026-12-04 cluster's
    unauthenticated door): ``expected_run_id`` is the authoring worker's own
    run id, the same run the block closes, and CAS-guards ``current_run_id``
    so a stale worker cannot park a card a live successor holds. A caller with
    *neither* proof over a task under a live claim raises
    :class:`BlockLiveClaimError` instead of closing that run with a
    healthy-class ``blocked`` outcome (mirrors :func:`complete_task`).
    ``force=True`` is the explicit operator override (dashboard drag, kernel
    parks): it skips the run-guard CAS, and the payload then stamps the true
    relationship. Every accepted payload carries ``owner_run_id``/
    ``ownership`` provenance (see :func:`_ownership_stamp`).
    """
    from hermes_cli import kanban_db as kb

    if kind is not None and kind not in kb.VALID_BLOCK_KINDS:
        raise ValueError(f"block kind must be one of {sorted(kb.VALID_BLOCK_KINDS)} or None")
    if expected_run_id is None and not force and kb._prefence_live_claim(conn, task_id):
        raise BlockLiveClaimError(task_id)
    with kb.write_txn(conn):
        cur_row = conn.execute(
            "SELECT status, claim_lock, worker_pid, worker_started_at, current_run_id, "
            "block_kind, block_recurrences FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if cur_row is None:
            return False
        # Authoritative live-claim fence inside the txn (same race-closing
        # double-check as complete_task: the pre-read can go stale).
        if expected_run_id is None and not force and kb._claim_is_live(cur_row):
            raise BlockLiveClaimError(task_id)
        # The breaker (``_record_task_failure``) parks cards ``blocked`` with no
        # ``block_kind`` and no ``blocked`` event -- the policy is the
        # supervisor's, not the kernel's -- but the transition guard below only
        # matches running/ready, so that policy could never be attached later
        # (#117363). Classify in place; never re-type or flap status. A caller
        # asserting run ownership (``expected_run_id``) cannot own a parked
        # card -- its run is over -- so it is refused like any stale worker.
        if cur_row["status"] == "blocked":
            if kind is None or expected_run_id is not None or kb._row_get(cur_row, "block_kind") is not None:
                return False
            classified = conn.execute(
                "UPDATE tasks SET block_kind = ?, block_recurrences = 1 "
                "WHERE id = ? AND status = 'blocked' AND block_kind IS NULL "
                "AND current_run_id IS NULL",
                (kind, task_id),
            ).rowcount
            if classified != 1:
                return False
            kb._append_event(conn, task_id, "blocked", {
                "kind": kind, "reason": reason, "classified_in_place": True,
                **_ownership_stamp(expected_run_id, cur_row["current_run_id"]),
            })
            return True
        source_status = kb._retry_status_for_run(conn, task_id) if cur_row["status"] == "running" else "ready"
        requested_kind = kind
        rekind_reason = None
        # ``dependency`` only waits on incomplete parents. A worker filing that
        # kind with none open would park in ``todo`` and ``recompute_ready``
        # would promote+respawn it context-free on the next tick. Re-kind to
        # ``needs_input`` so it is sticky until a human unblocks.
        if kind == "dependency" and kb._parents_satisfied(conn, task_id):
            kind = "needs_input"
            rekind_reason = "no_open_parent"
        new_status, event_kind, set_sql, params, payload = _route_block(
            kind, reason, source_status, prev_kind=kb._row_get(cur_row, "block_kind"),
            prev_recurrences=int(kb._row_get(cur_row, "block_recurrences") or 0),
        )
        if rekind_reason:
            payload["requested_kind"] = requested_kind
            payload["rekind_reason"] = rekind_reason
        sql = f"""
                UPDATE tasks
                   SET status        = '{new_status}',
                       claim_lock    = NULL,
                       claim_expires = NULL,
                       worker_pid    = NULL,
                       {set_sql}
                 WHERE id = ?
                   AND status IN ('running', 'ready')
                """
        params = (*params, task_id)
        # H2: the authoring worker's block closes its own run, so CAS on it —
        # a stale worker cannot park a card a live successor holds (its UPDATE
        # matches zero rows and the caller gets False, not a silent overwrite).
        # force=True is the operator override: it names no run to honour, so
        # the CAS is skipped and the payload stamps the true relationship
        # (``mismatched`` when a foreign run was named anyway).
        if expected_run_id is not None and not force:
            sql += " AND current_run_id = ?"
            params = (*params, int(expected_run_id))
        if conn.execute(sql, params).rowcount != 1:
            return False
        run_id = kb._end_or_synthesize_run(
            conn, task_id, outcome="blocked", status="blocked", summary=reason, synthesize=bool(reason),
        )
        payload.update(_ownership_stamp(expected_run_id, cur_row["current_run_id"]))
        kb._append_event(conn, task_id, event_kind, payload, run_id=run_id)
        blocked_task = kb.get_task(conn, task_id)
    kb._fire_task_hook("kanban_task_blocked", blocked_task, task_id, run_id, reason=reason)
    return True


def schedule_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    expected_run_id: Optional[int] = None, force: bool = False,
) -> bool:
    """Park in ``scheduled`` (waiting on time, not a human; not dispatchable)
    until ``unblock_task`` re-gates it.

    Same ownership discipline as :func:`block_task` (§3(a)): an unauthenticated
    park of a task under a live claim raises :class:`BlockLiveClaimError`;
    ``force=True`` is the operator override and skips the run-guard CAS; every
    accepted ``scheduled`` payload carries ``owner_run_id``/``ownership``
    provenance (see :func:`_ownership_stamp`).
    """
    from hermes_cli import kanban_db as kb

    if expected_run_id is None and not force and kb._prefence_live_claim(conn, task_id):
        raise BlockLiveClaimError(task_id, verb="park")
    with kb.write_txn(conn):
        cur_row = conn.execute(
            "SELECT status, claim_lock, worker_pid, worker_started_at, current_run_id "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if cur_row is None:
            return False
        if expected_run_id is None and not force and kb._claim_is_live(cur_row):
            raise BlockLiveClaimError(task_id, verb="park")
        params: list[Any] = [task_id]
        sql = """
            UPDATE tasks
               SET status       = 'scheduled',
                   claim_lock   = NULL,
                   claim_expires= NULL,
                   worker_pid   = NULL
             WHERE id = ?
               AND status IN ('todo', 'ready', 'running', 'blocked')
        """
        if expected_run_id is not None and not force:
            sql += " AND current_run_id = ?"
            params.append(int(expected_run_id))
        if conn.execute(sql, params).rowcount != 1:
            return False
        run_id = kb._end_or_synthesize_run(
            conn, task_id, outcome="scheduled", status="scheduled", summary=reason, synthesize=bool(reason),
        )
        kb._append_event(conn, task_id, "scheduled",
                         {"reason": reason,
                          **_ownership_stamp(expected_run_id, cur_row["current_run_id"])},
                         run_id=run_id)
        return True
