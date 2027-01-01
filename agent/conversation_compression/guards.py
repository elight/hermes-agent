"""Persisted guards and transient blocks: timeout outcomes, infra-no-op classification, and the budget-refund re-arm valve."""

from __future__ import annotations

import contextlib
import copy
import logging
import threading
from typing import Any, Optional
from agent.context_compressor_summary import accepts_keyword_argument
logger = logging.getLogger("agent.conversation_compression")
from agent.conversation_compression.status import (
    _swallow,
)
from agent.conversation_compression_checkpoint import _checkpoint_blocked, _checkpoint_incapable
from agent.conversation_compression_feasibility import lazy_compression_feasibility_check


def _refresh_persisted_compression_guards(compressor: Any, *, include_cooldown: bool = True) -> None:
    """Refresh durable automatic-compression guards on a built-in compressor."""
    method_calls = [("_load_fallback_compression_streak", {}), ("_load_ineffective_compression_count", {})]
    if include_cooldown:
        method_calls.insert(0, ("get_active_compression_failure_cooldown", {"refresh": True}))
    for method_name, kwargs in method_calls:
        method = getattr(type(compressor), method_name, None)
        if not callable(method):
            continue
        try:
            method(compressor, **kwargs)
        except Exception as exc:
            logger.debug("compression guard refresh failed (%s): %s", method_name, exc)


def _existing_system_prompt(agent: Any, system_message: str) -> str:
    """Cached system prompt, or a fresh build when nothing is cached (abort paths)."""
    return getattr(agent, "_cached_system_prompt", None) or agent._build_system_prompt(system_message)


def _restore_messages_snapshot(messages: list, snapshot: Optional[list]) -> None:
    """Put the pre-compression deep snapshot back into the live list if it drifted."""
    if snapshot is not None and messages != snapshot:
        messages[:] = copy.deepcopy(snapshot)


def _restore_prune_rearm_tokens(compressor: Any, snapshot: dict) -> None:
    """Restore ONLY the prune runway (and its cold credit) from the attempt snapshot.
    compress() zeroes it in memory while the durable copy only clears on a successful commit; a kept
    transcript keeps its cached prefix, and 0 would let the next prune break that cache."""
    for key in (k for k in ("_proactive_prune_rearm_tokens", "_proactive_prune_cold_credit") if k in snapshot):
        setattr(compressor, key, snapshot[key])


def compression_skipped_due_to_lock(agent: Any) -> bool:
    """Type-pinned read of the per-session lock-skip signal.
    ``agent._compression_skipped_due_to_lock`` is a holder string or ``True`` when a pass no-oped because the
    lock was held, ``None`` otherwise. Pinning avoids MagicMock auto-attributes hijacking mocked agents into
    the lock-skip branch."""
    _sig = getattr(agent, "_compression_skipped_due_to_lock", None)
    return _sig is True or isinstance(_sig, str)


def _get_context_compression_timeout_state(
    agent: Any, *, create: bool
) -> Optional[tuple[Any, Optional[threading.local]]]:
    """Return the stable lock and thread-local timeout state for an agent."""
    try:
        attributes = vars(agent)
    except TypeError:
        return None
    lock = attributes.setdefault("_context_compression_timeout_state_lock", threading.Lock())
    with lock:
        state = attributes.get("_context_compression_timeout_state")
        if create and not isinstance(state, threading.local):
            state = threading.local()
            attributes["_context_compression_timeout_state"] = state
        return lock, state if isinstance(state, threading.local) else None


def _set_context_compression_timeout_outcome(agent: Any, timed_out: bool) -> None:
    """Write this thread's owned-compression timeout outcome.
    The ``agent._last_compression_timed_out`` mirror stays authoritative for minimal agent doubles that do not
    support ``vars()``."""
    lock, state = _get_context_compression_timeout_state(agent, create=True) or (None, None)
    if state is None:
        agent._last_compression_timed_out = timed_out
        return
    with lock:
        state.timed_out = timed_out
        agent._last_compression_timed_out = timed_out


def reset_context_compression_timeout_outcome(agent: Any) -> None:
    """Clear the current thread's owned-compression timeout outcome."""
    _set_context_compression_timeout_outcome(agent, False)


def mark_context_compression_timed_out(agent: Any) -> None:
    """Mark the current owned compression as host-timed-out."""
    _set_context_compression_timeout_outcome(agent, True)


def context_compression_timed_out(agent: Any) -> bool:
    """Return whether this thread's owned compression hit its host timeout.
    Thread-local so overlapping automatic/manual entrypoints cannot hide each other's timeout; attribute
    fallback for minimal doubles; reads type-pinned."""
    locked_state = _get_context_compression_timeout_state(agent, create=False)
    if locked_state is not None:
        lock, state = locked_state
        with lock:
            if isinstance(state, threading.local):
                return getattr(state, "timed_out", None) is True
    return getattr(agent, "_last_compression_timed_out", None) is True


