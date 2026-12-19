"""Context compression: feasibility probe, warning replay, compress, image fix.

Thread-safety contract for extension points: with ``compression.context_timeout_seconds > 0`` (default) the whole pass, context engines and memory providers included, runs on a pooled daemon thread. Calls may arrive on any pooled thread (never rely on thread-affinity/locals); the message list is a private deep snapshot (in-place mutation is invisible to the live conversation unless the pass commits).
State is published ONLY on an admitted :class:`CompressionCommitFence` commit (work still running after a host timeout is discarded); one pass per session at a time (durable lock) but sessions run concurrently, so shared engines must be thread-safe.

``status.py`` — The text the fleet shows: compaction status markers and templates, retry and refusal notices, provenance tags.
``attempt_state.py`` — Who is running: compressor attempt-state fields, generation ownership, stale-attempt raises, cancellation-check install/clear.
``commit_fence.py`` — CompressionCommitFence: the admission gate that decides who may publish compression state onto the live session.
``progress_timeout.py`` — The pooled executor: admission, stall fingerprinting and backoff, fallback-chain retry, host-progress-timeout pass.
``guards.py`` — Persisted guards and transient blocks: timeout outcomes, infra-no-op classification, and the budget-refund re-arm valve.
``session_engine.py`` — Context-engine seams and rotation: rebind, adopt/recover of rotated sessions, lock holder, heartbeat and lease refresher.
``feasibility.py`` — Feasibility probe: whether the summary (aux) model can compress this conversation, and what happens to thresholds when it cannot.
``message_fidelity.py`` — Message fidelity of the compressed transcript: steer preservation, todo snapshots, skill-reload notice, user-turn anchors, scoped twins, engine notifications.
``lease.py`` — The one-pass durable session lease: acquire, contention sit-out, parent adoption and grown-parent takeover, pre-compress memory context.
``boundary.py`` — The compaction boundary: summary dispatch, todo fold, system-prompt rebuild, salvage, session carry-over, publishing the rotation, candidate rejection.
``commit.py`` — Committing a compaction: telemetry hold across the attempt, the commit outcome record, and publishing state under the fence.
``summary_phase.py`` — The summary call phase: _SummaryPhase and the call that produces the replacement transcript.
``entry.py`` — The entry point: compress_context, attempt bookkeeping, codex routing, main-credential refresh, start announcement.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import copy
import dataclasses
import inspect
import json
import logging
import math
import os
import time
import uuid
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from agent.auxiliary_client import AuxiliaryExplicitCancellation
from agent.context_compressor_summary import accepts_keyword_argument
from agent.context_engine import CompactionProgressText, automatic_compaction_status_message, sanitize_memory_context
from agent.conversation_compression_codex import _compress_context_via_codex_app_server
from agent.conversation_compression_deadline import resolve_context_compression_timeouts
from agent.conversation_compression_scaffolding import (
    _SYNTHETIC_USER_FLAGS, _message_text, is_user_role_scaffolding,
    _strip_stale_todo_snapshot, _strip_stale_todo_snapshot_from_row, _todo_snapshot_is_only_content,
    close_todo_snapshot, strip_stale_todo_snapshot_from_merge_prefix,
)
from agent.conversation_compression_telemetry import (
    _emit_aborted_attempt_telemetry, _emit_blocked_attempt_telemetry, _emit_bypassed_attempt_telemetry,
    _emit_compression_attempt_telemetry, _record_committed_attempt_effect, _snapshot_compression_effect_input,
)
from agent.memory_provider import PRE_COMPRESS_CHECKPOINT_API_VERSION
from storage_user_copy import error_type_name
from agent.model_metadata import estimate_messages_tokens_rough, estimate_request_tokens_rough
from agent.session_activity import ActivityProvenance, normalize_activity_provenance
from agent.usage_anchor import set_usage_anchor
from process_identity import holder_namespace_token
from session_rules.session_ids import new_session_id as mint_session_id
from agent.conversation_compression_watermark import held_archive_watermark, held_history_predates_commit
from agent.conversation_compression_store import (
    _active_watermark, _capture_authoritative_cooldown_under_lease, _parent_deliberately_ended, _read_conversation,
    _reopen_orphaned_parent, _rollback_durable_cooldown, _session_was_rotated_by_compression,
)
from agent.conversation_compression_checkpoint import _checkpoint_blocked, _checkpoint_incapable
from agent.conversation_compression_feasibility import lazy_compression_feasibility_check


logger = logging.getLogger(__name__)

from agent.conversation_compression.status import (
    _swallow,
    _TERMINAL_COMPRESSION_PROVENANCES,
    _SPLIT_FAILURE_COOLDOWN_SECONDS,
    COMPACTION_STATUS_MARKER,
    COMPACTION_STATUS,
    COMPACTION_HEARTBEAT_STATUS,
    COMPACTION_DONE_STATUS,
    _strip_marker_for_comparison,
    _emit_compaction_done,
    PRE_API_COMPRESSION_STATUS_TEMPLATE,
    PREFLIGHT_COMPRESSION_STATUS_TEMPLATE,
    IDLE_COMPACTION_STATUS_TEMPLATE,
    COMPRESSION_RETRY_TOO_LARGE_STATUS_TEMPLATE,
    COMPRESSION_RETRY_MESSAGES_STATUS_TEMPLATE,
    COMPRESSION_RETRY_TOKENS_STATUS_TEMPLATE,
    COMPRESSION_RETRY_CONTEXT_REDUCED_STATUS_TEMPLATE,
    COMPRESSION_REFUSED_WOULD_GROW_WARNING,
    CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE,
    ROUTINE_COMPRESSION_STATUS_SAMPLES,
    is_compaction_progress_status,
    compaction_status_kind,
    _refresh_agent_tool_definitions,
)
from agent.conversation_compression.attempt_state import (
    _COMPRESSOR_ATTEMPT_STATE_FIELDS,
    _COMPRESSOR_COOLDOWN_STATE_FIELDS,
    _snapshot_compressor_attempt_state,
    _COMPRESSOR_ATTEMPT_LOCK,
    _COMPRESSOR_ATTEMPT_GENERATION,
    _compressor_attempt_serial_lock,
    _claim_compressor_attempt,
    _compressor_attempt_is_current,
    _mark_compressor_working_attempt,
    _raise_if_stale_attempt,
    _caller_attempt_is_current,
    _working_attempt_is_current,
    _install_compression_cancelled_check,
    _clear_compression_cancelled_check_if_owner,
    _restore_compressor_attempt_state,
)
from agent.conversation_compression.commit_fence import (
    CompressionCommitFence,
)
from agent.conversation_compression.progress_timeout import (
    STALL_INTERRUPTED_FAILURE_CLASS,
    _compress_timeout_executor_lock,
    _COMMIT_OVERRUN_WAIT_SLICE_SECONDS,
    _CANCELLED_WORKER_TEARDOWN_GRACE_SECONDS,
    _join_cancelled_worker,
    _COMPRESS_EXECUTOR_MAX_WORKERS,
    _compress_admission_lock,
    _try_admit_compression_job,
    _release_compression_admission,
    _get_compress_timeout_executor,
    compression_attempt_stalled,
    _stall_source_fingerprint,
    _record_stall_interrupted_backoff,
    resolve_compression_fallback_route,
    _stall_retry_routes,
    _prior_timeout_failures,
    request_exceeds_model_window,
    _retry_compression_on_fallback_chain,
    _run_pinned_compression_retry,
    _await_worker_within_budget,
    _await_in_flight_commit,
    _cancel_or_join_worker,
    _release_cancelled_worker,
    run_compress_context_with_progress_timeout,
)
from agent.conversation_compression.guards import (
    _refresh_persisted_compression_guards,
    _existing_system_prompt,
    _restore_messages_snapshot,
    _restore_prune_rearm_tokens,
    compression_skipped_due_to_lock,
    _get_context_compression_timeout_state,
    _set_context_compression_timeout_outcome,
    reset_context_compression_timeout_outcome,
    mark_context_compression_timed_out,
    context_compression_timed_out,
    _automatic_compression_gate_blocks,
    compression_blocked_transiently,
    _TRANSIENT_GUARD_PREFIXES,
    _INFRA_NOOP_REASONS,
    _INFRA_NOOP_REASON_SUBSTRINGS,
    _NOT_INFRA_NOOP_MARKERS,
    _engine_infra_noop_reason,
    _VALVE_OVER_THRESHOLD_CALLS,
    _VALVE_REARM_COOLDOWN_SECONDS,
    compression_valve_rearm,
    should_valve_rearm_at_usage,
    _mark_compression_blocked_transient,
)
from agent.conversation_compression.session_engine import (
    _rebind_session_context,
    context_engine_persistence,
    context_engine_session_db,
    close_context_engine_session_db,
    _adopt_live_compression_child,
    recover_rotated_compression_session,
    _compression_lock_holder,
    _supported_compression_kwargs,
    _CompressionActivityHeartbeat,
    _direct_messages_for_pre_compress_memory,
    _CompressionLockLeaseRefresher,
)
from agent.conversation_compression.feasibility import (
    _emit_feasibility_notice,
    _lower_threshold_to_aux_context,
    _aux_inherits_main_route,
    _configured_compression_context_length,
    _configured_custom_providers,
    check_compression_model_feasibility,
    replay_compression_warning,
)
from agent.conversation_compression.message_fidelity import (
    conversation_history_after_compression,
    _is_real_user_message,
    _STEER_FALLBACK_OPEN,
    _STEER_FALLBACK_CLOSE,
    _steer_markers,
    _message_contains_busy_steer,
    _extract_steer_text_from_message,
    _compressed_has_busy_steer,
    _replace_message_content,
    _PRUNED_SKILL_RELOAD_NOTICE_HEADER,
    _pruned_skill_reload_notice,
    _merge_anchor_into_user_message,
    CompressedUserTurnOutcome,
    _insert_real_user_anchor,
    _ensure_compressed_has_user_turn,
    _messages_match_scoped_identity,
    _stamp_scoped_twins,
    _PENDING_CONTEXT_ENGINE_NOTIFICATION,
    _hand_off_metrics_segment,
    _notify_context_engine_compression_complete,
    _queue_context_engine_compression_notification,
    finalize_context_engine_compression_notification,
)
from agent.conversation_compression.lease import (
    _CompactionLifecycle,
    _CompressionLease,
    _release_compression_lock,
    _resolve_lock_api,
    _abort_lease,
    _try_acquire_durable_lock,
    _sit_out_lock_contention,
    _acquire_compression_lease,
    _adopt_if_parent_rotated,
    _adopt_grown_durable_parent,
    _pre_compress_memory_context,
)
from agent.conversation_compression.boundary import (
    _resolve_compress_call,
    _run_summary_dispatch,
    _fold_todo_snapshot,
    _rebuild_system_prompt_at_boundary,
    _salvage_or_refuse_grown_transcript,
    _carry_session_state_to_child,
    _compression_child_source,
    _publish_rotated_compaction,
    _warn_summary_or_aux_fallback,
    _reset_read_dedup_caches,
    _finish_compaction_boundary,
    _candidate_rejected,
)
from agent.conversation_compression.commit import (
    _CommitOutcome,
    _held_watermark,
    _ATTEMPT_TELEMETRY_FIELDS,
    _hold_attempt_telemetry,
    _commit_compaction,
)
from agent.conversation_compression.summary_phase import (
    _SummaryPhase,
    _run_summary_phase,
)
from agent.conversation_compression.entry import (
    _Attempt,
    _begin_compression_attempt,
    _route_codex_compaction,
    _refresh_main_credential,
    _announce_compression_start,
    compress_context,
)

from agent.conversation_compression import progress_timeout
# Mutable module state: the owning module rebinds these names with `global` at runtime,
# so a re-export binding would freeze the import-time value. Delegate every read (PEP 562);
# deliberately NOT cached — unlike the tools/connectors facade, this view must stay live.
_LIVE_STATE: dict[str, Any] = {'_compress_admitted_count': progress_timeout, '_compress_timeout_executor': progress_timeout}


def __getattr__(name: str):
    """Resolve the live value of module state its owner rebinds at runtime (PEP 562)."""
    owner = _LIVE_STATE.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(owner, name)


__all__ = [
    "COMPACTION_DONE_STATUS",
    "COMPACTION_HEARTBEAT_STATUS",
    "COMPACTION_STATUS",
    "COMPACTION_STATUS_MARKER",
    "check_compression_model_feasibility",
    "compaction_status_kind",
    "compress_context",
    "is_compaction_progress_status",
    "replay_compression_warning",
]
