"""The entry point: compress_context, attempt bookkeeping, codex routing, main-credential refresh, start announcement."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import uuid
from typing import Any, Callable, Optional
from agent.conversation_compression_codex import _compress_context_via_codex_app_server
from agent.conversation_compression_telemetry import (
    _emit_aborted_attempt_telemetry, _emit_blocked_attempt_telemetry, _emit_bypassed_attempt_telemetry,
    _emit_compression_attempt_telemetry, _record_committed_attempt_effect, _snapshot_compression_effect_input,
)
from agent.conversation_compression_store import _capture_authoritative_cooldown_under_lease
from agent.conversation_compression_checkpoint import _checkpoint_blocked
from agent.conversation_compression_watermark import held_history_predates_commit
from agent.conversation_compression_feasibility import lazy_compression_feasibility_check
logger = logging.getLogger("agent.conversation_compression")
from agent.conversation_compression.attempt_state import (
    _snapshot_compressor_attempt_state,
    _claim_compressor_attempt,
    _restore_compressor_attempt_state,
)
from agent.conversation_compression.boundary import (
    _fold_todo_snapshot,
    _rebuild_system_prompt_at_boundary,
    _warn_summary_or_aux_fallback,
    _finish_compaction_boundary,
    _candidate_rejected,
)
from agent.conversation_compression.commit import (
    _commit_compaction,
)
from agent.conversation_compression.guards import (
    _existing_system_prompt,
    _restore_messages_snapshot,
    _automatic_compression_gate_blocks,
)
from agent.conversation_compression.lease import (
    _CompactionLifecycle,
    _acquire_compression_lease,
    _adopt_if_parent_rotated,
)
from agent.conversation_compression.message_fidelity import (
    _ensure_compressed_has_user_turn,
    _PENDING_CONTEXT_ENGINE_NOTIFICATION,
)
from agent.conversation_compression.progress_timeout import (
    STALL_INTERRUPTED_FAILURE_CLASS,
    _record_stall_interrupted_backoff,
)
from agent.conversation_compression.status import (
    _swallow,
    COMPACTION_STATUS,
)
from agent.conversation_compression.summary_phase import (
    _run_summary_phase,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.conversation_compression.commit_fence import (
        CompressionCommitFence,
    )
@dataclasses.dataclass
class _Attempt:
    """Per-attempt ownership state threaded through the compress_context phases."""

    snapshot: dict
    generation: int
    started_at: float
    # This attempt's id, start session and trigger. Its emits pass it explicitly: the agent's copy is replaced
    # when a stall fallback begins while this attempt is still unwinding.
    seed: dict[str, Any]
    durable_cooldown_authoritative: Optional[bool] = None
    durable_cooldown_state: Optional[dict[str, Any]] = None

    def restore_compressor(self, compressor: Any) -> None:
        """Roll the compressor back to this attempt's snapshot (durable cooldown included)."""
        _restore_compressor_attempt_state(
            compressor, self.snapshot, durable_cooldown_authoritative=self.durable_cooldown_authoritative,
            durable_cooldown_state=self.durable_cooldown_state, attempt_generation=self.generation,
        )