def _automatic_compression_gate_blocks(
    agent: Any, bypass_cooldown: bool, *, include_cooldown: bool = True,
) -> Optional[str]:
    """Refresh durable guards, then evaluate the automatic breaker gate; return its block reason or None. The gate and
    the reason both get ``ignore_cooldown`` when ``bypass_cooldown`` and they accept it (older engines get the no-arg
    call), so a bypassed cooldown is never the reason. When blocked, the transient-block signal is published."""
    compressor = agent.context_compressor
    _refresh_persisted_compression_guards(compressor, include_cooldown=include_cooldown)
    blocked = getattr(type(compressor), "_automatic_compression_blocked", None)
    if not callable(blocked):
        return None
    ignore = bypass_cooldown and accepts_keyword_argument(blocked, "ignore_cooldown")
    if not (blocked(compressor, ignore_cooldown=True) if ignore else blocked(compressor)):
        return None
    reason, reason_fn = None, getattr(compressor, "_compression_block_reason", None)
    if callable(reason_fn):  # engines predating it name no reason
        with _swallow('compression block-reason read failed', exc_info=True):
            reason = (
                reason_fn(ignore_cooldown=True) if ignore and accepts_keyword_argument(reason_fn, "ignore_cooldown")
                else reason_fn()
            )
    reason = reason if isinstance(reason, str) and reason else "unknown"
    _mark_compression_blocked_transient(agent, compressor, reason)
    return reason


def compression_blocked_transiently(agent: Any) -> bool:
    """Type-pinned read of the transient-block signal.
    Set when an automatic pass no-ops on a TRANSIENT guard (summary-failure cooldown, structural backoff)
    or on an infrastructure failure of the summary tool itself (``summary_tool_unavailable:*`` — the engine
    returned the transcript unchanged because its summarizer route died, never because the content refused
    to shrink). Consumers must defer, not count it toward ``compression_exhausted``, or an overflow
    auto-reset wipes a session that was merely cooling down. The permanent ``ineffective`` breaker never
    sets it.

    See #97488.
    Consumers (the overflow-recovery loops in ``conversation_loop``) must treat such a no-op as a temporary
    defer, NOT as evidence the session is incompressible: counting it toward ``compression_exhausted`` lets
    a real upstream ``context_length_exceeded`` auto-reset (wipe) a session whose compression was merely
    cooling down (#97488). The permanent ``ineffective`` breaker intentionally does NOT set this signal — a
    genuinely incompressible session must still be able to exhaust.
    """
    _sig = getattr(agent, "_compression_blocked_transient", None)
    return isinstance(_sig, str) and bool(_sig)


# Guard-reason prefixes that mean "temporary defer", never "incompressible content".
# ``summary_tool_unavailable`` is published from _candidate_rejected when the engine's
# own no-op verdict for THIS pass names an infrastructure failure (see
# _engine_infra_noop_reason); cooldown and backoff are timed, so refunds there are
# bounded retries. ``ineffective`` is permanent and stays off this list on purpose.
_TRANSIENT_GUARD_PREFIXES = ("cooldown", "structural_backoff", "summary_tool_unavailable")

# Engine no-op reasons that name a dead summary tool rather than an unyielding
# transcript. Fleet incident 2026-11-29: ten kanban workers died because each such
# no-op was charged to the shared 3-attempt ``compression_attempts`` budget as
# ``no_progress``, while the only re-arm (a COMPLETED compaction) was itself
# forbidden by the burned budget — compaction dead mid-turn, silent growth past the
# window, provider 400, killed turn. These passes must refund like cooldown no-ops.
# Which clock fired (OPS ruling 2026-11-29, do not re-litigate):
#   * ``summary route unavailable`` — summary-route circuit open, zero leaves written
#     (compaction.py:3237-3243): the route is dead. Refund.
#   * the HARD foreground budget spent with zero leaves — both published lines name
#     it (compaction.py:2964 shared line + compaction.py:3388 sweep line). The window
#     burned entirely without producing one leaf: no progress, no work product. Refund.
#   * ``soft_target_reached`` — a HEALTHY engine pacing itself at the soft target
#     (foreground_soft_seconds). It must NOT refund: lumping a soft-target stop in
#     with a dead route hands free attempts to an engine that is working fine.
_INFRA_NOOP_REASONS = frozenset({
    "summary route unavailable",
    "threshold sweep time budget spent before the first leaf",
})
_INFRA_NOOP_REASON_SUBSTRINGS = ("(time_budget_exhausted)",)
_NOT_INFRA_NOOP_MARKERS = ("soft_target_reached",)


