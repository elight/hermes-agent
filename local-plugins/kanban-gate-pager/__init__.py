"""kanban-gate-pager — page Evan on Matrix for every kanban gate event.

Kanban card ``t_89330a9a``: the approval-mention audit
(``analyses/matrix-approval-mention-audit-2026-11-28``) found 173 of 185 gate
events (blocked / review_requested / gave_up) never reached Matrix, because the
gateway notifier is subscription-gated and silent by design on
``needs_input`` blocks and breaker trips. This plugin is the machine-posted
page: when a card parks waiting on a human, Evan's phone gets a ``@evan``
mention — line 1, bare MXID, real ``m.mentions`` — with the title, the task id,
the board and the reason.

It subscribes to ``on_kanban_dispatch_tick``, which fires once per board in
the dispatcher process strictly after the dispatch lock is released, and scans
``task_events`` past a watermark persisted in the plugin's data dir. The
scan design is deliberate: ``gave_up`` and ``review_requested`` fire no
lifecycle hook at all (they only append events), the events table is the
single complete surface, and the persisted watermark is what makes "one page
per card per gate entry, not one per tick" true across processes and restarts.
Queued pages are delivered by the plugin's own worker thread — the tick only
enqueues, so the shared dispatcher thread never waits on a send — and the
durable queue retries a failed send instead of dropping it. Everything is
best-effort: the observer must never break a dispatch tick, so every failure
is swallowed at the boundary with a warning. See README.md.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from . import pager

logger = logging.getLogger(__name__)


def on_kanban_dispatch_tick(
    board: Optional[str] = None,
    dry_run: bool = False,
    outcome: Optional[str] = None,
    **kwargs: Any,
) -> None:
    """``on_kanban_dispatch_tick`` observer: page the gate events new since the
    last tick. Returns are ignored by the kernel; nothing here may raise."""
    if dry_run or not board:
        return
    if outcome == "skipped_locked":
        # This process does not own the dispatch lock; the owner's tick pages.
        # Scanning here too would make two dispatchers race for the same claim.
        return
    try:
        pager.tick_board(board)
    except Exception as exc:
        # Observer boundary: a broken pager must never break a dispatch tick.
        logger.warning("kanban-gate-pager: tick failed for board %s: %s", board, exc, exc_info=True)


def register(ctx: Any) -> None:
    """Plugin entry point: subscribe the pager to the dispatcher's tick."""
    ctx.register_hook("on_kanban_dispatch_tick", on_kanban_dispatch_tick)
