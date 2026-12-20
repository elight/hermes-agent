"""The compaction boundary: summary dispatch, todo fold, system-prompt rebuild, salvage, session carry-over, publishing the rotation, candidate rejection."""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Callable, Optional
from agent.auxiliary_client import AuxiliaryExplicitCancellation
from agent.conversation_compression_scaffolding import (
    _message_text, _strip_stale_todo_snapshot, _strip_stale_todo_snapshot_from_row,
    _todo_snapshot_is_only_content, close_todo_snapshot, strip_stale_todo_snapshot_from_merge_prefix,
)
from agent.conversation_compression_telemetry import _emit_aborted_attempt_telemetry
from agent.model_metadata import estimate_messages_tokens_rough
from agent.usage_anchor import set_usage_anchor
from session_rules.session_ids import new_session_id as mint_session_id
from agent.conversation_compression_store import _active_watermark
logger = logging.getLogger("agent.conversation_compression")
from agent.conversation_compression.attempt_state import (
    _COMPRESSOR_ATTEMPT_GENERATION,
    _mark_compressor_working_attempt,
    _working_attempt_is_current,
    _install_compression_cancelled_check,
    _clear_compression_cancelled_check_if_owner,
)
from agent.conversation_compression.guards import (
    _existing_system_prompt,
    _restore_prune_rearm_tokens,
    _engine_infra_noop_reason,
    _mark_compression_blocked_transient,
)
from agent.conversation_compression.message_fidelity import (
    _is_real_user_message,
    _replace_message_content,
    _pruned_skill_reload_notice,
    _stamp_scoped_twins,
    _notify_context_engine_compression_complete,
    _queue_context_engine_compression_notification,
)
from agent.conversation_compression.session_engine import (
    _rebind_session_context,
    _supported_compression_kwargs,
)
from agent.conversation_compression.status import (
    _swallow,
    _strip_marker_for_comparison,
    COMPRESSION_REFUSED_WOULD_GROW_WARNING,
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
def _resolve_compress_call(
    agent: Any, *, approx_tokens: Optional[int], focus_topic: Optional[str], force: bool, memory_context: str,
    bypass_cooldown: bool,
) -> tuple[Callable[..., Any], dict[str, Any]]:
    """Bind ``compress()`` and only the kwargs its signature accepts."""
    compress_fn = agent.context_compressor.compress
    compress_kwargs = _supported_compression_kwargs(
        compress_fn, current_tokens=approx_tokens, focus_topic=focus_topic, force=force, memory_context=memory_context,
        bypass_cooldown=bypass_cooldown,
    )
    if memory_context.strip() and "memory_context" not in compress_kwargs:
        engine_name = getattr(agent.context_compressor, "name", type(agent.context_compressor).__name__)
        if getattr(agent, "_last_memory_context_unsupported_engine", None) != engine_name:
            agent._last_memory_context_unsupported_engine = engine_name
            logger.warning(
                "context engine %s does not accept memory_context; continuing without provider-supplied summary context",
                engine_name,
            )
    return compress_fn, compress_kwargs


def _run_summary_dispatch(
    agent: Any, messages: list, compress_fn: Callable[..., Any], compress_kwargs: dict[str, Any], *,
    commit_fence: Optional[CompressionCommitFence], attempt_generation: Any, hard_cancel_event: Any,
) -> list:
    """Run the compressor under the fence's progress hook, deadline and interrupt guard."""
    # Publish progress to the commit fence so hosts extend deadlines while tokens
    # flow. Any active hook (even no-op) selects the streamed path: the timeout is
    # inactivity-based and a byte-trickling provider hits the stream total ceiling.
    from agent.auxiliary_client import aux_interrupt_protection, aux_progress_hook
    from agent.conversation_compression_deadline import compression_deadline_scope
    _progress_hook = commit_fence.touch_progress if commit_fence is not None else (lambda: None)
    # Return leg: cancel frees the owner but the provider daemon streams on to its own larger
    # ceiling; share the host deadline (live: prompt reading pushes it back) so orphans stop with it.
    # A LATE successful summary must not undo the host's timeout cooldown: the
    # compressor checks cancellation before clearing; removed in finally (no leak).
    if commit_fence is not None:
        # Install a cancellation check the compressor consults BEFORE clearing the failure cooldown; removed
        # in the finally below so it cannot leak into later attempts (e.g. a manual /compress force-clear).
        # See #76354.
        _install_compression_cancelled_check(
            agent.context_compressor, lambda: commit_fence.is_cancelled, attempt_generation
        )

    def _compression_cancel_requested() -> bool:
        return bool(
            (hard_cancel_event is not None and hard_cancel_event.is_set())
            or (commit_fence is not None and commit_fence.is_cancelled)
        )

    _attempt_ctx_token = _COMPRESSOR_ATTEMPT_GENERATION.set(attempt_generation)
    try:
        # F6: never start expensive summary work for an already-cancelled
        # fence (a stale queued job admitted after host departure).
        if commit_fence is not None and commit_fence.is_cancelled:
            logger.info(
                "Compression cancelled before summary dispatch (session=%s) — skipping summary work.",
                agent.session_id or "none",
            )
            compressed = messages
        else:
            with (
                aux_progress_hook(_progress_hook), compression_deadline_scope(commit_fence),
                aux_interrupt_protection(cancel_check=_compression_cancel_requested),
            ):
                # This attempt is now doing real summary work: publish it as the working attempt so later
                # no-op entry claims (lock sit-outs, gates, the cancelled-fence skip above) cannot supersede
                # the candidate this run produces (#112482).
                _mark_compressor_working_attempt(agent.context_compressor, attempt_generation)
                compressed = compress_fn(messages, **compress_kwargs)
                # Freeze a hard stop that arrived after the last provider attempt but before session state rotates.
                if hard_cancel_event is not None and hard_cancel_event.is_set():
                    raise AuxiliaryExplicitCancellation()
    finally:
        _COMPRESSOR_ATTEMPT_GENERATION.reset(_attempt_ctx_token)
        if commit_fence is not None:
            _clear_compression_cancelled_check_if_owner(agent.context_compressor, attempt_generation)
    return compressed


def _fold_todo_snapshot(agent: Any, compressed: list) -> None:
    """Strip stale todo snapshots from ``compressed`` and fold the live one in (in place)."""
    todo_snapshot = agent._todo_store.format_for_injection()
    # Non-empty store (even all done) is authoritative: drop the old snapshot. A
    # truly empty store may be un-rehydrated post-compaction: keep the snapshot.
    _todo_has_items = getattr(agent._todo_store, "has_items", None)
    # Store may implement only format_for_injection(); unknown authority must
    # preserve the pending snapshot rather than risk deleting it.
    _todo_store_is_authoritative = False
    with contextlib.suppress(Exception):
        _todo_store_is_authoritative = bool(_todo_has_items()) if callable(_todo_has_items) else False
    if _todo_store_is_authoritative:
        for _todo_idx in range(len(compressed) - 1, -1, -1):
            _todo_message = compressed[_todo_idx]
            if not isinstance(_todo_message, dict) or _todo_message.get("role") != "user":
                continue
            _todo_content = _todo_message.get("content")
            _todo_stripped = _strip_stale_todo_snapshot_from_row(_todo_message)
            if _todo_stripped == _todo_content:
                continue
            if _todo_message.get("_todo_snapshot_synthetic") and _todo_snapshot_is_only_content(
                _todo_content, _todo_stripped
            ):
                compressed.pop(_todo_idx)
                if _todo_idx < len(compressed):
                    # A standalone snapshot can drift from the tail; deleting it may expose two
                    # assistant rows, so use the normal replay repair to keep metadata consistent.
                    agent._repair_message_sequence(compressed)
            else:
                strip_stale_todo_snapshot_from_merge_prefix(_todo_message)
                _replace_message_content(_todo_message, _todo_stripped)
                # No longer todo-only scaffolding; other synthetic flags stay authoritative and
                # _is_real_user_message() recomputes provenance from content + flags.
                _todo_message.pop("_todo_snapshot_synthetic", None)
            break
    if todo_snapshot:
        # If this boundary pruned skill bodies, the policy behind the todos is gone:
        # add a reload notice after TODO_INJECTION_HEADER so both strip together.
        # Retention parity (#84718): the snapshot below re-injects the imperative verbatim. If this same
        # boundary pruned skill bodies to [SKILL_PRUNED: ...] markers, the policy that governed those tasks
        # is gone — couple a reload instruction to the snapshot so the imperative never crosses the boundary
        # alone.
        _reload_notice = _pruned_skill_reload_notice(compressed)
        if _reload_notice:
            todo_snapshot = f"{todo_snapshot}\n\n{_reload_notice}"
        # Closes the block, so the next strip keeps a user turn merged after it (#137652).
        todo_snapshot = close_todo_snapshot(todo_snapshot)
        # Fold the snapshot into a trailing REAL user msg (no synthetic user/user pair);
        # strip old snapshots first. Scaffolding tails must not absorb it (provenance).
        # Any snapshot merged at an earlier boundary is stripped first so repeated compactions refresh
        # rather than accumulate todo state (#26981). Scaffolding tails (continuation marker, summary
        # handoff, a bare stale snapshot row) must never absorb the snapshot: merging would upgrade them to
        # "real user" evidence and break zero-user provenance (#69292), so those keep the flagged standalone
        # append and the real-user preservation pass continues to see todo scaffolding, not human intent.
        from agent.context_compressor import _append_text_to_content
        merged = False
        _tail = compressed[-1] if compressed and isinstance(compressed[-1], dict) else None
        if _tail is not None and _tail.get("role") == "user":
            _stripped = _strip_stale_todo_snapshot(_tail.get("content"))
            _probe = {key: value for key, value in _tail.items() if key != "content"}
            _probe["content"] = _stripped
            if _is_real_user_message(_probe):
                _snapshot_text = f"\n\n{todo_snapshot}" if isinstance(_stripped, str) and _stripped else todo_snapshot
                _replace_message_content(_tail, _append_text_to_content(_stripped, _snapshot_text))
                merged = True
            elif (
                _stripped != _tail.get("content") and not _message_text({"role": "user", "content": _stripped}).strip()
            ):
                # The tail was nothing but an earlier snapshot row —
                # refresh it in place instead of stacking a duplicate.
                _replace_message_content(_tail, todo_snapshot)
                _tail["_todo_snapshot_synthetic"] = True
                merged = True
        if not merged:
            compressed.append({"role": "user", "content": todo_snapshot, "_todo_snapshot_synthetic": True})


def _rebuild_system_prompt_at_boundary(agent: Any, system_message: str) -> str:
    """Refresh tool schemas and rebuild the system prompt at the commit boundary."""
    import agent.conversation_compression as _pkg
    if getattr(agent, "_retain_seeded_system_prompt", False) is True:
        # Gateway hygiene / gateway /compress run a detached agent with a reduced toolset and no live
        # surface: its builder output drops the skills index, external provider blocks and tool guidance,
        # and the commit below would persist that over the live session's snapshot (restored verbatim by
        # the next fresh agent). Keep the seeded bytes; the live agent's own compaction propagates updates.
        # Returning here also deliberately skips _refresh_agent_tool_definitions: its MCP refresh persists
        # the agent's tool names, which would overwrite the session's saved tools[] with the memory-only set.
        if agent._cached_system_prompt:
            from agent.system_prompt import reconstruct_static_prefix
            reconstruct_static_prefix(agent, system_message=system_message, log_label="compression seeded-prompt")
        return agent._cached_system_prompt
    cached_system_prompt = agent._cached_system_prompt
    agent._invalidate_system_prompt()

    # Refresh dynamic tool schemas at the same admitted-commit boundary that rebuilds the system prompt
    # (maintainer-directed, #95681 arc): forever-sessions (Bot Mode chats, gateway channels) never
    # restart, so compaction is the ONLY point where a config change — image model swap, delegation
    # depth, code_execution mode — can reach agent.tools. The prompt cache is already broken here, so
    # the refresh is free; when nothing changed the snapshot is byte-equal and we keep the existing list
    # object (identity matters to provider-side tool-block caching on some backends).
    try:
        _pkg._refresh_agent_tool_definitions(agent)
    except Exception:
        logger.warning(
            "compaction tool-definition refresh failed; keeping the session's existing tool snapshot", exc_info=True
        )

    # ALWAYS rebuild the prompt here: keeping old bytes meant prompt-builder changes
    # never reached long sessions. Equal bytes keep KV; preserve object identity.
    # ALWAYS rebuild the prompt at the admitted-commit boundary (maintainer-directed, #95681 arc). The
    # previous "keep-prompt" containment branch put the OLD bytes back whenever the reloaded memory blocks
    # were already embedded — which meant prompt-builder changes (guidance diets, new blocks, renames) NEVER
    # reached a long-lived session. The cache argument for keeping bytes was hollow: when nothing changed,
    # the rebuild is byte-identical and local KV prefixes survive on equality; when something changed, the
    # cache was stale by definition and propagation is the point. Preserve OBJECT identity on byte-equality
    # for backends that key on it.
    rebuilt_system_prompt = agent._build_system_prompt(system_message)
    if cached_system_prompt is not None and rebuilt_system_prompt == cached_system_prompt:
        new_system_prompt = agent._cached_system_prompt = cached_system_prompt
        from agent.system_prompt import reconstruct_static_prefix
        reconstruct_static_prefix(agent, system_message=system_message, log_label="compression keep-prompt")
    else:
        new_system_prompt = agent._cached_system_prompt = rebuilt_system_prompt
        if cached_system_prompt is not None:
            # The rebuild itself stays mandatory; only the first drift per session is INFO — a long session
            # compacting many times logged this on every compact (19x/day in #112420).
            log = logger.debug if getattr(agent, "_compaction_prompt_drift_logged", False) is True else logger.info
            log(
                "Compaction rebuilt a drifted system prompt (session=%s, %d -> %d chars): builder output changed "
                "since the stored snapshot (update, config change, or memory/skills growth)",
                agent.session_id or "none", len(cached_system_prompt), len(new_system_prompt),
            )
            agent._compaction_prompt_drift_logged = True
    return new_system_prompt


def _salvage_or_refuse_grown_transcript(
    agent: Any, original_messages: list, compressed: list, *, system_message: str, attempt: _Attempt,
) -> tuple[Optional[list], Optional[str]]:
    """Anti-growth guard at the COMMIT SITE (in-place commits before the gateway can inspect).
    Compares like-for-like rough estimates; on growth tries one mechanical salvage pass, else treats the
    attempt as a refused no-op. Returns ``(compressed, None)`` to proceed or ``(None, prompt)`` when refused
    (caller releases the lease)."""
    # Anti-growth guard at the COMMIT SITE: never persist a compression that makes the transcript larger
    # (observed: 379K -> 687K when the generated summary plus retained reasoning exceeded what it replaced).
    # Compare like-for-like (both rough estimates of the same message shape) so an "actual vs estimate"
    # measurement mismatch cannot produce a false verdict. The gateway has a rotation-path-only guard
    # (#83339), but in-place compaction commits inside this method via archive_and_compact — before the
    # gateway can inspect the result — so the guard must live here to protect both paths. On growth, treat
    # the attempt as a no-op: the original transcript stays untouched and durable.
    _rough_in = estimate_messages_tokens_rough(original_messages)
    _rough_out = estimate_messages_tokens_rough(compressed)
    if _rough_out > _rough_in:
        # Todo refresh and user-turn anchoring run after the compressor's own size check
        # and can tip a break-even candidate; give it one mechanical salvage pass.
        from agent.context_compressor import salvage_grown_transcript
        _salvaged = salvage_grown_transcript(original_messages, compressed, budget=_rough_in)
        if _salvaged is not None:
            _salv_est = estimate_messages_tokens_rough(_salvaged)
            if _salv_est < _rough_in:
                logger.info(
                    "Compression salvage recovered a shrinking transcript (session=%s, ~%s -> ~%s tokens)",
                    agent.session_id or "none", f"{_rough_in:,}", f"{_salv_est:,}",
                )
                compressed = _salvaged
                _rough_out = _salv_est
    if _rough_out > _rough_in:
        logger.warning(
            "Compression refused: compressed transcript would be larger than the original (session=%s, ~%s -> ~%s "
            "tokens); keeping the original transcript unchanged", agent.session_id or "none",
            f"{_rough_in:,}",
            f"{_rough_out:,}",
        )
        # Flag the refusal on compressor state so /compress feedback reports it instead
        # of comparing list lengths (adoption can change the count), claiming success.
        with contextlib.suppress(Exception):
            agent.context_compressor._last_compress_refused_would_grow = True
        with contextlib.suppress(Exception):
            agent._emit_warning(COMPRESSION_REFUSED_WOULD_GROW_WARNING)
        _existing_sp = _existing_system_prompt(agent, system_message)
        _emit_aborted_attempt_telemetry(agent, attempt.started_at, "would_grow", attempt.seed)
        # Count the refusal as an ineffective-compaction strike so the anti-thrash
        # breaker latches; otherwise auto-compress retries the same summary every turn.
        with _swallow('could not record rejected-compaction strike', exc_info=True):
            # Without this, the unchanged transcript stays over the compression threshold and automatic
            # compression retries the identical summary request on every turn (#88568). Manual /compress
            # keeps bypassing the latch (force=True skips the guards).
            agent.context_compressor.record_rejected_compaction()
        _restore_prune_rearm_tokens(agent.context_compressor, attempt.snapshot)
        return None, _existing_sp
    return compressed, None


def _carry_session_state_to_child(agent: Any, old_session_id: str, old_title: Any) -> None:
    """Migrate /goal, /heartbeat, /loop state, rejected-thinking fingerprints and the title from the parent to the child.
    Each lookup is a flat per-session read with no parent walk, so state would silently die at the boundary. The title
    is carried unchanged (renumbering per rotation made one session look like many); its provenance is read BEFORE the
    transfer clears the ancestor's row, then restored so an inherited auto-title stays upgradeable.
    """
    # /goal, /heartbeat, /loop: carried locally, or atomically by the owner on a RuntimeSessionStore.
    from agent.compression_automation import carry_compression_automation
    carry_compression_automation(agent, old_session_id)
    with _swallow('Could not carry rejected thinking on compression: %s'):
        from agent.anthropic_thinking_replay import carry_rejected_thinking_to_session
        carry_rejected_thinking_to_session(agent, old_session_id)
    if not old_title:
        return
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    sessions = store.sessions if store is not None else None
    _src = None
    with _swallow('Could not read title provenance: %s'):
        _src = (sessions.get_title_source(old_session_id) if sessions is not None
                else agent._session_db.get_session_title_source(old_session_id))
    try:
        (sessions.set_title if sessions is not None else agent._session_db.set_session_title)(agent.session_id, old_title)
    except Exception as e:
        logger.debug("Could not propagate title on compression: %s", e)
        return
    # Setting the title records "user"; restore the original authority.
    if _src is not None:
        with _swallow('Could not propagate title provenance: %s'):
            (sessions.set_title_source if sessions is not None
             else agent._session_db.set_session_title_source)(agent.session_id, _src)


def _compression_child_source(agent: Any, parent_session_id: str) -> str:
    """The parent row's persisted source: a compression child is the same conversation, so a ``--source tool``,
    ``oneshot`` or inherited ``kanban`` label must not degrade to the bare ``agent.platform`` (#112550)."""
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    source = None
    with contextlib.suppress(Exception):
        if store is not None:
            record = store.sessions.get(parent_session_id)
            source = record.source if record is not None else None
        else:
            parent = agent._session_db.get_session(parent_session_id)
            source = parent.get("source") if parent else None
    if source:
        return source
    from agent.session_source import session_source_for
    return session_source_for(getattr(agent, "platform", None))


def _publish_rotated_compaction(
    agent: Any, messages: list, compressed: list, *, new_system_prompt: str, lease: _CompressionLease,
    old_session_id: str, compressed_user_turn_outcome: str,
) -> None:
    """Rotate the session: flush the parent, publish the child, re-point the agent.
    Flushes current-turn msgs to the OLD session, passing the durable prefix (messages[:persist idx]) so
    preflight, which runs before rows are marker-stamped, can't re-append them."""
    import agent.conversation_compression as _pkg
    current_idx = getattr(agent, "_persist_user_message_idx", None)
    persisted_history = (
        messages[:current_idx] if isinstance(current_idx, int) and 0 <= current_idx <= len(messages) else None
    )
    # The flush is durable and NOT rolled back on abort: a deliberately-ended parent
    # fails publish forever, so check that before writing. Automatic end stamps are
    # healed by publish (don't abort); the lease is re-acquirable (don't check it).
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    if _pkg._parent_deliberately_ended(agent._session_db, old_session_id, store):
        raise RuntimeError(f"Compression parent already ended: {old_session_id}")
    # Foreign-tail ceiling: the flush below writes OUR rows (already in handoff);
    # rows above the lease watermark (lease start, or the newest adopted-snapshot row) up to this MAX(id)
    # are foreign appends.
    # No trustworthy ceiling means the clone could duplicate the handoff: skip tail preservation this rotation.
    _foreign_tail_ceiling = None
    with contextlib.suppress(Exception):
        _foreign_tail_ceiling = _active_watermark(store, agent._session_db, agent.session_id)
    with contextlib.suppress(Exception):  # best-effort — don't block compression on a flush error
        agent._flush_messages_to_session_db(messages, conversation_history=persisted_history)
    # Publish closure + child + handoff in one transaction so no reader sees an empty child. Child stays on the
    # parent's profile ("default" persists as NULL) and keeps a live /yolo; publish COALESCEs from the parent row.
    _profile_for_child = None
    with contextlib.suppress(Exception):
        from hermes_cli.profiles import get_active_profile_name
        _profile_for_child = get_active_profile_name()
    _profile_for_child = None if _profile_for_child == "default" else _profile_for_child
    old_title = (store.sessions.get_title(agent.session_id) if store is not None
                 else agent._session_db.get_session_title(agent.session_id))
    new_session_id = mint_session_id()
    from agent.context_compressor import _DB_PERSISTED_MARKER
    from approval.yolo import with_session_yolo
    child = dict(
        source=_compression_child_source(agent, old_session_id), model=agent.model,
        model_config=with_session_yolo(agent._session_init_model_config, old_session_id),
        system_prompt=new_system_prompt, cwd=getattr(agent, "working_directory", None), profile_name=_profile_for_child,
    )
    lease_terms = dict(
        compression_lock_holder=lease.holder, require_compression_lease=lease.holder is not None,
        require_lease_refresh=lease.holder is not None, lease_ttl_seconds=lease.ttl,
        watermark=(lease.watermark if _foreign_tail_ceiling is not None else None),
        watermark_ceiling=_foreign_tail_ceiling,
    )
    if store is not None:
        from persistence.conversation.lineage import CompressionChild
        from persistence.conversation.messages import NewMessage, ReplaceResult, stamp_live
        stamps = store.lineage.publish_compression_child(
            old_session_id, CompressionChild(session_id=new_session_id, **child),
            [NewMessage.from_live(message) for message in compressed], **lease_terms)
        stamp_live(compressed, ReplaceResult(rows=stamps))
    else:
        agent._session_db.publish_compression_child(
            parent_session_id=old_session_id, child_session_id=new_session_id, messages=compressed, **child,
            **lease_terms)
    # `already_present` stamping is done by run_agent's _sync_persisted_markers;
    # this branch covers inserted/merged only; direct callers must use that wrapper.
    if compressed_user_turn_outcome in {"inserted", "merged"}:
        # Stamp the anchor source row itself, not the (drifted, possibly out-of-range)
        # persist index; don't match the HANDOFF row — for `merged` it is a superset.
        _compressed_anchor_source = next((m for m in reversed(messages) if _is_real_user_message(m)), None)
        if isinstance(_compressed_anchor_source, dict):
            _compressed_anchor_source[_DB_PERSISTED_MARKER] = True
            _session_messages = getattr(agent, "_session_messages", None)
            if isinstance(_session_messages, list) and _session_messages is not messages:
                # Adoption may leave _session_messages on the pre-adoption list with an out-of-range idx; stamp every
                # scoped twin against the ANCHOR SOURCE, as the wrapper. An already-stamped exact twin still
                # suppresses the broad pass here, or a content-equal old duplicate would get stamped.
                _stamp_scoped_twins(_session_messages, _compressed_anchor_source, exact_counts_stamped=True)
    for _handoff_message in compressed:
        if isinstance(_handoff_message, dict):
            _handoff_message[_DB_PERSISTED_MARKER] = True
    agent.session_id = new_session_id
    agent._db_flush_scan_prefix = None
    _rebind_session_context(agent.session_id)
    agent._session_db_created = True
    _carry_session_state_to_child(agent, old_session_id, old_title)


def _warn_summary_or_aux_fallback(agent: Any) -> None:
    """Surface a failed summary, or a recovered-but-broken aux compression model, once."""
    summary_error = getattr(agent.context_compressor, "_last_summary_error", None)
    if summary_error:
        if getattr(agent, "_last_compression_summary_warning", None) != summary_error:
            agent._last_compression_summary_warning = summary_error
            agent._emit_warning(f"⚠ Compression summary failed: {summary_error}. Inserted a fallback context marker.")
    else:
        # Aux model may have errored and been recovered on main; tell the user their
        # auxiliary.compression.model is broken even though compression succeeded.
        _aux_fail_model = getattr(agent.context_compressor, "_last_aux_model_failure_model", None)
        _aux_fail_err = getattr(agent.context_compressor, "_last_aux_model_failure_error", None)
        # Dedup on (model, error) so we don't spam on every compaction
        _aux_key = (_aux_fail_model, _aux_fail_err)
        if _aux_fail_model and getattr(agent, "_last_aux_fallback_warning_key", None) != _aux_key:
            agent._last_aux_fallback_warning_key = _aux_key
            logger.warning(
                "Configured compression model %r failed (%s); recovered using the main model.",
                _aux_fail_model, _aux_fail_err or "unknown error",
            )
            agent._emit_warning(
                f"ℹ Configured compression model '{_aux_fail_model}' failed, so Hermes summarised "
                "with your main model instead. Check auxiliary.compression.model in your config."
            )


def _reset_read_dedup_caches(task_id: str, *, session_id: str = "") -> None:
    """Advance the file-read and skill_view repeat-read dedup to a fresh generation after a boundary.
    The mtime map is kept: the first read of each unchanged key returns full content compaction may have
    omitted; later reads return stubs, and stub-hit counters restart at the same boundary (#84857).
    The computer_use screenshot dedup is session-keyed and forgets its last frame for the same reason.
    """
    with contextlib.suppress(Exception):
        from tools.file_tools_read_tracking import reset_file_dedup
        reset_file_dedup(task_id)
    if session_id:
        with contextlib.suppress(Exception):
            from tools.computer_use.tool import reset_screenshot_dedup
            reset_screenshot_dedup(session_id)
    with contextlib.suppress(Exception):
        from tools.skills_tool import reset_skill_view_dedup
        reset_skill_view_dedup(task_id)


def _finish_compaction_boundary(
    agent: Any, compressed: list, *, new_system_prompt: str, old_session_id: Optional[str], in_place: bool,
    compacted_in_place: bool, session_commit_succeeded: bool, defer_context_engine_notification: bool,
    compression_made_progress: bool, compression_used_fallback: bool, compression_feasibility_skip: bool,
    task_id: str,
) -> int:
    """Post-commit bookkeeping: notify engines/providers/hooks, re-arm usage tracking.
    Returns the rough post-compression token estimate (diagnostics only)."""
    import agent.conversation_compression as _pkg
    # old_session_id is bound only on rotation; _boundary_parent is the id the
    # boundary notifications attribute prior state to (old id, or same id in-place).
    _old_sid = old_session_id
    _boundary_parent = _old_sid or agent.session_id or ""

    # The heartbeat's terminal stamp landed on the PARENT before the id re-pointed;
    # clear labels (keep last_activity_at) so the archived row isn't falsely fresh.
    if _old_sid and session_commit_succeeded:
        with _swallow("failed to clear archived compression parent's activity labels (ignored)", exc_info=True):
            _labels_db = getattr(agent, "_session_db", None)
            from agent.agent_init_session import agent_interface
            if (_labels_store := agent_interface(agent)) is not None:
                _labels_store.sessions.clear_activity_labels(_old_sid)
            elif callable(_clear_labels := getattr(type(_labels_db), "clear_session_activity_labels", None)):
                _clear_labels(_labels_db, _old_sid)

    # Plugin engines use boundary_reason="compression" to keep lineage/checkpoint
    # state. Fires in BOTH modes: in-place passes the same id, the boundary is real.
    if session_commit_succeeded and (bool(_old_sid) or compacted_in_place):
        notify = (
            _queue_context_engine_compression_notification
            if defer_context_engine_notification
            else _notify_context_engine_compression_complete
        )
        notify(agent, new_session_id=agent.session_id or "", old_session_id=_boundary_parent)

    # Providers refresh cached per-session state; reset=False, conversation goes on.
    # Fires in BOTH modes so buffers don't double-count dropped turns in-place.
    with _swallow('memory manager on_session_switch (compression): %s'):
        if (bool(_old_sid) or in_place) and agent._memory_manager:
            agent._memory_manager.on_session_switch(
                agent.session_id or "", parent_session_id=_boundary_parent, reset=False, reason="compression"
            )

    # A warning, not progress: store it on _compression_warning so a late-bound status_callback can replay it.
    compressor = agent.context_compressor
    _cc = compressor.compression_count
    if _cc >= 2:
        _cc_msg = (
            f"{agent.log_prefix}⚠️  Session compressed {_cc} times — accuracy may degrade. Consider /new to start fresh."
        )
        agent._compression_warning = _cc_msg
        agent._emit_warning(_cc_msg)

    # session:compress lets hooks ingest the old session before it's lost;
    # in_place=True tells them the same id was compacted rather than rotated.
    if getattr(agent, "event_callback", None):
        with _swallow('event_callback error on session:compress: %s'):
            agent.event_callback(
                "session:compress",
                {
                    "platform": agent.platform or "", "session_id": agent.session_id,
                    "old_session_id": _old_sid or "", "in_place": in_place,
                    "compression_count": compressor.compression_count,
                },
            )

    # Rotation-independent flag: the gateway uses it (not an id diff) to re-baseline
    # transcript handling (history_offset=0 + rewrite on the same id) in-place.
    agent._last_compression_attempt_in_place = compacted_in_place
    agent._last_compaction_in_place = compacted_in_place

    # Diagnostics only, not provider usage: schema-heavy rough estimates can stay
    # above threshold even after the next real request fits.
    _compressed_est = _pkg.estimate_request_tokens_rough(
        compressed, system_prompt=new_system_prompt or "", tools=agent.tools or None
    )
    compressor.last_compression_rough_tokens = _compressed_est
    compressor.last_prompt_tokens = -1
    compressor.last_completion_tokens = 0
    compressor.awaiting_real_usage_after_compression = True
    # Transcript rewritten: invalidate the usage anchor's base snapshot explicitly
    # (its structural check would fail closed anyway); estimate until re-anchored.
    set_usage_anchor(agent, None)
    # Arm the effectiveness verdict only after a completed rewrite crosses the
    # boundary so later usage isn't charged to an attempt that changed nothing.
    if compression_made_progress:
        record_boundary = getattr(type(compressor), "record_completed_compaction", None)
        if callable(record_boundary):
            record_boundary(
                compressor, used_fallback=compression_used_fallback, feasibility_skip=compression_feasibility_skip
            )
        else:
            compressor._verify_compaction_cleared_threshold = True
    _reset_read_dedup_caches(task_id, session_id=agent.session_id or "")
    return _compressed_est


def _candidate_rejected(
    agent: Any, compressed: Any, messages: list, messages_before_compression: list, *,
    attempt: _Attempt,
) -> bool:
    """Reject an unusable compression candidate before any session mutation.
    Order matters: compressor-reported abort, no progress, empty transcript, superseded attempt. Each branch surfaces
    its own warning/telemetry; the caller releases the lease and returns the input unchanged when True.
    """
    # Aborted compression returns input unchanged: surface the error, skip rotation
    # (no session ended); auto-compress callers detect no-op via equal lengths.
    if getattr(agent.context_compressor, "_last_compress_aborted", False):
        _summary_error = getattr(agent.context_compressor, "_last_summary_error", None)
        _err = _summary_error or "unknown error"
        if getattr(agent, "_last_compression_summary_warning", None) != _err:
            agent._last_compression_summary_warning = _err
            agent._emit_warning(
                f"⚠ Compression aborted: {_err}. "
                "No messages were dropped — conversation continues unchanged. "
                "Run /compress to retry, or /new to start a fresh session."
            )
        _emit_aborted_attempt_telemetry(
            agent, attempt.started_at, _summary_error and "summary_generation_aborted", attempt.seed
        )
        return True

    # Compare semantic state, not identity: engines may return an equal copy or
    # mutate the live list. ``==`` first (subclass __eq__), then marker-insensitive.
    # Neither case may rotate or rewrite the session. The raw ``==`` leg runs FIRST so a list subclass
    # returned by an engine keeps its ``__eq__`` semantics (tests seam on this); the marker-insensitive leg
    # (#92231) then covers the cold-resume shape where the stamped snapshot differs from the marker-swept
    # compress() output only by ``_db_persisted``.
    if compressed == messages_before_compression or (
        _strip_marker_for_comparison(compressed) == _strip_marker_for_comparison(messages_before_compression)
    ):
        # An engine whose summary tool died returns the transcript unchanged for an
        # INFRA reason. That is a temporary defer, not a compressibility verdict:
        # publish the transient-block signal (every automatic trigger refunds its
        # attempt against it), report the honest failure class, and do NOT arm the
        # structural backoff — an infra failure is no evidence about transcript
        # shape (fleet incident 2026-11-29: mislabelling these as no_progress burned
        # the shared budget and banned compaction for the rest of the turn).
        _infra_noop = _engine_infra_noop_reason(agent.context_compressor)
        if _infra_noop:
            logger.info(
                "Compression no-oped on an unavailable summary tool (%s, session=%s) — "
                "temporary defer; automatic passes will refund and retry.",
                _infra_noop, agent.session_id or "none",
            )
            _mark_compression_blocked_transient(
                agent, agent.context_compressor, f"summary_tool_unavailable:{_infra_noop}")
            _emit_aborted_attempt_telemetry(
                agent, attempt.started_at, "summary_tool_unavailable", attempt.seed)
            return True
        logger.info(
            "Compression made no progress (session=%s) — skipping boundary rewrite.", agent.session_id or "none"
        )
        # Unchanged output would fail identically next turn; arm structural backoff so
        # auto-compress stops re-firing each turn (success lifts it, force overrides).
        with _swallow('no-progress backoff arm failed', exc_info=True):
            if callable(_recorder := getattr(agent.context_compressor, "_record_structural_no_op", None)):
                _recorder("compaction returned the transcript unchanged (no_progress)")
        _emit_aborted_attempt_telemetry(agent, attempt.started_at, "no_progress", attempt.seed)
        return True
    if not compressed:
        logger.error(
            "context compression returned an empty transcript; refusing to rotate session=%s so the parent remains resumable",
            agent.session_id or "none",
        )
        with contextlib.suppress(Exception):
            agent._emit_warning(
                "⚠ Compression returned an empty transcript. No session split was performed; conversation continues unchanged."
            )
        _emit_aborted_attempt_telemetry(agent, attempt.started_at, "empty_transcript", attempt.seed)
        return True

    # A newer WORKING attempt supersedes us; discard the late candidate. No-op
    # entry claims (sit-outs that never ran a summary) do not: keying on them
    # discards a completed candidate and livelocks compression. Without a
    # published working marker, fence poison alone misses a successor that
    # minted its own fence — fall back to the entry-generation check.
    if not _working_attempt_is_current(agent.context_compressor, attempt.generation):
        _working_gen = getattr(
            agent.context_compressor, "_compression_working_attempt_generation", None
        )
        logger.warning(
            "Discarding late compression candidate: attempt generation "
            "%s was superseded by a newer working attempt (current working: %s) (session=%s).",
            attempt.generation,
            _working_gen,
            agent.session_id or "none",
        )
        agent._last_compaction_in_place = False
        _emit_aborted_attempt_telemetry(agent, attempt.started_at, "attempt_superseded", attempt.seed)
        return True
    return False
