"""The one-pass durable session lease: acquire, contention sit-out, parent adoption and grown-parent takeover, pre-compress memory context."""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any, Optional
from agent.context_engine import sanitize_memory_context
from agent.conversation_compression_telemetry import (
    _emit_aborted_attempt_telemetry,
    _emit_bypassed_attempt_telemetry,
)
from agent.memory_provider import PRE_COMPRESS_CHECKPOINT_API_VERSION
from storage_user_copy import error_type_name
from agent.conversation_compression_store import _active_watermark, _read_conversation
from agent.conversation_compression_checkpoint import _checkpoint_blocked, _checkpoint_incapable
logger = logging.getLogger("agent.conversation_compression")
from agent.conversation_compression.guards import (
    _existing_system_prompt,
)
from agent.conversation_compression.session_engine import (
    _direct_messages_for_pre_compress_memory,
)
from agent.conversation_compression.status import (
    _swallow,
    _emit_compaction_done,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.conversation_compression.commit_fence import (
        CompressionCommitFence,
    )
    from agent.conversation_compression.entry import (
        _Attempt,
    )
    from agent.conversation_compression.session_engine import (
        _CompressionLockLeaseRefresher,
    )
class _CompactionLifecycle:
    """Owns the one-shot terminal edge of the compaction status lifecycle.
    ``commit_status`` is rebound to "committed" only on success and read at ``complete()`` time, so abort
    paths keep the terminal edge suppressed."""

    def __init__(self, agent: Any, status_emitted: bool) -> None:
        self._agent = agent
        self.status_emitted = status_emitted
        self._done_emitted = False
        self.commit_status = "aborted"

    def complete(self, *, force_terminal: bool = False) -> None:
        if self._done_emitted:
            return
        self._done_emitted = True
        # Suppressed start → no terminal edge. Non-compacting aborts (lock contender,
        # cancelled fence) opt in via force_terminal so clients can retire their phase.
        # Failure warnings go through _emit_warning and are never suppressed here.
        if self.status_emitted and (self.commit_status == "committed" or force_terminal):
            _emit_compaction_done(self._agent)


class _CompressionLease:
    """The per-attempt durable compression lock plus its lifecycle plumbing.
    ``holder`` is None when no durable lock is owned (legacy DB, no session db); ``watermark`` is the highest
    active row the compaction already represents: MAX(id) at lease start, advanced to the newest row of an
    adopted durable snapshot (None = archive everything, no concurrent-tail preservation this cycle)."""

    def __init__(
        self, agent: Any, *, db: Any, sid: str, ttl: float, refresh_interval: Any,
        commit_fence: Optional[CompressionCommitFence], lifecycle: _CompactionLifecycle, store: Any = None,
    ) -> None:
        self._agent = agent
        self.db = db
        self.store = store  # the writer handle beside ``db``: the lock and reads go through it when set
        self.sid = sid
        self.ttl = ttl
        self._refresh_interval = refresh_interval
        self._commit_fence = commit_fence
        self._lifecycle = lifecycle
        self.holder: Optional[str] = None
        self.watermark: Optional[int] = None
        self._refresher: Optional[_CompressionLockLeaseRefresher] = None
        self._released = False
        self._release_guard = threading.Lock()
        # Fence lock acquisition + release-hook publication together so a host timeout
        # cannot win between acquiring the lock and having a way to release it.
        self._lock_setup_entered = False

    @property
    def status_emitted(self) -> bool:
        """True when the routine compaction start status was shown (heartbeats may follow it)."""
        return self._lifecycle.status_emitted

    def begin_lock_setup(self) -> bool:
        if self._commit_fence is None:
            return True
        self._lock_setup_entered = self._commit_fence.begin_lock_setup()
        return self._lock_setup_entered

    def finish_lock_setup(self) -> None:
        if not self._lock_setup_entered or self._commit_fence is None:
            return
        self._lock_setup_entered = False
        self._commit_fence.finish_lock_setup()

    def start_refresher(self) -> None:
        import agent.conversation_compression as _pkg
        if self.holder is None:
            return
        candidate = _pkg._CompressionLockLeaseRefresher(
            self.db, self.sid, self.holder, self.ttl, self._refresh_interval, store=self.store)
        # Cancellation may release the holder between hook publication and this
        # start; serialize with the release path so no refresher starts on a freed lock.
        with self._release_guard:
            if not self._released:
                self._refresher = candidate.start()

    def release_holder_only(self) -> None:
        """Stop this holder's refresher and release only its durable lock.
        Holder-qualified and idempotent: safe for the host after a timeout because a newer holder's lease can
        never be deleted by this stale release."""
        with self._release_guard:
            if self._released:
                return
            self._released = True
            if getattr(self._agent, "_active_compression_lock_holder", None) == self.holder:
                self._agent._active_compression_lock_holder = None
            if self._refresher is not None:
                with _swallow('compression lock refresher stop failed: %s'):
                    self._refresher.stop()
            if self.db is not None and self.sid and self.holder:
                with _swallow('compression lock release failed: %s'):
                    _release_compression_lock(self)

    def release(self) -> None:
        """Finish lifecycle cleanup and release the OLD session lock once."""
        try:
            self._lifecycle.complete()
        finally:
            try:
                self.release_holder_only()
            finally:
                try:
                    if self._commit_fence is not None:
                        self._commit_fence.clear_cancelled_lock_release(self.release_holder_only)
                finally:
                    self.finish_lock_setup()


def _release_compression_lock(lease: _CompressionLease) -> None:
    """Release ``lease``'s holder-qualified durable lock, through the handle when it has one."""
    if lease.store is not None:
        lease.store.coordination.release_compression_lock(session_id=lease.sid, holder=lease.holder)
    else:
        lease.db.release_compression_lock(lease.sid, lease.holder)


def _resolve_lock_api(lock_db: Any, store: Any = None) -> tuple[Any, Optional[Exception]]:
    """Return ``(try_acquire_compression_lock, lookup_error)`` for ``lock_db`` (the handle's lock when ``store``,
    the writer handle beside it, is given). ``(None, None)`` = no db (fail open); ``(None, exc)`` = lookup itself
    failed (caller fails closed)."""
    if lock_db is None:
        return None, None
    if store is not None:
        def try_acquire(sid: str, holder: str, *, ttl_seconds: float) -> bool:
            return store.coordination.try_acquire_compression_lock(session_id=sid, holder=holder, ttl_seconds=ttl_seconds)
        return try_acquire, None
    try:
        try_acquire = lock_db.try_acquire_compression_lock
    except Exception as exc:
        return None, exc
    if not callable(try_acquire):
        return None, TypeError("compression lock API is present but not callable")
    return try_acquire, None


def _abort_lease(
    agent: Any, lifecycle: _CompactionLifecycle, system_message: str, attempt: _Attempt,
    failure_class: str, prompt: Optional[str] = None,
) -> tuple[None, str]:
    """Sit-out return for lease acquisition: prompt, aborted telemetry, terminal status edge."""
    if prompt is None:
        prompt = _existing_system_prompt(agent, system_message)
    _emit_aborted_attempt_telemetry(agent, attempt.started_at, failure_class, attempt.seed)
    lifecycle.complete(force_terminal=True)
    return None, prompt


def _try_acquire_durable_lock(lease: _CompressionLease, try_acquire: Any, commit_fence: Any) -> bool:
    """Acquire the durable lock for ``lease.holder`` and capture the start watermark.
    Watermark = MAX(id) of active rows at START: appends aren't blocked during summary; later rows are
    concurrent tail that archive_and_compact re-sequences. Capture is safety-additive (fallback archives
    everything), so its failure never aborts. An acquire that raises is not version skew: fail closed and
    release holder-qualified best-effort (safe if never acquired)."""
    try:
        acquired = try_acquire(lease.sid, lease.holder, ttl_seconds=lease.ttl)
        if acquired:
            try:
                lease.watermark = _active_watermark(lease.store, lease.db, lease.sid)
                # A captured watermark makes the commit safe against later rows on BOTH commit
                # paths; tell the fence so a host may keep this attempt's admission.
                if commit_fence is not None:
                    with contextlib.suppress(AttributeError):  # test doubles without the method
                        commit_fence.mark_commit_watermark_fenced()
            except Exception as _wm_err:
                logger.warning(
                    "compression watermark capture failed for session=%s (%s) — concurrent appends this cycle "
                    "will be archived with the snapshot", lease.sid, _wm_err,
                )
                lease.watermark = None
        return acquired
    except Exception as _lock_err:
        with _swallow('compression lock cleanup after failed acquire failed: %s'):
            _release_compression_lock(lease)
        lease.holder = None
        logger.warning(
            "compression lock acquisition raised unexpectedly for session=%s (%s: %s) — skipping compression this cycle",
            lease.sid, error_type_name(_lock_err), _lock_err,
        )
        return False


def _sit_out_lock_contention(
    agent: Any, lease: _CompressionLease, lifecycle: _CompactionLifecycle, system_message: str,
    approx_tokens: Optional[int], attempt: _Attempt,
) -> tuple[None, str]:
    """Another path holds the lock: publish the lock-skip signal, warn once, sit out."""
    existing = None
    with contextlib.suppress(Exception):
        existing = (lease.store.coordination.get_compression_lock_holder(session_id=lease.sid)
                    if lease.store is not None else lease.db.get_compression_lock_holder(lease.sid))
    logger.warning(
        "compression skipped: another path is compressing session=%s "
        "(holder=%s) — returning messages unchanged to avoid session fork", lease.sid, existing,
    )
    lease.holder = None  # don't release a lock we don't own
    # Distinguish lock-contention no-op from "nothing to compress" so manual
    # /compress can show a clear status instead of "No changes".
    agent._compression_skipped_due_to_lock = existing or True
    # Surface to the user once — quiet for downstream auto-compress loops
    if getattr(agent, "_last_compression_lock_warning_sid", None) != lease.sid:
        agent._last_compression_lock_warning_sid = lease.sid
        with contextlib.suppress(Exception):
            agent._emit_warning(
                "⚠ Skipping concurrent compression — another path is already compressing this session. Will retry "
                "after it finishes."
            )
    # The record comes from this attempt's seed: the compressor's telemetry belongs to the lock holder when both
    # share a compressor, so writing it here would erase the running attempt's record.
    return _abort_lease(agent, lifecycle, system_message, attempt, "lock_contended", _existing_system_prompt(
        agent, system_message))


def _acquire_compression_lease(
    agent: Any, *, commit_fence: Optional[CompressionCommitFence], lifecycle: _CompactionLifecycle,
    system_message: str, approx_tokens: Optional[int], attempt: _Attempt,
) -> tuple[Optional[_CompressionLease], Optional[str]]:
    """Take the per-session compression lock; ``(None, prompt)`` means sit out.
    Two AIAgents sharing a session_id (e.g. background review fork) would both rotate and orphan a child.
    Keyed on the OLD id (what rivals read from SessionEntry). Loser sits out: messages unchanged, caller sees
    no-op. Only structural absence of the lock API (version skew) fails open; once resolved, any exception
    fails closed since unlocked runs can fork lineage."""
    import agent.conversation_compression as _pkg
    _lock_db = getattr(agent, "_session_db", None)
    from agent.agent_init_session import agent_interface
    _lock_store = agent_interface(agent)
    _lock_sid = agent.session_id or ""
    # Clear stale lock-skip so this call's outcome alone is visible; else a manual
    # /compress after an auto lock-skip falsely reports "already in progress".
    agent._compression_skipped_due_to_lock = None
    _try_acquire_lock, _lock_lookup_error = _resolve_lock_api(_lock_db, _lock_store)
    _lock_ttl = 300.0
    with contextlib.suppress(TypeError, ValueError):
        _lock_ttl = float(getattr(agent, "_compression_lock_ttl_seconds", 300.0) or 300.0)
    lease = _CompressionLease(
        agent, db=_lock_db, sid=_lock_sid, ttl=_lock_ttl,
        refresh_interval=getattr(agent, "_compression_lock_refresh_interval", None), commit_fence=commit_fence,
        lifecycle=lifecycle, store=_lock_store,
    )
    if _lock_db is not None and _lock_sid:
        lease.holder = _pkg._compression_lock_holder(agent)
        if _lock_lookup_error is not None:
            # Attribute lookup itself failed for a reason other than a missing
            # lock API. It is unsafe to proceed without a lock in that case.
            lease.holder = None
            logger.warning(
                "compression lock lookup raised unexpectedly for session=%s (%s: %s) — skipping compression this cycle",
                _lock_sid, type(_lock_lookup_error).__name__, _lock_lookup_error,
            )
            _lock_acquired = False
        elif _try_acquire_lock is None:
            # Lock API absent on this instance: log once, proceed unlocked so version skew
            # cannot stall the outer auto-compression loop forever.
            lease.holder = None
            if getattr(agent, "_last_compression_lock_error_sid", None) != _lock_sid:
                agent._last_compression_lock_error_sid = _lock_sid
                logger.warning(
                    "compression lock subsystem unavailable for session=%s — proceeding without lock. This usually means a stale "
                    "in-memory module after an update; restart the process (or `hermes update`) to resync.",
                    _lock_sid,
                )
            _lock_acquired = True  # acquired-but-unlocked compatibility path
        else:
            if not lease.begin_lock_setup():
                logger.info(
                    "Compression commit cancelled before lock acquisition (session=%s).", agent.session_id or "none"
                )
                agent._last_compaction_in_place = False
                return _abort_lease(agent, lifecycle, system_message, attempt, "commit_fence_cancelled")
            _lock_acquired = _try_acquire_durable_lock(lease, _try_acquire_lock, commit_fence)
        if not _lock_acquired:
            lease.finish_lock_setup()
            return _sit_out_lock_contention(
                agent, lease, lifecycle, system_message, approx_tokens, attempt
            )
    if lease.holder is not None:
        agent._active_compression_lock_holder = lease.holder
        if commit_fence is not None and commit_fence.register_cancelled_lock_release(lease.release_holder_only):
            # Cancellation won during lock setup (hook ran synchronously, lease gone): abort before any summary work.
            logger.info(
                "Compression commit cancelled before summary dispatch (session=%s).", agent.session_id or "none"
            )
            agent._last_compaction_in_place = False
            _existing_sp = _existing_system_prompt(agent, system_message)
            _emit_aborted_attempt_telemetry(agent, attempt.started_at, "commit_fence_cancelled", attempt.seed)
            lease.release()
            return None, _existing_sp
    return lease, None


def _adopt_if_parent_rotated(
    agent: Any, lease: _CompressionLease, messages: list, system_message: str, *, attempt: _Attempt,
    approx_tokens: Optional[int],
) -> Optional[tuple[list, str]]:
    """Sit out (or adopt the live child) when the parent was already rotated.
    A late contender can take the parent lock after the winner released it and rotated; holding the lock does
    not prove this agent still owns a live parent. Returns the ``compress_context`` result to hand back, or
    None to proceed. Each returning exit logs its own attempt record."""
    import agent.conversation_compression as _pkg
    if lease.db is None or not lease.sid:
        return None
    try:
        _parent_already_rotated = _pkg._session_was_rotated_by_compression(lease.db, lease.sid, lease.store)
    except Exception as _session_err:
        logger.warning(
            "compression session ownership lookup failed for session=%s (%s: %s) - skipping compression this cycle",
            lease.sid, error_type_name(_session_err), _session_err,
        )
        lease.release()
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="aborted", failure_class="session_ownership_unreadable",
            approx_tokens=approx_tokens, attempt_seed=attempt.seed,
        )
        return messages, _existing_system_prompt(agent, system_message)
    if not _parent_already_rotated:
        return None
    recovered_messages = _pkg._adopt_live_compression_child(agent, lease.db, lease.sid, lease.store)
    lease.release()
    _emit_bypassed_attempt_telemetry(
        agent, attempt.started_at, commit_status="skipped", failure_class="session_ownership_lost",
        approx_tokens=approx_tokens, attempt_seed=attempt.seed,
    )
    _existing_sp = _existing_system_prompt(agent, system_message)
    if recovered_messages is not None:
        logger.warning("compression recovery: stale session=%s adopted live child=%s", lease.sid, agent.session_id)
        return recovered_messages, _existing_sp
    logger.warning(
        "compression skipped: session=%s was already rotated by "
        "another compression path, but no unique live child could be adopted", lease.sid,
    )
    return messages, _existing_sp