def _begin_compression_attempt(
    agent: Any, *, force: bool, defer_notification: bool, trigger: Optional[str] = None,
    approx_tokens: Optional[int] = None, overflow_reason: Optional[str] = None,
) -> _Attempt:
    """Snapshot + claim the compressor, reset per-attempt agent signals, build this attempt's telemetry seed
    (written to the compressor only at dispatch, in ``_run_summary_phase``).
    The claim stops a late-unwinding sibling (stall-fallback overlap) from restoring its snapshot over ours or
    clearing our cancellation consult. Signals are cleared at the VERY TOP, before codex/breaker
    early-returns, so a stale value cannot make a later no-op look like lock contention;
    ``_last_compression_attempt_in_place=None`` means aborted/no boundary for
    ``conversation_history_after_compression()``."""
    import agent.conversation_compression as _pkg
    snapshot = _snapshot_compressor_attempt_state(agent.context_compressor)
    generation = _claim_compressor_attempt(agent.context_compressor)
    if defer_notification and callable(getattr(agent, _PENDING_CONTEXT_ENGINE_NOTIFICATION, None)):
        raise RuntimeError("a compression notification is already pending")
    agent._last_compression_attempt_recorded = True
    agent._last_compression_attempt_in_place = None
    agent._compression_skipped_due_to_lock = None
    # Clear the lock-skip signal at the VERY TOP, before the codex route and the breaker gates below can
    # early-return (per-attempt state rule, #58630/#69853). A stale ``True``/holder value from a prior
    # lock-skip must never make a later breaker/codex no-op look like lock contention to the automatic-path
    # consumers (compression_deferred, #49874) — the second clear before lock acquisition below stays for
    # the same reason it was added in #69870 and is simply idempotent now.
    # Transient-block signal (#97488): cleared with the same per-attempt rule; set by the breaker gates
    # below when a TRANSIENT guard (cooldown / structural backoff) no-ops this pass.
    agent._compression_blocked_transient = None
    started_at = _pkg.time.monotonic()
    attempt_id = uuid.uuid4().hex
    trigger = trigger or ("manual" if force else "auto")
    seed = {
        "attempt_id": attempt_id, "session_id": getattr(agent, "session_id", None) or "", "trigger_source": trigger,
        "overflow_reason": overflow_reason,
    }
    with contextlib.suppress(Exception):
        agent._compression_attempt_id = attempt_id
        from hermes_cli.observability.shared_metrics_events import begin_compression_attempt

        begin_compression_attempt(trigger, approx_tokens or getattr(agent.context_compressor, "last_prompt_tokens", None))
    return _Attempt(snapshot, generation, started_at, seed)


def _route_codex_compaction(
    agent: Any, messages: list, system_message: str, *, commit_fence: Optional[CompressionCommitFence],
    attempt: _Attempt, approx_tokens: Optional[int], task_id: str, force: bool,
) -> tuple[list, str]:
    """Codex owns the real thread: run its own compact under the commit fence bracket."""
    if commit_fence is not None and not commit_fence.begin_commit(getattr(agent, "_hard_interrupt_requested", None)):
        attempt.restore_compressor(agent.context_compressor)
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="aborted", failure_class="commit_fence_cancelled",
            approx_tokens=approx_tokens, route="codex_app_server", attempt_seed=attempt.seed,
        )
        return messages, _existing_system_prompt(agent, system_message)
    try:
        return _compress_context_via_codex_app_server(
            agent, messages, system_message, approx_tokens=approx_tokens, task_id=task_id, force=force,
            started_at=attempt.started_at, attempt_seed=attempt.seed,
        )
    finally:
        if commit_fence is not None:
            commit_fence.finish_commit()


def _refresh_main_credential(agent: Any) -> None:
    """Re-resolve a rotating Anthropic OAuth token, then hand the compressor the agent's live key (#138469)."""
    refresh = getattr(agent, "_try_refresh_anthropic_client_credentials", None)
    if getattr(agent, "api_mode", None) == "anthropic_messages" and callable(refresh):
        with _swallow("pre-compression credential refresh failed: %s"):
            refresh()
    if callable(adopt := getattr(getattr(agent, "context_compressor", None), "adopt_main_credential", None)):
        adopt(agent)


def _announce_compression_start(
    agent: Any, *, message_count: int, approx_tokens: Optional[int], focus_topic: Optional[str], force: bool
) -> _CompactionLifecycle:
    """Log the attempt, emit the (engine-customisable) compacting status, return the lifecycle."""
    import agent.conversation_compression as _pkg
    logger.info(
        "context compression started: session=%s messages=%d tokens=~%s model=%s focus=%r", agent.session_id or "none",
        message_count, f"{approx_tokens:,}" if approx_tokens else "unknown", agent.model, focus_topic,
    )
    status = COMPACTION_STATUS
    if not force:
        status = _pkg.automatic_compaction_status_message(
            agent.context_compressor, phase="compress", default_message=status, approx_tokens=approx_tokens,
            message_count=message_count, model=agent.model, focus_topic=focus_topic,
        )
    if status:
        agent._emit_status(status)
    return _CompactionLifecycle(agent, bool(status))


