"""Review-lane fan-out hooks: mode resolution, per-row dispatch, auditor tick.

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
  is the point: reviews must not starve implementers, or the reverse. The
  merged-queue gates (t_b670a34c D2 dependency park / D3 unchanged-head
  dedup) still run BEFORE the fan-out: four seats must not launch at code
  that can still move or at an artifact already reviewed. The D4 ping-pong
  escalation does NOT run in fan-out mode — the auditor's 3-strikes ladder
  (3 no-go rounds → block + page Evan, per Evan's 2026-12-04 agreement) is
  the escalation of record there; D4's 2-trip reassign-to-evan would
  preempt it.
* **Legacy mode** — the single-reviewer ``_dispatch_lane_task`` path in the
  merged ready+review queue (t_b670a34c D1), untouched: dark means dark.

``run_auditor_tick`` drives the code-only review auditor (crash/format
detection, 3/9/27-minute retry ladder, decider gate, 3-strikes escalation).
It is fail-soft by contract: a dead auditor must not stall the ready lane.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

# No cycle: review_lane imports nothing from hermes_cli at import time.
from hermes_cli.kanban_db_dispatch.review_lane import run_review_lane_gates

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


def budget_gate(result, may_spawn: bool, spawn_budget: Optional[int],
                fanout_mode: bool) -> tuple[bool, Optional[int]]:
    """(proceed, spawn_budget) once the ready-lane budget is computed (MF1).

    Dark, or critical memory/CPU pressure: the whole tick freezes — the legacy
    early-return shape, byte-preserved. Fan-out mode on a merely BUSY board
    (host/ready lane saturated): proceed with the ready lane frozen at 0,
    because the fan-out cap (``max_concurrent_reviews``) is the review-side
    cap — the spec forbids reviews starving behind implementers, or the
    reverse, and the auditor tick below must keep reaping dead seats while
    the ready lane waits.
    """
    if may_spawn:
        return True, spawn_budget
    frozen = (getattr(result, "memory_pressure", None) == "critical"
              or getattr(result, "cpu_pressure", None) == "critical")
    if not fanout_mode or frozen:
        return False, spawn_budget
    return True, 0


def tick_gate(conn, result, may_spawn: bool, spawn_budget: Optional[int],
              *, dry_run: bool = False,
              board: Optional[str] = None,
              ) -> tuple[bool, Optional[int], tuple[Optional[Any], Optional[dict], bool]]:
    """One facade call: resolve fan-out state, apply the budget gate, and run
    the zero-slot routing pass.

    The mode is resolved BEFORE the gate (t_1f2a243c MF1): the gate needs it,
    and the queue loop plus ``run_auditor_tick`` need the state on a tick
    where the ready-lane budget is spent. Returns
    ``(proceed, spawn_budget, fanout_state)``.

    house: t_bbb9bbc6 — a spawn-frozen tick (``may_spawn`` False) must still
    run the ready-lane guard+resolve phase: PR-hold auto-route and escalation
    are hand-offs that spawn nothing, and the frozen tick used to return at
    the gate before the ready lane was read. The call folds into this gate
    because ``kanban_db_dispatch/__init__.py`` is FILE_LINES-frozen (the
    house pattern: fold new tick wiring into the callee). Gated on
    ``may_spawn``, not ``proceed``: fan-out mode proceeds with budget 0 and
    the queue loop then skips every ready row — both freeze shapes route.
    """
    fanout = fanout_state()
    proceed, budget = budget_gate(result, may_spawn, spawn_budget, fanout[2])
    # house: t_bbb9bbc6 — zero-slot ticks must not go dark on PR-hold routing.
    if not may_spawn:
        from hermes_cli.kanban_db_dispatch import pr_hold  # per-tick lazy (reload doctrine)
        pr_hold.ready_lane_guard_pass(conn, result, dry_run=dry_run, board=board)
    return proceed, budget, fanout


def review_row_action(
    conn, row, result, *, fanout: tuple[Optional[Any], Optional[dict], bool],
    board: Optional[str], dry_run: bool,
) -> bool:
    """Per-row review policy in the merged queue: True = do not spawn this row.

    A review agent (sdlc-review) approves (→ done) or requests changes
    (→ ready/todo). Transcribed from the facade loop (t_1f2a243c FILE_LINES
    shrink; the loop keeps only the call):

    1. no assignee → ``skipped_unassigned`` (main's behaviour, verbatim);
    2. review-lane gates (t_b670a34c D2/D3/D4) park doomed spawns —
       unshipped upstream, unchanged head, ping-pong escalation — with a
       board-visible reason, holding no slot and changing no status. In
       fan-out mode D4's 2-trip escalation stands down (``skip_pingpong``):
       the auditor's 3-strikes ladder is the escalation of record there.
       Four seats must never launch past D2/D3 — seats read code that can
       still move, or re-review an already-reviewed artifact;
    3. fan-out mode hands the row to ``review_fanout.consider_review_row``
       (launch four seats / hold for a slot / hold an escalated card) and
       consumes NONE of the loop's spawn budget — the separate
       ``max_concurrent_reviews`` cap governs. The row is owned either way;
       the legacy single-reviewer spawn must not fire.

    Returns False only in legacy (dark) mode with gates passed, so the
    caller spawns the single reviewer via ``_dispatch_lane_task`` unchanged.
    Fail-soft: one poisoned row must not stall the queue."""
    if not row["assignee"]:
        result.skipped_unassigned.append(row["id"])
        return True
    rf, cfg, mode = fanout
    if run_review_lane_gates(conn, row["id"], result, dry_run=dry_run,
                             skip_pingpong=mode):
        return True
    if not mode or rf is None:
        return False
    try:
        rf.consider_review_row(conn, row, board, cfg=cfg, dry_run=dry_run)
    except Exception as exc:  # health: allow BLE001 -- fail-soft by contract: a row failure must not stall the queue
        _LOG.error(
            "review fan-out row failed task=%s (fail-soft): %s",
            row["id"], exc, exc_info=True,
        )
    return True  # owned either way: the legacy single-reviewer spawn must not fire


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