def _engine_infra_noop_reason(compressor: Any) -> str:
    """The engine's no-op verdict for the pass just run, when it names an INFRA
    failure (dead summary-route circuit, or the hard foreground budget burned
    before writing a single leaf). ``""`` for every other verdict — including a
    ``soft_target_reached`` pacing stop and engines with no noop-reason telemetry
    (the built-in compressor): their unchanged transcripts stay ``no_progress``
    compressibility verdicts, which is the correct evidence for exhausting the
    budget.

    Read the PUBLIC ``last_compression_noop_reason`` property first: the lcm-x engine
    routes it through ``_bypass_compress_state()``, so it stays fresh under bypass
    sessions where the private attribute can be stale (engine.py's property exists
    for exactly that reason). The private attribute is the fallback for engines and
    test doubles that only carry the raw field."""
    reason = getattr(compressor, "last_compression_noop_reason", None)
    if not isinstance(reason, str) or not reason:
        reason = getattr(compressor, "_last_compression_noop_reason", None)
    if not isinstance(reason, str) or not reason:
        return ""
    if any(marker in reason for marker in _NOT_INFRA_NOOP_MARKERS):
        return ""
    if reason in _INFRA_NOOP_REASONS or any(s in reason for s in _INFRA_NOOP_REASON_SUBSTRINGS):
        return reason
    return ""


# Anti-deadlock valve (fleet incident 2026-11-29). The in-turn budget re-arm is gated
# on a COMPLETED compaction; a summarizer route that dies before ever succeeding
# leaves the per-turn budget capped and compaction permanently banned while the
# transcript climbs toward a provider 400. Sustained PROVIDER-CONFIRMED
# over-threshold pressure therefore hands the budget back on a cooldown cadence:
# throttled retries, never a total ban. Rough estimates never open the valve — the
# evidence bar matches the completed-compaction re-arm's.
_VALVE_OVER_THRESHOLD_CALLS = 3
_VALVE_REARM_COOLDOWN_SECONDS = 600.0


def compression_valve_rearm(agent: Any, *, over_threshold: bool, now: Optional[float] = None) -> bool:
    """True when a capped ``compression_attempts`` budget may be handed back, once per
    cooldown window. ``over_threshold`` must be provider-confirmed: a real prompt
    count at/over the threshold (turn usage) or a provider overflow rejection
    (turn_overflow). ``_VALVE_OVER_THRESHOLD_CALLS`` consecutive such calls open the
    valve; any under-threshold call resets the streak. Callers reset or bump their own
    attempt counter when this returns True."""
    import agent.conversation_compression as _pkg
    if not over_threshold:
        agent._compression_valve_streak = 0
        return False
    _streak = int(getattr(agent, "_compression_valve_streak", 0) or 0) + 1
    agent._compression_valve_streak = _streak
    if _streak < _VALVE_OVER_THRESHOLD_CALLS:
        return False
    _now = _pkg.time.monotonic() if now is None else now
    _last = getattr(agent, "_compression_valve_rearm_at", None)
    if isinstance(_last, (int, float)) and _now - _last < _VALVE_REARM_COOLDOWN_SECONDS:
        return False
    agent._compression_valve_rearm_at = _now
    agent._compression_valve_streak = 0
    return True


def should_valve_rearm_at_usage(
    agent: Any, *, compression_attempts: int, max_compression_attempts: int,
    prompt_tokens: int, threshold_tokens: int,
) -> bool:
    """Anti-deadlock valve viewed from usage accounting: the completed-compaction
    re-arm needs a compaction that SUCCEEDS, which a summary route that dies before
    ever succeeding cannot provide. The provider keeps pricing this context at/over
    the threshold, so hand the budget back on the valve's cooldown cadence —
    compaction may be throttled while context grows, never banned for the rest of
    the turn (fleet incident 2026-11-29: ten workers died 154K→200K in silence
    behind a capped budget)."""
    return (
        compression_attempts >= max_compression_attempts
        and bool(threshold_tokens)
        and compression_valve_rearm(agent, over_threshold=prompt_tokens >= threshold_tokens)
    )


def _mark_compression_blocked_transient(agent: Any, compressor: Any, reason: str) -> None:
    """Publish the transient-block signal when the active guard is transient.
    ``reason`` comes from ``_compression_block_reason`` or from the unchanged-transcript
    verdict in ``_candidate_rejected``: ``cooldown:*``, ``structural_backoff:*`` and
    ``summary_tool_unavailable:*`` are transient; ``ineffective`` stays unmarked."""
    if reason.startswith(_TRANSIENT_GUARD_PREFIXES):
        logger.info(
            "Transient compression block published (%s, session=%s, last failure: %s) — "
            "automatic passes defer and refund; /compress forces an immediate retry",
            reason,
            getattr(agent, "session_id", None) or "none",
            getattr(compressor, "_last_summary_error", None) or "unknown",
        )
        with contextlib.suppress(Exception):
            agent._compression_blocked_transient = reason
