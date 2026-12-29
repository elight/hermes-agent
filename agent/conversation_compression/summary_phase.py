"""The summary call phase: _SummaryPhase and the call that produces the replacement transcript."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
from typing import Any, Optional
from agent.auxiliary_client import AuxiliaryExplicitCancellation
from agent.conversation_compression_telemetry import _emit_aborted_attempt_telemetry
from agent.session_activity import compaction_persists_session_activity
from storage_user_copy import error_type_name
from agent.conversation_compression.boundary import (
    _resolve_compress_call,
    _run_summary_dispatch,
)
from agent.conversation_compression.commit import (
    _ATTEMPT_TELEMETRY_FIELDS,
)
from agent.conversation_compression.guards import (
    _existing_system_prompt,
    _restore_messages_snapshot,
)
from agent.conversation_compression.lease import (
    _adopt_grown_durable_parent,
    _pre_compress_memory_context,
)
from agent.conversation_compression.progress_timeout import (
    STALL_INTERRUPTED_FAILURE_CLASS,
    _record_stall_interrupted_backoff,
)
from agent.conversation_compression.session_engine import (
    _CompressionActivityHeartbeat,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.conversation_compression.commit_fence import (
        CompressionCommitFence,
    )
    from agent.conversation_compression.entry import (
        _Attempt,
    )
    from agent.conversation_compression.lease import (
        _CompressionLease,
    )
@dataclasses.dataclass
class _SummaryPhase:
    """Outcome of the summary phase; ``abort_prompt`` set means hand ``messages`` back."""

    messages: list
    compressed: Any = None
    messages_before_compression: Optional[list] = None
    approx_tokens: Optional[int] = None
    pre_msg_count: int = 0
    abort_prompt: Optional[str] = None


def _run_summary_phase(
    agent: Any, messages: list, *, lease: _CompressionLease, in_place: bool, checkpoint_required: bool,
    approx_tokens: Optional[int], focus_topic: Optional[str], force: bool, bypass_cooldown: bool,
    commit_fence: Optional[CompressionCommitFence], hard_cancel_event: Any, system_message: str,
    attempt: _Attempt,
) -> _SummaryPhase:
    """Adopt a grown durable parent, gather memory context and run the summarizer.
    A hard cancel restores the compressor snapshot + live list, records a stall backoff while the lease is
    still held, and aborts; any other failure restores the live list, releases the lease and re-raises."""
    pre_msg_count = len(messages)
    _activity_heartbeat: Optional[_CompressionActivityHeartbeat] = None
    messages_before_compression = None

    def _stop_heartbeat(desc: str) -> None:
        nonlocal _activity_heartbeat
        if _activity_heartbeat is not None:
            _activity_heartbeat.stop(desc)
            _activity_heartbeat = None

    try:
        lease.start_refresher()
        if not in_place:
            _adopted_parent = _adopt_grown_durable_parent(agent, lease, messages)
            if _adopted_parent is not None:
                messages = _adopted_parent
                pre_msg_count = len(messages)
                # Estimate was for the stale snapshot; force re-derivation from adopted rows.
                approx_tokens = 0
                # Adopted list is fully durable: re-anchor persist idx at the end so the post-
                # compression flush skips it; run_agent marker sync realigns _session_messages.
                agent._persist_user_message_idx = len(messages)
        memory_context = _pre_compress_memory_context(agent, messages, checkpoint_required)
        compress_fn, compress_kwargs = _resolve_compress_call(
            agent, approx_tokens=approx_tokens, focus_topic=focus_topic, force=force, memory_context=memory_context,
            bypass_cooldown=bypass_cooldown,
        )
        messages_before_compression = copy.deepcopy(messages)
        _activity_heartbeat = _CompressionActivityHeartbeat(
            agent, commit_fence=commit_fence, emit_client_status=lease.status_emitted,
            persist_activity=compaction_persists_session_activity(agent, attempt.seed.get("trigger_source"))).start()
        # Start this attempt's telemetry clean (#118580) only now, under the lease: done at entry, a call that stops
        # at a gate or the lease erased a running attempt's record and seed.
        for _name, _value in zip(_ATTEMPT_TELEMETRY_FIELDS, (None, None, dict(attempt.seed))):
            with contextlib.suppress(Exception):
                setattr(agent.context_compressor, _name, _value)
        compressed = _run_summary_dispatch(
            agent, messages, compress_fn, compress_kwargs, commit_fence=commit_fence,
            attempt_generation=attempt.generation, hard_cancel_event=hard_cancel_event,
        )
    except AuxiliaryExplicitCancellation:
        try:
            attempt.restore_compressor(agent.context_compressor)
        except BaseException as _rollback_exc:
            # Compensation failure must surface, but it must not strand the
            # session lease or retain an in-memory transcript mutation.
            _restore_messages_snapshot(messages, messages_before_compression)
            _stop_heartbeat("context compression rollback failed")
            lease.release()
            _emit_aborted_attempt_telemetry(
                agent, attempt.started_at, f"rollback:{type(_rollback_exc).__name__}", attempt.seed
            )
            raise
        _restore_messages_snapshot(messages, messages_before_compression)
        # Record after restore so rollback cannot wipe a stall backoff, and
        # while the lease is still held so the next turn cannot race it.
        _stall_backoff = _record_stall_interrupted_backoff(
            agent, commit_fence=commit_fence, started_at=attempt.started_at, messages=messages,
            approx_tokens=approx_tokens,
        )
        _stop_heartbeat("context compression cancelled")
        lease.release()
        # Only the user's stop is ``explicit_interrupt`` (counted skipped); a host timeout cancels the fence
        # without setting the stop event, and that is a real failure (hygiene 30 s budget, 600 s ceiling).
        _host_cancel = commit_fence is not None and commit_fence.is_cancelled and not (
            hard_cancel_event is not None and hard_cancel_event.is_set()
        )
        _emit_aborted_attempt_telemetry(
            agent, attempt.started_at,
            STALL_INTERRUPTED_FAILURE_CLASS if _stall_backoff
            else "commit_fence_cancelled" if _host_cancel else "explicit_interrupt", attempt.seed,
        )
        return _SummaryPhase(messages=messages, abort_prompt=_existing_system_prompt(agent, system_message))
    except BaseException as _compress_exc:
        _restore_messages_snapshot(messages, messages_before_compression)
        _stop_heartbeat("context compression failed")
        lease.release()
        _emit_aborted_attempt_telemetry(
            agent, attempt.started_at, f"exception:{error_type_name(_compress_exc)}", attempt.seed
        )
        raise
    finally:
        _stop_heartbeat("context compression completed")
    return _SummaryPhase(
        messages=messages, compressed=compressed, messages_before_compression=messages_before_compression,
        approx_tokens=approx_tokens, pre_msg_count=pre_msg_count,
    )
