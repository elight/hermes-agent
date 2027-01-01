"""How a dead Kanban worker's exit code is learned, and what that code means.

Topic module of ``hermes_cli.kanban_db_dispatch`` (t_fce58510; FILE_LINES: dispatch may only
shrink, so the exit-code vocabulary moved here rather than growing the dispatcher). Two witnesses
exist for one death and they must agree, which is why both live in one file:

``_recent_worker_exits`` — the reaped POSIX wait status, filled by whoever was this worker's
parent. A per-tick dispatcher never reaped a managed worker (the profile owner was), so for those
the dispatcher reads the authority's recorded ``worker_result`` instead, or falls back here:

``_worker_log_exit_code`` — the trailer the worker CLI wrote to its own log, durable and
independent of who reaped it.

Both feed the same ``_exit_code_kind`` table, so the same death gets the same booking under the
gateway-embedded dispatcher, a per-tick dispatcher, and after a restart of either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from hermes_cli.worker_exit_codes import (
    KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE,
    KANBAN_OWNER_WIRE_LOSS_EXIT_CODE,
    KANBAN_RATE_LIMIT_EXIT_CODE,
    KANBAN_TERMINAL_PROVIDER_EXIT_CODE,
)
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER


def _exit_code_kind(code: int) -> tuple[str, int]:
    """``(kind, code)`` for a worker's exit code, however it was observed.

    The table is closed and holds no prose: a worker's death is classified by the code it chose at
    the moment of death, never by the words in its crash text. t_de9e74d4 round 2 measured 43 real
    deaths where the only copy of the diagnostic words sat in the worker's own output — which any
    card bug can quote — so prose carries no classification power here."""
    if code == 0:
        return ("clean_exit", 0)
    if code == KANBAN_RATE_LIMIT_EXIT_CODE:
        return ("rate_limited", code)
    if code == KANBAN_TERMINAL_PROVIDER_EXIT_CODE:
        return ("terminal_provider", code)
    if code == KANBAN_OWNER_WIRE_LOSS_EXIT_CODE:
        return ("owner_wire_loss", code)
    if code == KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE:
        return ("compression_exhausted", code)
    return ("nonzero_exit", code)


_EXIT_TRAILER_RE = re.compile(
    r"^" + re.escape(KANBAN_WORKER_EXIT_TRAILER) + r"(\d+)\s*$", re.MULTILINE,
)


def _worker_log_exit_code(task_id: str, board: Optional[str] = None) -> Optional[int]:
    """Exit code from the trailer the worker CLI wrote to its own log; None when absent.

    The durable twin of ``_recent_worker_exits``: written by the worker itself
    (``hermes_cli.quiet_single_query.exit_single_query``), so it is there whether
    or not the process running this sweep ever reaped the worker. Last trailer
    wins — the log is append-mode across re-runs.
    """
    from hermes_cli import kanban_db as _kb
    try:
        raw = _kb.read_worker_log(task_id, tail_bytes=4000, board=board)
    except Exception:
        return None
    matches = _EXIT_TRAILER_RE.findall(raw or "")
    return int(matches[-1]) if matches else None
@dataclass
class _DeadWorker:
    """How ``detect_crashed_workers`` should book one dead worker.

    Topic module (t_fce58510): the booking shape lives next to the exit-code table that decides it,
    so a new code and its booking cannot drift apart.
    """

    kind: str
    code: Optional[int]
    error_text: str
    event_kind: str
    event_payload: dict
    protocol_violation: bool = False
    rate_limited: bool = False
    terminal_provider: bool = False
    """``KANBAN_TERMINAL_PROVIDER_EXIT_CODE``: the provider rejected the worker's
    credential/model — trips the breaker on this first occurrence."""
    infrastructure: bool = False
    """``KANBAN_OWNER_WIRE_LOSS_EXIT_CODE``: the worker lost the wire to the owner that holds its
    result. A host fault rather than the card's: no failure is charged and the breaker is never
    consulted, and :func:`check_respawn_guard` spaces the retry on the shared cooldown. Unlike a
    quota wall this stays a ``crashed`` run — the worker really did die — which is why the guard
    reads ``metadata.infrastructure`` and not just the run outcome."""
    compression_exhausted: bool = False
    """``KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE``: the turn ended with the session at its context
    cap and nothing left to compress. A retry would replay the same transcript into the same wall,
    so this is neither a crash nor a requeue: ``crash_parking.park_uncured_failure`` blocks the
    card with a hand-off comment on the first occurrence and charges no failure (t_f93d5df2)."""

    @property
    def run_outcome(self) -> str:
        # A rate-limited requeue is recorded as ``rate_limited`` so board history
        # doesn't show a phantom crash for a quota wall, and a context-exhausted attempt as
        # ``compression_exhausted`` for the same reason: the card was not at fault, so its
        # history must not read as one more crash in a retry ladder that never ran.
        if self.compression_exhausted:
            return "compression_exhausted"
        return "rate_limited" if self.rate_limited else "crashed"