def compress_context(
    agent: Any, messages: list, system_message: str, *, approx_tokens: Optional[int] = None,
    task_id: str = "default", focus_topic: Optional[str] = None, force: bool = False,
    bypass_cooldown: bool = False, defer_context_engine_notification: bool = False,
    commit_fence: Optional[CompressionCommitFence] = None, verbatim_tail: Optional[list] = None,
    trigger: Optional[str] = None, snapshot_is_current: Optional[Callable[[], bool]] = None,
    overflow_reason: Optional[str] = None,
) -> tuple[list, str]:
    """Compress conversation context and split the session in SQLite.
    ``force`` (manual /compress) clears the summary-failure cooldown; ``bypass_cooldown`` (provider-proven
    overflow) skips it once, breakers still apply. ``commit_fence`` stops a timed-out worker mutating session
    state. Returns ``(messages, system_prompt)``; on abort input is unchanged, NOT split.

    Args: agent: The owning :class:`AIAgent`. messages: Current message history (will be summarised).
    system_message: Current system prompt; used when compression needs a rebuilt cached prompt.
    approx_tokens: Pre-compression token estimate, logged for ops. task_id: Tool task scope (used for
    clearing file-read dedup state). focus_topic: Optional focus string for guided compression — the
    summariser will prioritise preserving information related to this topic. Inspired by Claude Code's
    ``/compact <focus>``. force: If True, bypass any active summary-failure cooldown. Set by the manual
    ``/compress`` slash command so users can retry immediately after an auto-compress abort. Auto-compress
    callers use the default ``False``. bypass_cooldown: If True, the automatic breaker gates ignore ONLY the
    summary-failure cooldown for this attempt (#100661). Set by the provider-proven overflow recovery path:
    the provider already rejected the request, so deferring until the cooldown lapses wedges the session.
    Unlike ``force`` it does not clear the cooldown, and the ineffective/structural breakers still apply; a
    failed attempt records its cooldown normally. defer_context_engine_notification: Delay the existing
    context-engine hook until a manual host commits its outer history transaction. commit_fence: Optional
    cooperative fence for executor callers that may time out. It prevents a late worker from mutating
    session state after its caller has moved on. verbatim_tail: The exchanges ``/compress here N`` keeps
    after ``messages``; an in-place commit stores them after the compacted head and returns head + tail.
    trigger: Why this attempt runs (``"overflow"``, ``"pre_api"``, ``"post_tool"``, ``"idle"``, ...); defaults
    to manual/auto from ``force``. Feeds attempt telemetry only; shared metrics bucket it coarsely.
    snapshot_is_current: Optional host snapshot validation after durable lease admission. This protects
    edits completed before admission; it is not a substitute for the host's final publication fence.
    overflow_reason: The error classifier's reason for the provider rejection an ``"overflow"`` attempt
    recovers from (``"context_overflow"``, ``"payload_too_large"``, ``"long_context_tier"``). Telemetry only.
    """
    attempt = _begin_compression_attempt(
        agent, force=force, defer_notification=defer_context_engine_notification, trigger=trigger,
        approx_tokens=approx_tokens, overflow_reason=overflow_reason,
    )

    # Codex owns the real thread; route compaction to its own compact (config
    # compression.codex_app_server_auto). Memory handoff is Hermes-only: no native
    # summary prompt to inject into. `is True`: MagicMock attributes are truthy.
    checkpoint_required = getattr(agent, "compression_checkpoint_required", False) is True
    if getattr(agent, "api_mode", None) == "codex_app_server":
        if checkpoint_required:
            blocked = _checkpoint_blocked(
                "codex_app_server owns the authoritative thread and does not expose a truthful pre-compaction transcript boundary"
            )
            _emit_bypassed_attempt_telemetry(
                agent, attempt.started_at, commit_status="aborted", failure_class=f"exception:{type(blocked).__name__}",
                approx_tokens=approx_tokens, route="codex_app_server", attempt_seed=attempt.seed,
            )
            raise blocked
        return _route_codex_compaction(
            agent, messages, system_message, commit_fence=commit_fence, attempt=attempt, approx_tokens=approx_tokens,
            task_id=task_id, force=force,
        )

    # All automatic entrypoints honor compressor cooldown/breaker state; hygiene's
    # fresh AIAgent loads the persisted streak via bind_session_state() first.
    if not force and (block_reason := _automatic_compression_gate_blocks(agent, bypass_cooldown)):
        _emit_blocked_attempt_telemetry(agent, attempt.started_at, approx_tokens, attempt.seed, block_reason)
        return messages, _existing_system_prompt(agent, system_message)

    _pre_msg_count = len(messages)
    # In-place keeps the SAME session_id (no rotation/child/renumber/re-sync). A
    # missing attribute must default True, not rotation, which can wedge sessions.
    in_place = bool(getattr(agent, "compression_in_place", True))
    # Announce BEFORE the lazy feasibility probe: its live catalog / provider lookups are
    # network-bound (connect timeouts stack up through proxies), and until this status lands
    # the Desktop working row is a bare spinner with no "Summarizing thread" label (#111294).
    lifecycle = _announce_compression_start(
        agent, message_count=_pre_msg_count, approx_tokens=approx_tokens, focus_topic=focus_topic, force=force
    )
    # After the announce: an expired token's refresh is a blocking network call. Before the probe and summary call.
    _refresh_main_credential(agent)
    # Lazy feasibility probe (~400ms cold) on first attempt, not __init__; it sets
    # _compression_warning so status replay still surfaces the warning. Marked checked
    # only after the probe completes (transient failures are swallowed inside). A hard
    # rejection propagates; retire the announced phase first so the client is not left compacting.
    try:
        lazy_compression_feasibility_check(agent)
    except Exception:
        lifecycle.complete(force_terminal=True)
        raise
    lease, _abort_prompt = _acquire_compression_lease(
        agent, commit_fence=commit_fence, lifecycle=lifecycle, system_message=system_message,
        approx_tokens=approx_tokens, attempt=attempt,
    )
    if lease is None:
        return messages, _abort_prompt if _abort_prompt is not None else system_message

    # Publish the holder-qualified release hook before a timeout can win the
    # fence. If no durable lock was acquired there is no hook to publish.
    lease.finish_lock_setup()
    try:
        current = snapshot_is_current is None or snapshot_is_current()
    except BaseException:
        lease.release()
        raise
    # A rotated parent adopts its live child; a contender queued behind a committed compaction holds pre-commit history (#134239).
    _adopted = current and _adopt_if_parent_rotated(agent, lease, messages, system_message, attempt=attempt, approx_tokens=approx_tokens)
    if _adopted:
        return _adopted
    if not current or (in_place and held_history_predates_commit(
            lease.sid, messages, verbatim_tail, persistence=lease.store)):
        _emit_aborted_attempt_telemetry(agent, attempt.started_at, "snapshot_stale", attempt.seed)
        lease.release()
        return messages, _existing_system_prompt(agent, system_message)

    # Snapshot durable cooldown only once we own the lease. Runs for force=True
    # too but skips the automatic breaker gate: manual compression retries now.
    attempt.durable_cooldown_authoritative, attempt.durable_cooldown_state = (
        _capture_authoritative_cooldown_under_lease(agent.context_compressor, attempt.snapshot)
    )
    if attempt.durable_cooldown_authoritative is False:
        # Durable cooldown read failed under a built-in compressor: force=True could
        # clear an unknown newer row before cancellation could restore it. Abort.
        lease.release()
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="aborted", failure_class="cooldown_state_unreadable",
            approx_tokens=approx_tokens, attempt_seed=attempt.seed,
        )
        return messages, _existing_system_prompt(agent, system_message)

    # Another path may have compacted this session in place since construction;
    # re-read breaker state under the lock, not the bind_session_state() snapshot.
    block_reason = None if force else _automatic_compression_gate_blocks(agent, bypass_cooldown, include_cooldown=False)
    if block_reason:
        lease.release()
        _emit_blocked_attempt_telemetry(agent, attempt.started_at, approx_tokens, attempt.seed, block_reason)
        return messages, _existing_system_prompt(agent, system_message)

    # Interrupts/redirects must not tear a summary in half. Use the explicit stop
    # Event (message fields race) + fence timeout so pool slots free promptly.
    # Explicit stop surfaces set a separate Event atomically; never infer cause from the racy message
    # fields. A host timeout also cancels the attempt's commit fence. Feed BOTH into the protected
    # auxiliary-call seam so the compression owner unwinds promptly while an isolated provider stream
    # finishes or closes in its daemon worker. Otherwise four timed-out streams retain all four shared
    # compression-pool slots until the auxiliary stream's longer absolute ceiling expires. See #23975.
    _hard_cancel_event = getattr(agent, "_hard_interrupt_requested", None)
    phase = _run_summary_phase(
        agent, messages, lease=lease, in_place=in_place, checkpoint_required=checkpoint_required,
        approx_tokens=approx_tokens, focus_topic=focus_topic, force=force, bypass_cooldown=bypass_cooldown,
        commit_fence=commit_fence, hard_cancel_event=_hard_cancel_event, system_message=system_message, attempt=attempt,
    )
    if phase.abort_prompt is not None:
        return phase.messages, phase.abort_prompt
    messages, compressed = phase.messages, phase.compressed
    messages_before_compression = phase.messages_before_compression
    approx_tokens, _pre_msg_count = phase.approx_tokens, phase.pre_msg_count
    effect_messages_before = _snapshot_compression_effect_input(messages_before_compression, verbatim_tail)
    _commit_fence_entered = False
    try:
        # Capture the verdict before rotation callbacks reset compressor fields on rebind.
        _compression_made_progress, _compression_used_fallback, _compression_feasibility_skip = (
            bool(getattr(agent.context_compressor, name, False))
            for name in ("_last_compression_made_progress", "_last_summary_fallback_used", "_last_feasibility_skip")
        )
        if _candidate_rejected(
            agent, compressed, messages, messages_before_compression, attempt=attempt,
        ):
            # Engines may mutate their input in place; a refused candidate must not leak that mutation.
            _restore_messages_snapshot(messages, messages_before_compression)
            return messages, _existing_system_prompt(agent, system_message)
        if commit_fence is not None:
            _commit_fence_entered = commit_fence.begin_commit(_hard_cancel_event)
            if not _commit_fence_entered:
                attempt.restore_compressor(agent.context_compressor)
                _restore_messages_snapshot(messages, messages_before_compression)
                logger.info(
                    "Compression commit cancelled before session mutation (session=%s).", agent.session_id or "none"
                )
                agent._last_compaction_in_place = False
                _stall_backoff = _record_stall_interrupted_backoff(
                    agent, commit_fence=commit_fence, started_at=attempt.started_at, messages=messages,
                    approx_tokens=approx_tokens,
                )
                _existing_sp = _existing_system_prompt(agent, system_message)
                _emit_aborted_attempt_telemetry(
                    agent, attempt.started_at,
                    STALL_INTERRUPTED_FAILURE_CLASS if _stall_backoff else "commit_fence_cancelled", attempt.seed,
                )
                return messages, _existing_sp
        _warn_summary_or_aux_fallback(agent)
        # A just-delivered reply the engine folded away must stay live or the
        # next render drops it from the surface (#118900). It runs FIRST: the
        # todo fold rewrites the trailing user row, and both later passes place themselves around the tail, so the
        # reply has to be back in its chronological slot before they look.
        from agent.conversation_compression_reply_anchor import _ensure_compressed_keeps_last_assistant_reply

        # `/compress here N` hands only the HEAD in as `messages` and carries the kept tail
        # separately: the head's last assistant is an OLD reply the user explicitly asked to
        # fold, not the just-delivered one (which lives in the verbatim tail), so the guard
        # must not undo the compression it was asked for.
        reinserted_reply = None if verbatim_tail else _ensure_compressed_keeps_last_assistant_reply(
            messages, compressed, session_id=agent.session_id,
        )
        if reinserted_reply is not None:
            logger.info(
                "Compression: engine folded away the just-delivered assistant reply; reinserted it into the "
                "active set (session=%s).", agent.session_id or "none",
            )
        _fold_todo_snapshot(agent, compressed)
        compressed_user_turn_outcome = _ensure_compressed_has_user_turn(messages, compressed)
        new_system_prompt = _rebuild_system_prompt_at_boundary(agent, system_message)
        commit = _commit_compaction(
            agent, messages, compressed, in_place=in_place, lease=lease, new_system_prompt=new_system_prompt,
            system_message=system_message, compressed_user_turn_outcome=compressed_user_turn_outcome,
            messages_before_compression=messages_before_compression, made_progress=_compression_made_progress,
            attempt=attempt, verbatim_tail=verbatim_tail,
            # The reinserted copy keeps the original's _row_id/timestamp (production flush stamps
            # both); carry exactly that one row so the commit rewinds the durable original instead
            # of archiving it compacted=1 next to a fresh twin (display would show it twice). The
            # todo fold / user-anchor rows above keep their own class and are not carried.
            carried_messages=[reinserted_reply] if reinserted_reply is not None else None,
        )
        if commit.refused_prompt is not None:
            _restore_messages_snapshot(messages, messages_before_compression)
            return messages, commit.refused_prompt
        compressed = commit.compressed
        split_status = commit.split_status
        _compressed_est = _finish_compaction_boundary(
            agent, compressed, new_system_prompt=new_system_prompt, old_session_id=commit.old_session_id,
            in_place=in_place, compacted_in_place=commit.compacted_in_place,
            session_commit_succeeded=commit.session_commit_succeeded,
            defer_context_engine_notification=defer_context_engine_notification,
            compression_made_progress=commit.made_progress, compression_used_fallback=_compression_used_fallback,
            compression_feasibility_skip=_compression_feasibility_skip, task_id=task_id,
        )
        logger.info(
            "context compression done: session=%s messages=%d->%d rough_tokens=~%s awaiting_real_usage=true",
            agent.session_id or "none", _pre_msg_count, len(compressed), f"{_compressed_est:,}",
        )
        lifecycle.commit_status = (
            "committed" if split_status in {"not_applicable", "in_place_committed", "rotated_committed"} else "aborted"
        )
        # A rewrite that survived a later bookkeeping failure is still what the model sees: count it as saved.
        rewritten = commit.compacted_in_place or compressed is not messages
        if rewritten or lifecycle.commit_status == "committed":
            _record_committed_attempt_effect(agent, effect_messages_before, compressed, verbatim_tail, split_status)
        _emit_compression_attempt_telemetry(
            agent, started_at=attempt.started_at, commit_status=lifecycle.commit_status, split_status=split_status,
            failure_class=("session_split_failed" if split_status in {"failed_not_indexed", "aborted"} else None),
            commit_started_at=commit.commit_started_at, attempt_seed=attempt.seed, history_rewritten=rewritten,
        )
        return compressed, new_system_prompt
    finally:
        # Release the old lock after rotation bookkeeping so a waking contender sees the new session id.
        try:
            lease.release()
        finally:
            if _commit_fence_entered:
                commit_fence.finish_commit()
