"""Review staleness warning: a card parked in ``review`` with no reviewer
activity is half the deliverable gate's failure mode (Evan 2026-11-28).

The dispatcher calls :func:`warn_stale_reviews` once per tick. For every card
whose current state is a pending ``review_requested`` older than the threshold
with no reviewer event or reviewer comment since, it logs one warning line
carrying the token ``review_stale`` — the Loki/alert path greps that token.

Observability only: it never mutates task state, dedupes per card for the
threshold window, and is fail-soft — a scan error must not break a dispatch
tick. Zombie-dispatcher diagnosis stays manual; this line is what makes the
"review sits undispatched" case observable instead of silent.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time

_log = logging.getLogger(__name__)

REVIEW_STALE_SECONDS = 4 * 3600
STALE_TOKEN = "review_stale"

# The review clock starts at the newest of these; if the newest is a human
# reopen rather than a request, a person already acted — not stale yet.
_REQUEST_KINDS = ("review_requested", "reopened_review")
# Any of these after the clock start means the reviewer engaged.
_ACTIVITY_KINDS = ("changes_requested", "review_approved", "completed")

_STALE_SQL = (
    "SELECT t.id AS id, e.created_at AS requested_at, e.kind AS kind, e.payload AS payload "
    "FROM tasks t JOIN task_events e ON e.id = ("
    "  SELECT id FROM task_events WHERE task_id = t.id AND kind IN (?, ?)"
    "  ORDER BY id DESC LIMIT 1) "
    "WHERE t.status = 'review' AND e.created_at <= ?"
)


def warn_stale_reviews(conn, threshold_seconds: int = REVIEW_STALE_SECONDS) -> int:
    """Log ``review_stale`` warnings; return how many cards were warned now.

    A card counts as stale when its latest review-request event is a
    ``review_requested`` older than ``threshold_seconds`` and nothing since
    shows reviewer engagement (changes_requested / review_approved /
    completed events, or a comment authored by the reviewer — with no named
    reviewer in the payload, any comment counts). Re-warns at most once per
    threshold window per card, in-process.
    """
    try:
        return _scan(conn, threshold_seconds)
    except (sqlite3.Error, ValueError, TypeError) as exc:
        _log.debug("review staleness scan skipped: %s", exc)
        return 0


def _scan(conn, threshold_seconds: int) -> int:
    now = int(time.time())
    cutoff = now - threshold_seconds
    warned = 0
    for row in conn.execute(_STALE_SQL, (*_REQUEST_KINDS, cutoff)).fetchall():
        if row["kind"] != "review_requested" or _reviewer_engaged(conn, row):
            continue
        if _suppress_within_window(row["id"], threshold_seconds):
            continue
        reviewer = _payload_reviewer(row["payload"])
        hours = (now - int(row["requested_at"])) / 3600.0
        _log.warning(
            "kanban %s: task %s has waited %.1f h in review for reviewer '%s' "
            "with no reviewer activity since review_requested (threshold %.1f h)",
            STALE_TOKEN, row["id"], hours, reviewer or "unknown", threshold_seconds / 3600.0,
        )
        warned += 1
    return warned


def _reviewer_engaged(conn, row) -> bool:
    activity = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind IN "
        "(?, ?, ?) AND created_at >= ? LIMIT 1",
        (row["id"], *_ACTIVITY_KINDS, row["requested_at"]),
    ).fetchone()
    if activity is not None:
        return True
    reviewer = _payload_reviewer(row["payload"])
    if reviewer is not None:
        found = conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id = ? AND author = ? "
            "AND created_at >= ? LIMIT 1",
            (row["id"], reviewer, row["requested_at"]),
        ).fetchone()
    else:
        found = conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id = ? AND created_at >= ? LIMIT 1",
            (row["id"], row["requested_at"]),
        ).fetchone()
    return found is not None


def _payload_reviewer(payload) -> str | None:
    if not payload:
        return None
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except (json.JSONDecodeError, TypeError):
        return None
    reviewer = data.get("reviewer") if isinstance(data, dict) else None
    return reviewer if isinstance(reviewer, str) and reviewer.strip() else None


# task_id -> monotonic time of the last warning; a card re-warns at most once
# per threshold window. Pruned on every scan so the dict tracks live cards.
_WARNED_AT: dict[str, float] = {}


def _suppress_within_window(task_id: str, threshold_seconds: int) -> bool:
    now = time.monotonic()
    horizon = now - threshold_seconds
    stale = [tid for tid, when in _WARNED_AT.items() if when < horizon]
    for tid in stale:
        _WARNED_AT.pop(tid, None)
    last = _WARNED_AT.get(task_id)
    if last is not None and last > horizon:
        return True
    _WARNED_AT[task_id] = now
    return False