def _adopt_grown_durable_parent(agent: Any, lease: _CompressionLease, messages: list) -> Optional[list]:
    """Return the durable parent transcript when it outgrew the in-memory snapshot.
    Rotation only (in-place never loses rows). The snapshot predates the lease: if durable grew, a writer
    committed a turn — ADOPT it (aborting wedged busy sessions forever). Length check only: in-memory edits of
    past turns are legal. Adoption advances ``lease.watermark`` to the snapshot's newest row, so publication
    clones only rows the snapshot does not already carry."""
    if lease.db is None or not lease.sid:
        return None
    if lease.store is not None:
        def durable_loader(_db: Any, sid: str, include_row_ids: bool = False) -> list[dict[str, Any]]:
            return _read_conversation(lease.store, sid, include_row_ids=include_row_ids)
    else:
        durable_loader = getattr(type(lease.db), "get_messages_as_conversation", None)
        if not callable(durable_loader):
            return None
    durable_parent = durable_loader(lease.db, lease.sid)
    if not (isinstance(durable_parent, list) and len(durable_parent) > len(messages)):
        return None
    # In-memory carries this turn's un-persisted user tail; flush it via the normal
    # rotation-boundary path before adopting, else skip adoption (would drop input).
    # The in-memory transcript carries the CURRENT turn's un-persisted user tail (anchored by
    # _persist_user_message_idx) that the durable snapshot read above does not contain yet. Flush that tail
    # through the normal rotation-boundary path (conversation_history = the already-durable prefix, #68196
    # boundary) BEFORE adopting, then re-read the durable parent so the adopted snapshot includes the live
    # input. If the flush fails (or the anchor is unknown), skip adoption entirely: replacing the in-memory
    # transcript with a snapshot that lacks the user's input would silently drop it from the summarized and
    # rotated history (#adopt-live-tail).
    _preflush_idx = getattr(agent, "_persist_user_message_idx", None)
    # No un-persisted tail means the transcript is fully durable: adopting the longer parent cannot drop input.
    _preflush_ok = True
    if isinstance(_preflush_idx, int) and 0 <= _preflush_idx < len(messages):
        _preflush_ok = False
        with contextlib.suppress(Exception):
            _preflush_ok = agent._flush_messages_to_session_db(messages, conversation_history=messages[:_preflush_idx])
    if not _preflush_ok:
        logger.warning(
            "compression: session=%s grew before lease (%d → %d msgs) but the pre-adoption flush of the "
            "live tail failed; skipping durable-snapshot adoption so un-persisted user input is kept",
            lease.sid, len(messages), len(durable_parent),
        )
        return None
    # Re-read after the flush so the adopted snapshot carries the just-persisted tail.
    durable_parent = durable_loader(lease.db, lease.sid, include_row_ids=True)
    if not (isinstance(durable_parent, list) and len(durable_parent) > len(messages)):
        return None
    adopted_row_ids = [rid for m in durable_parent if isinstance(rid := m.pop("_row_id", None), int)]
    if lease.watermark is not None and adopted_row_ids:
        lease.watermark = max(lease.watermark, *adopted_row_ids)
    logger.info(
        "compression: session=%s grew before lease (%d → %d msgs); adopting durable snapshot", lease.sid, len(messages),
        len(durable_parent),
    )
    return durable_parent


