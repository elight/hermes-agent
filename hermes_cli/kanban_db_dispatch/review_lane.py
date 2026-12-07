"""Review-lane dispatch: programmatic fan-out ownership, legacy fallback, auditor tick.

Topic module of ``hermes_cli.kanban_db_dispatch`` (t_1f2a243c), split out of
``__init__`` per the code-health FILE_LINES ratchet (same facade pattern as
``spawnability.py`` / ``suppression.py``; imports nothing from ``hermes_cli``
at import time — ``review_fanout``, ``review_auditor`` and the package itself
are imported lazily inside the functions so this module can never cycle or
take the tick down).

The review lane has two owners (``kanban.review_fanout.enabled``, ships dark):

* **Fan-out mode** — one card entering review launches FOUR reviewer runs
  (Correctness, Test, Architect A, Architect B) from code, never from an LLM
  obeying a fan-out instruction (Evan, 2026-12-01: "The hardcoded fanout is
  programmatic not initiated by an LLM"). Roles/profiles/prompts come from
  YAML (``docs/reviewer-roles.yaml`` / live ``kanban.reviewer_roles``), at
  most ``max_concurrent_reviews`` (default 2) reviews are in flight, and the
  lane consumes NONE of the ready lane's spawn budget — the separate budget
  is the point: reviews must not starve implementers, or the reverse.
* **Legacy mode** — the single-reviewer ``_dispatch_lane_task`` loop,
  transcribed verbatim; behaviour identical to before this split.

``run_auditor_tick`` drives the code-only review auditor (crash/format
detection, 3/9/27-minute retry ladder, decider gate, 3-strikes escalation).
It is fail-soft by contract: a dead auditor must not stall the ready lane.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

_LOG = logging.getLogger(__name__)


def fanout_state() -> tuple[Optional[Any], Optional[dict], bool]:
    """Resolve the fan-out module and config once per dispatcher tick.

    Returns ``(module, cfg, fanout_mode)``; ``(None, None, False)`` when the
    module is unimportable or ``kanban.review_fanout.enabled`` is false — the
    default, so production stays on the legacy lane until ops flips the flag
    (card t_49e9364f). The config is resolved even when the review lane is
    empty: the auditor must still tick to kill seats whose card left review
    through a manual disposition. Fail-soft: a broken fan-out module disables
    the fan-out for this tick and logs; the dispatcher never goes down.
    """
    try:
        from hermes_cli import review_fanout as rf
        if not rf.fanout_enabled():
            return None, None, False
        return rf, rf.fanout_config(), True
    except Exception as exc:  # health: allow BLE001 -- fan-out must degrade to legacy lane, never kill the tick
        _LOG.error("review fan-out disabled this tick: %s", exc, exc_info=True)
        return None, None, False


def run_review_lane(
    conn,
    review_rows,
    result,
    spawned: int,
    *,
    spawn_budget: Optional[int],
    fanout_mode: bool,
    kb_rf: Optional[Any],
    fanout_cfg: Optional[dict],
    lane_kwargs: dict[str, Any],
) -> int:
    """Dispatch the review lane; return the updated ``spawned`` count.

    Transcribed from ``_dispatch_once_locked``. A review agent
    (sdlc-review) approves (→ done) or requests changes (→ ready/todo).
    In legacy mode review spawns share ``max_spawn`` with ready tasks and
    the loop checks the FULL shared ``spawn_budget`` — the ready-lane
    reservation caps the ready lane, it grants no extra capacity here.

    In fan-out mode the lane is owned by ``review_fanout`` instead: one card
    launches FOUR seat runs from code (never claimed as a reviewer task run),
    under the separate ``max_concurrent_reviews`` cap, and the fan-out
    consumes none of this loop's spawn budget. A per-row failure is
    fail-soft: one poisoned card must not stall the other review rows.
    """
    for row in review_rows:
        if fanout_mode and kb_rf is not None:
            try:
                kb_rf.consider_review_row(conn, row, lane_kwargs.get("board"), cfg=fanout_cfg)
            except Exception as exc:  # health: allow BLE001 -- fail-soft by contract: a row failure must not stall the lane
                _LOG.error(
                    "review fan-out row failed task=%s (fail-soft): %s",
                    row["id"], exc, exc_info=True,
                )
            continue
        if spawn_budget is not None and spawned >= spawn_budget:
            break
        if not row["assignee"]:
            result.skipped_unassigned.append(row["id"])
            continue
        # Late import: the package facade owns _dispatch_lane_task; importing
        # it here (not at module top) is what keeps the facade cycle-free.
        from hermes_cli import kanban_db_dispatch as _kb
        if _kb._dispatch_lane_task(
            conn, row, row["assignee"], result, lane="review", **lane_kwargs
        ):
            spawned += 1
    return spawned


def run_auditor_tick(conn, board: Optional[str], cfg: Optional[dict]) -> None:
    """Drive the code-only review auditor (t_1f2a243c). No-op when dark.

    The auditor watches the fan-out launches, retries dead seats at
    3/9/27 minutes, gates the decider run on four counted reports, and
    escalates after 3 no-go rounds. Fail-soft: never raises into the tick.
    """
    if cfg is None:
        return
    try:
        from hermes_cli import review_auditor as ra
        ra.audit_tick(conn, board, cfg=cfg)
    except Exception as exc:  # health: allow BLE001 -- a dead auditor must not stall the ready lane
        _LOG.error("review auditor tick failed (fail-soft): %s", exc, exc_info=True)
