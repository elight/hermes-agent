"""Outcomes a retry cannot cure: park the card instead of spending its failure budget.

Topic module of ``hermes_cli.kanban_db_dispatch`` (FILE_LINES: dispatch may only shrink, and the
accounting it did inline grew a second shape that belongs beside the first). Two deaths share one
verdict — re-running this card cannot change the outcome — but need different paperwork:

``terminal_provider`` (exit 78) — the provider rejected this profile's credential or model.
Nothing about the card can fix that, so the whole ``failure_limit`` budget would be spent on
identical spawns: trip the breaker now (the same ``force_trip`` call the dispatcher used to make
inline) and leave the run a ``crashed`` row, which is what it always booked.

``compression_exhausted`` (exit 80, t_f93d5df2) — the turn ended by itself with the session at its
context cap and nothing left to compress (the #98722 typed bit). The card is not broken; it is too
big for one session, and PR elight/hermes-agent#292's refund + valve only make this rare, not
impossible. The attempt's context is worth money here: its rows persist in the profile's
``state.db``/``lcm.db`` and remain resumable, so the dispatcher writes a hand-off onto the card
(session id, its last reply, how to resume) and parks it with NO failure charged. A crash would
have restarted the card from scratch and thrown that context away.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Optional

from hermes_cli.kanban_db_dispatch.worker_exit_evidence import _DeadWorker

log = logging.getLogger(__name__)

#: The hand-off comment's author: the same noun ``pr_hold`` signs its card-visible notes with.
EXHAUSTION_AUTHOR = "dispatcher"

#: What a field the attempt never reached says, so the hand-off reads as missing, not as blank.
UNKNOWN = "unknown"

#: How much of the attempt's last reply is quoted; it is a pointer to the work, not a transcript.
_QUOTE_CHARS = 1000

_EXHAUSTION_REASON = (
    "session context exhausted at the compression cap (exit {code}); parked with a hand-off "
    "comment, no retry charged"
)


def dead_worker_for_exit(kind: str, pid: int, claimer: Optional[str],
                         code: Optional[int]) -> Optional[_DeadWorker]:
    """The ``_DeadWorker`` for an exit a retry cannot cure, else None for the dispatcher's legs.

    Claims ``terminal_provider`` (exit 78) and ``compression_exhausted`` (exit 80). Both are
    parked, and both are booked here because a booking and its consequence (the park below) must
    not drift apart — the same reason the exit-code table and ``_DeadWorker`` already sit in one
    file. Moving the provider leg here is also what keeps ``kanban_db_dispatch/__init__.py``,
    which is over its FILE_LINES cap, from growing at all.
    """
    # Both bookings for "another spawn cannot change this" live beside the card paperwork they
    # produce (``park_uncured_failure`` below), so a booking and its consequence cannot drift.
    if kind == "terminal_provider":
        # The worker classified its own provider failure as unhealable (credential revoked,
        # model gone): every further spawn hits the same wall, so ``_account_crashes`` trips the
        # breaker now instead of after ``failure_limit``, and the operator unblocks it.
        return _DeadWorker(
            kind, code,
            f"pid {pid} exited on a terminal provider error (exit {code}): the provider rejected "
            "this profile's credential or model — fix the configuration, then unblock.",
            "crashed",
            {"pid": pid, "claimer": claimer, "exit_kind": kind, "exit_code": code,
             "terminal_provider": True},
            terminal_provider=True,
        )
    if kind != "compression_exhausted":
        return None
    return _DeadWorker(
        kind, code,
        f"pid {pid} ended its turn with the session's context exhausted (exit {code}): the card "
        "is parked with a hand-off comment naming the session to resume from, and no retry "
        "attempt was charged.",
        # Not ``crashed``: the attempt answered, it just ran out of compressible room.
        "compression_exhausted",
        {"pid": pid, "claimer": claimer, "exit_kind": kind, "exit_code": code,
         "compression_exhausted": True},
        compression_exhausted=True,
    )


def park_uncured_failure(conn, task_id: str, pid: int, claimer: Optional[str],
                         dead: _DeadWorker) -> bool:
    """Hold a card whose death a retry cannot cure; True when the card ends this tick parked.

    The two shapes are one decision ("do not spend another spawn") with different evidence, so
    they share the dispatcher's accounting entry point instead of growing a second ladder.
    """
    if dead.compression_exhausted:
        return park_exhausted_card(conn, task_id, dead)
    # Late-bound so a patched ``kbd._record_task_failure`` still lands (origin-module doctrine).
    from hermes_cli import kanban_db_dispatch as _kbd
    return _kbd._record_task_failure(
        conn, task_id,
        # Read the same way the dispatcher's own loop read it before this leg moved (it takes
        # ``dead.error_text`` as ``apply_attempt_note`` left it, untruncated).
        error=dead.error_text,
        outcome="crashed",
        force_trip=True,
        release_claim=False,
        end_run=False,
        event_payload_extra={"pid": pid, "claimer": claimer, "terminal_provider": True},
    )


def park_exhausted_card(conn, task_id: str, dead: _DeadWorker) -> bool:
    """Park one context-exhausted card with its hand-off: comment first, then the block.

    The comment is written FIRST and unconditionally: it is the only copy of "what this attempt
    had gotten to", and a card whose block is refused (see below) still needs the retry to find
    it. No ``consecutive_failures`` write happens here at all — the card did nothing wrong, and
    ``check_respawn_guard``/the breaker stay untouched by construction.

    Returns False (with everything still written) when the kernel's own transition guard refuses
    the block, which today means a review-lane run: ``block_task`` parks ``running``/``ready``
    cards only, so a reviewer that exhausted its context lands the hand-off and stays in
    ``review``. That is disclosed rather than papered over: re-parking a review card is the
    review lane's policy, not this sweep's.
    """
    from hermes_cli import kanban_db as _kb
    reason = _EXHAUSTION_REASON.format(code=dead.code)
    with _kb.write_txn(conn):
        # Visible on the board and to the next worker without re-reading the run rows.
        conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                     (dead.error_text[:500], task_id))
    try:
        _kb.add_comment(conn, task_id, EXHAUSTION_AUTHOR, handoff_comment(conn, task_id, dead))
    except (sqlite3.Error, ValueError):
        # A hand-off that cannot be written must not lose the park, and a park must never be
        # lost to a comment: both are board writes, and the block is the one that stops spawns.
        log.exception("kanban compression_exhausted hand-off: comment write failed for %s", task_id)
    parked = _kb.block_task(conn, task_id, reason=reason, kind="needs_input")
    if not parked:
        log.warning("kanban compression_exhausted: block refused for %s (status not "
                    "running/ready); hand-off landed, no failure charged", task_id)
    return parked


def handoff_comment(conn, task_id: str, dead: _DeadWorker) -> str:
    """The card-visible hand-off: where the attempt stopped and how to pick it up again.

    Read from the board's own attempt records — ``owner_admitted`` (which session the owner ran
    this attempt in, and where that session lives) and ``worker_result`` (the attempt's redacted
    last reply). An attempt that died before either was written still gets the comment, with
    ``unknown`` in the fields it never reached.
    """
    admitted = _latest_run_payload(conn, task_id, "owner_admitted")
    result = _latest_run_payload(conn, task_id, "worker_result")
    from hermes_cli import kanban_db as _kb
    # Redact again even though the writer already did: this text is handed to the NEXT worker
    # (comments ride ``build_worker_context``), and a secret must not survive the round trip.
    reply = str(_kb.redact_review_value(result.get("last_output") or "")).strip()
    session_id = str(admitted.get("session_id") or UNKNOWN)
    session_db = str(admitted.get("db") or UNKNOWN)
    return (
        f"{EXHAUSTION_AUTHOR}: COMPRESSION EXHAUSTED — this card was parked, not crashed.\n"
        "\n"
        "The attempt ended its turn with its session at the context cap and nothing left to\n"
        f"compress (exit {dead.code}; run outcome ``compression_exhausted``). A fresh spawn would\n"
        "replay the same transcript into the same wall, so the board stopped here instead of\n"
        "spending another retry: no failure was charged against this card, and its retry budget is\n"
        "exactly as full as it was before this attempt.\n"
        "\n"
        "Last thing this attempt reported:\n"
        f"> {reply[:_QUOTE_CHARS] or '(the attempt recorded no final reply)'}\n"
        "\n"
        "Resume material — the attempt's session rows persist, so this work is not lost:\n"
        f"- session id: ``{session_id}``\n"
        f"- session store: ``{session_db}`` (the session's ``lcm.db`` sits beside it)\n"
        f"- resume interactively: ``hermes --resume {session_id}`` (run it as the profile that "
        "owns that store, or ``--resume`` will not find the row)\n"
        "\n"
        "To move the card again: read the resume material, then either split this card into\n"
        "smaller cards so each attempt fits under the cap, or re-scope it and run\n"
        f"``hermes kanban unblock {task_id}``. Written automatically by the dispatcher (t_f93d5df2).\n"
    )


def _latest_run_payload(conn, task_id: str, kind: str) -> dict:
    """This card's newest event payload of *kind*, scoped to its most recent run row."""
    from hermes_cli import kanban_db as _kb
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?"
        " AND run_id = (SELECT id FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1)"
        " ORDER BY id DESC LIMIT 1", (task_id, kind, task_id)).fetchone()
    return _kb._json_dict(_kb._row_get(row, "payload")) if row else {}