def _pre_compress_memory_context(agent: Any, messages: list, checkpoint_required: bool) -> str:
    """Provider ``on_pre_compress()`` insights to surface in the summary ("" if none).
    Raw messages stay the API v1 provider contract; normalized evidence goes only to API v2+ checkpoint
    providers inside MemoryManager.on_pre_compress(). Raises :class:`CompressionCheckpointUnavailable` when a
    required checkpoint cannot be taken."""
    memory_context = ""
    memory_manager = getattr(agent, "_memory_manager", None)
    evidence_messages = _direct_messages_for_pre_compress_memory(messages)
    # A detached review/side-question fork (no memory manager, session DB or persistence) cannot checkpoint by design.
    if checkpoint_required and getattr(agent, "_persist_disabled", False) and memory_manager is None:
        checkpoint_required = getattr(agent, "_session_db", None) is not None
    if checkpoint_required:
        supports_checkpoint = getattr(memory_manager, "supports_pre_compress_checkpoint", None)
        if memory_manager is None or not callable(supports_checkpoint):
            raise _checkpoint_incapable(f"no active provider implements checkpoint API v{PRE_COMPRESS_CHECKPOINT_API_VERSION}")
        try:
            compatible = bool(supports_checkpoint(PRE_COMPRESS_CHECKPOINT_API_VERSION))
        except Exception as exc:
            raise _checkpoint_blocked("provider capability probe failed") from exc
        if not compatible:
            raise _checkpoint_incapable(f"active provider does not implement checkpoint API v{PRE_COMPRESS_CHECKPOINT_API_VERSION}")
        try:
            _maybe_ctx = memory_manager.on_pre_compress(
                messages, evidence_messages=evidence_messages, require_checkpoint=True,
                checkpoint_api_version=PRE_COMPRESS_CHECKPOINT_API_VERSION,
            )
        except Exception as exc:
            logger.warning("Required pre-compress checkpoint failed (%s)", type(exc).__name__)
            raise _checkpoint_blocked(f"provider checkpoint API v{PRE_COMPRESS_CHECKPOINT_API_VERSION} failed") from exc
        if isinstance(_maybe_ctx, str):
            memory_context = sanitize_memory_context(_maybe_ctx)
    elif memory_manager:
        with contextlib.suppress(Exception):
            _maybe_ctx = memory_manager.on_pre_compress(messages, evidence_messages=evidence_messages)
            if isinstance(_maybe_ctx, str):
                memory_context = sanitize_memory_context(_maybe_ctx)
    return memory_context
