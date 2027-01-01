"""Context-engine seams and rotation: rebind, adopt/recover of rotated sessions, lock holder, heartbeat and lease refresher."""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import logging
import math
import os
import uuid
import threading
import time
from typing import Any, Optional
from agent.context_compressor_summary import accepts_keyword_argument
from storage_user_copy import error_type_name
from agent.session_activity import ActivityProvenance, normalize_activity_provenance
from process_identity import holder_namespace_token
from agent.conversation_compression_store import _read_conversation, _reopen_orphaned_parent
logger = logging.getLogger("agent.conversation_compression")
from agent.conversation_compression.message_fidelity import (
    _hand_off_metrics_segment,
)
from agent.conversation_compression.status import (
    _swallow,
    _TERMINAL_COMPRESSION_PROVENANCES,
    COMPACTION_HEARTBEAT_STATUS,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.conversation_compression.commit_fence import (
        CompressionCommitFence,
    )


_SHUTDOWN_RETRY_INTERVAL_SECONDS = 0.05
# A context engine may wait for compaction before reporting completion. Bound the host's
# retry loop so a persistent deferral cannot spin forever on a daemon thread.
_SHUTDOWN_RETRY_DEADLINE_SECONDS = 30.0


def _rebind_session_context(session_id: str) -> None:
    """Point the worker thread's session ContextVar and log context at ``session_id``."""
    try:
        from gateway.session_context import set_current_session_id
        set_current_session_id(session_id)
    except Exception:
        os.environ["HERMES_SESSION_ID"] = session_id
    with contextlib.suppress(Exception):
        from hermes_logging import set_session_context
        set_session_context(session_id)


def context_engine_persistence(hook, persistence):
    """``{"persistence": persistence}`` for a context engine hook that accepts that keyword, else ``{}``."""
    return {"persistence": persistence} if accepts_keyword_argument(hook, "persistence") else {}


def context_engine_session_db(agent, session_db):
    """The ``session_db`` the agent's context engine binds. The built-in compressor takes the agent's store; a plugin
    engine is outside code written against ``SessionDB``, so over a storage interface handle it takes the deprecated
    ``hermes_state.SessionDB`` on the same profile's store, one per agent (``close_context_engine_session_db``)."""
    from agent.context_compressor import ContextCompressor
    from persistence_assembly import Persistence

    if type(agent.context_compressor) is ContextCompressor or not isinstance(session_db, Persistence):
        return session_db
    plugin_db = getattr(agent, "_context_engine_session_db", None)
    if plugin_db is None:
        import hermes_state

        plugin_db = agent._context_engine_session_db = hermes_state._engine_session_db(
            agent.context_compressor, session_db.scope.profile_dir / "state.db", read_only=session_db.read_only)
    return plugin_db


def close_context_engine_session_db(agent):
    """Close the plugin context engine's ``SessionDB`` this agent opened, if any."""
    plugin_db, agent._context_engine_session_db = getattr(agent, "_context_engine_session_db", None), None
    if plugin_db is not None:
        plugin_db.close()


def shut_down_owned_context_engine(agent):
    """Shut down the plugin engine cloned for this one discarded agent; other agents keep their own.

    Dropping the reference is not enough: an engine with queued background work stays reachable from
    its scheduler, and its database handles stay open for the life of the process. ``shutdown()`` may
    wait for a running compaction, so it runs on its own thread. Only an explicit ``True`` result means
    that cleanup completed; ``False`` and the legacy ambiguous ``None`` keep ownership and are retried
    until a monotonic deadline. The ``SessionDB`` opened for the engine closes only after completion.
    Returns the thread, or ``None`` when the agent owns no such engine.
    """
    engine = getattr(agent, "context_compressor", None)
    if engine is None:
        return None
    shutdown = getattr(engine, "shutdown", None)
    if (
        getattr(engine, "_hermes_agent_clone", False) is not True
        or getattr(engine, "_hermes_agent_shutdown_started", False)
        or not callable(shutdown)
    ):
        return None
    engine._hermes_agent_shutdown_started = True
    plugin_db, agent._context_engine_session_db = getattr(agent, "_context_engine_session_db", None), None

    def restore_ownership():
        engine._hermes_agent_clone = True
        engine._hermes_agent_shutdown_started = False
        agent._context_engine_session_db = plugin_db

    def run():
        deadline = time.monotonic() + _SHUTDOWN_RETRY_DEADLINE_SECONDS
        try:
            while True:
                result = shutdown()
                if result is True:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # A timeout is not permission to close the SessionDB underneath an engine
                    # that still owns connections. Restore both so a later close can retry.
                    restore_ownership()
                    logger.warning("Context engine shutdown did not complete before its retry deadline")
                    return
                threading.Event().wait(min(_SHUTDOWN_RETRY_INTERVAL_SECONDS, remaining))
        except Exception:
            restore_ownership()
            logger.warning("Context engine shutdown failed for a discarded agent", exc_info=True)
            return
        if plugin_db is not None:
            try:
                plugin_db.close()
            except Exception:
                # The engine may already be closed, but the host-owned SessionDB is not.
                # Keep the clone owned so the next close retries both idempotent shutdown and close.
                restore_ownership()
                logger.warning("Context engine SessionDB close failed for a discarded agent", exc_info=True)
                return
        engine._hermes_agent_clone = False
        engine._hermes_agent_shutdown_started = False

    try:
        thread = threading.Thread(target=contextvars.copy_context().run, args=(run,),
                                  name="context-engine-shutdown", daemon=True)
        thread.start()
    except Exception:
        restore_ownership()
        raise
    return thread


def _adopt_live_compression_child(
    agent: Any, session_db: Any, parent_session_id: str, store: Any = None
) -> Optional[list[dict[str, Any]]]:
    """Move a stale compression contender onto the live continuation tip.
    Resolve and load first, then mutate the agent, so ambiguous lineage or an unreadable handoff fails closed.
    Uses the transitive ``get_compression_tip`` walk; a tip is adopted only while its row is still live.

    Resolution uses the canonical transitive walk ``get_compression_tip`` so a lineage with >=2 compression
    hops (root -> mid -> tip) recovers to the live tip — the depth-1 ``find_live_compression_child`` lookup
    this used to call finds no live *direct* child in that shape and skipped recovery (#82001). The tip walk
    returns the input id when no continuation exists, and a resolved tip is adopted only while its row is
    still live — both cases fail closed exactly as before. ``store`` is the writer handle beside ``session_db``.
    """
    if store is not None:
        def resolver(_db: Any, sid: str) -> str:
            return store.lineage.tip(sid)

        def row_getter(_db: Any, sid: str) -> Optional[dict[str, Any]]:
            record = store.sessions.get(sid)
            return None if record is None else {"ended_at": record.ended_at, "system_prompt": record.system_prompt}

        def loader(_db: Any, sid: str) -> list[dict[str, Any]]:
            return _read_conversation(store, sid)
    else:
        resolver = getattr(type(session_db), "get_compression_tip", None)
        row_getter = getattr(type(session_db), "get_session", None)
        loader = getattr(type(session_db), "get_messages_as_conversation", None)
        if not callable(resolver) or not callable(row_getter) or not callable(loader):
            return None
    tip = resolver(session_db, parent_session_id)
    if not tip or str(tip) == str(parent_session_id):
        return None
    child_session_id = str(tip)
    child = row_getter(session_db, child_session_id)
    if not isinstance(child, dict) or child.get("ended_at") is not None:
        return None
    recovered = loader(session_db, child_session_id)
    if not (isinstance(recovered, list) and recovered):
        return None
    # Revalidate after loading: the tip may have rotated or a competing
    # continuation may have appeared between the two DB reads.
    confirmed = resolver(session_db, parent_session_id)
    if not confirmed or str(confirmed) != child_session_id:
        return None
    agent.session_id = child_session_id
    _rebind_session_context(child_session_id)
    _hand_off_metrics_segment(parent_session_id, child_session_id)
    agent._session_db_created = True
    # The turn skips restore/rebuild while this slot is set, so it may hold only the child's own
    # prompt, and only when that prompt matches the current runtime (otherwise None -> rebuild).
    # Turn-start adoption runs before _restore_primary_runtime on purpose; a reject here is re-checked by the normal restore.
    from agent.conversation_loop import _stored_prompt_matches_runtime
    child_prompt = child.get("system_prompt")
    agent._cached_system_prompt = (
        child_prompt if child_prompt and _stored_prompt_matches_runtime(agent, child_prompt) else None
    )
    agent._last_flushed_db_idx = len(recovered)
    agent._flushed_db_message_session_id = child_session_id
    agent._flushed_db_message_ids = {id(message) for message in recovered if isinstance(message, dict)}
    on_session_start = getattr(agent.context_compressor, "on_session_start", None)
    if callable(on_session_start):
        with _swallow('context engine compression-child adoption failed: %s'):
            on_session_start(
                child_session_id, boundary_reason="compression", old_session_id=parent_session_id,
                session_db=context_engine_session_db(agent, session_db),
                platform=getattr(agent, "platform", None) or "cli",
                conversation_id=getattr(agent, "_gateway_session_key", None),
                **context_engine_persistence(on_session_start, store),
            )
    else:
        bind_state = getattr(agent.context_compressor, "bind_session_state", None)
        if callable(bind_state):
            with contextlib.suppress(Exception):
                bind_state(session_db=context_engine_session_db(agent, session_db), session_id=child_session_id,
                           **context_engine_persistence(bind_state, store))
    with _swallow('memory manager compression-child adoption failed: %s'):
        if agent._memory_manager:
            agent._memory_manager.on_session_switch(
                child_session_id, parent_session_id=parent_session_id, reset=False, reason="compression"
            )
    return recovered


def recover_rotated_compression_session(agent: Any) -> Optional[list[dict[str, Any]]]:
    """Recover a stale live agent before a new turn writes to its old parent."""
    import agent.conversation_compression as _pkg
    session_db = getattr(agent, "_session_db", None)
    session_id = getattr(agent, "session_id", None) or ""
    if session_db is None or not session_id:
        return None
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    try:
        if not _pkg._session_was_rotated_by_compression(session_db, session_id, store):
            return None
        # Rotation holds the parent lease until the child handoff is durable; wait
        # briefly rather than observe the parent-ended/child-empty intermediate state.
        holder_getter = getattr(session_db, "get_compression_lock_holder", None)
        for attempt in range(21):
            recovered = _pkg._adopt_live_compression_child(agent, session_db, session_id, store)
            if recovered is not None:
                return recovered
            if store is not None:
                holder = store.coordination.get_compression_lock_holder(session_id=session_id)
            else:
                holder = holder_getter(session_id) if callable(holder_getter) else None
            if not holder:
                _reopen_orphaned_parent(session_db, session_id, store)
                return None
            if attempt == 20:
                return None
            _pkg.time.sleep(0.05)
        return None
    except Exception as exc:
        logger.warning(
            "compression session recovery failed for session=%s (%s: %s)", session_id, error_type_name(exc), exc
        )
        return None


def _compression_lock_holder(agent: Any) -> str:
    """Build a unique lock holder id: ``pid[:pidns]:tid:agent-instance:uuid`` (pidns: see ``process_identity.holder_namespace_token``).
    pid+tid tell crashed holders apart; instance id and per-acquire uuid disambiguate co-resident/pooled agents."""
    return f"pid={os.getpid()}{holder_namespace_token()}:tid={threading.get_ident()}:agent={id(agent):x}:nonce={uuid.uuid4().hex[:8]}"


def _supported_compression_kwargs(
    compress_fn: Any, *, current_tokens: Optional[int], focus_topic: Optional[str], force: bool,
    memory_context: str, bypass_cooldown: bool = False,
) -> dict:
    """Return only compression kwargs accepted by an engine callable.
    Inspecting first keeps older plugin signatures compatible without catching ``TypeError`` and running a
    stateful compressor twice."""
    candidates = {"current_tokens": current_tokens, "focus_topic": focus_topic, "force": force}
    if bypass_cooldown:
        candidates["bypass_cooldown"] = True
    if memory_context:
        candidates["memory_context"] = memory_context
    try:
        parameters = inspect.signature(compress_fn).parameters
    except (TypeError, ValueError):
        # current_tokens has always been in the ContextEngine ABC; use the oldest call
        # shape when the callable has no inspectable signature.
        return {"current_tokens": current_tokens}
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return candidates
    return {name: value for name, value in candidates.items() if name in parameters}


class _CompressionActivityHeartbeat:
    """Refresh the agent inactivity tracker while compression blocks in an aux call."""

    def __init__(
        self, agent: Any, interval_seconds: float | None = None, *, emit_client_status: bool = False,
        commit_fence: Optional[CompressionCommitFence] = None,
    ) -> None:
        self._agent = agent
        self._commit_fence = commit_fence
        # Latched once host cancel/timeout wins or a terminal stamp is observed,
        # so a later UNKNOWN rewrite cannot re-arm a detached zombie heartbeat.
        self._suppressed = False
        if interval_seconds is None:
            interval_seconds = getattr(agent, "_compression_activity_heartbeat_interval", 60.0)
        try:
            interval_seconds = float(interval_seconds or 60.0)
            if not math.isfinite(interval_seconds):
                interval_seconds = 60.0
        except (TypeError, ValueError):
            interval_seconds = 60.0
        self._interval_seconds = max(0.1, interval_seconds)
        # Only a compression that opened a VISIBLE compaction phase (the
        # routine start status was emitted) keeps it alive with heartbeats;
        # quiet context engines emit neither (#98371 follow-up).
        self._emit_client_status = emit_client_status
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="compression-activity-heartbeat", daemon=True)

    def start(self) -> _CompressionActivityHeartbeat:
        # A new compression episode always republishes agent.compression even
        # if a prior timeout/cooldown stamp is still on the agent.
        self._suppressed = False
        self._touch("context compression started", allow_terminal_overwrite=True)
        self._thread.start()
        return self

    def stop(self, desc: str = "context compression completed") -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)
        # Host timeout already owns the terminal stamp; a detached worker's
        # late stop must not republish agent.compression / "completed".
        if self._should_suppress():
            return
        # Force persist: /compress never hits run_conversation's turn-end clear, so
        # durable labels would stay "in progress" for the 60s persist window.
        self._touch(desc, force_persist=True)

    def _should_suppress(self) -> bool:
        if not self._suppressed and self._commit_fence is not None and self._commit_fence.is_cancelled:
            self._suppressed = True
        return self._suppressed

    def _touch(self, desc: str, *, allow_terminal_overwrite: bool = False, force_persist: bool = False) -> None:
        with _swallow('compression activity heartbeat touch failed', exc_info=True):
            if not allow_terminal_overwrite:
                if self._should_suppress():
                    return
                current = normalize_activity_provenance(getattr(self._agent, "_last_activity_provenance", None))
                if current in _TERMINAL_COMPRESSION_PROVENANCES:
                    self._suppressed = True
                    return
            touch = getattr(self._agent, "_touch_activity", None)
            if callable(touch):
                # Re-check after reading provenance: host may cancel/stamp
                # TIMEOUT between the earlier guard and the write.
                if not allow_terminal_overwrite and self._should_suppress():
                    return
                touch(desc, provenance=ActivityProvenance.AGENT_COMPRESSION, force_persist=force_persist)

    def _emit_progress_status(self) -> None:
        """Re-publish the compacting status so remote transports see progress.

        Compression can stream for minutes with no deltas, tool events, or
        status lines reaching remote transports. Idle-progress watchdogs on
        those clients (e.g. the Android relay app's 180s turn watchdog)
        treat the silence as a dead turn and fire ``session.interrupt`` —
        killing a healthy compression mid-flight and rolling back its work,
        which retriggers on the next prompt and loops forever on sessions
        near the context ceiling (#98371).

        Routed through ``agent._emit_status`` like every other compaction
        status: same "lifecycle" key (gateways re-tag the marked text to
        ``compacting``; Telegram edits one bubble per key), same chat-platform
        filter, same CLI print path.
        """
        if not self._emit_client_status:
            return
        emit = getattr(self._agent, "_emit_status", None)
        if not callable(emit):
            return
        try:
            emit(COMPACTION_HEARTBEAT_STATUS)
        except Exception:
            logger.debug(
                "status emit error in compression heartbeat", exc_info=True
            )

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            if self._should_suppress():
                return
            self._touch("context compression in progress")
            self._emit_progress_status()


def _direct_messages_for_pre_compress_memory(messages: Any) -> list[dict[str, Any]]:
    """Return direct user/assistant evidence safe for memory checkpointing.
    Summaries, tool rows and system messages are omitted; assistant prose is kept with ``tool_calls``
    stripped, and pure tool-call wrappers are dropped."""
    # Deferred import: context_compressor → turn_context → this module would form an import cycle.
    from agent.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY
    direct_messages: list[dict[str, Any]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"user", "assistant"} or message.get(COMPRESSED_SUMMARY_METADATA_KEY):
            continue
        if role == "assistant" and message.get("tool_calls"):
            content = message.get("content")
            has_prose = bool(content.strip() if isinstance(content, str) else content)
            if not has_prose:
                continue
            message = {k: v for k, v in message.items() if k != "tool_calls"}
        direct_messages.append(message)
    return direct_messages


class _CompressionLockLeaseRefresher:
    def __init__(
        self, db: Any, session_id: str, holder: str, ttl_seconds: float, refresh_interval_seconds: float | None = None,
        store: Any = None,
    ) -> None:
        self._db = db
        self._store = store  # the writer handle beside ``db``; the refresh goes through it when set
        self._session_id = session_id
        self._holder = holder
        self._ttl_seconds = ttl_seconds
        if refresh_interval_seconds is None:
            refresh_interval_seconds = max(1.0, min(60.0, ttl_seconds / 2.0))
        self._refresh_interval_seconds = max(0.1, float(refresh_interval_seconds))
        # Tolerate transient refresh failures for at most one TTL so the lease cannot
        # outlive its TTL; floor 1 so interval >= ttl still tolerates one blip.
        self._max_consecutive_failures = max(1, int(self._ttl_seconds / self._refresh_interval_seconds))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="compression-lock-refresh", daemon=True)

    def start(self) -> _CompressionLockLeaseRefresher:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        # join() timing out mid-UPDATE is safe: daemon thread, and a late refresh on a
        # released lock is a rowcount-0 no-op. stop() does not guarantee quiescence.
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        # A single falsy refresh (transient DB blip) must not kill the lease; only
        # ttl/interval consecutive failures do, so a stuck refresher never outlives TTL.
        consecutive_failures = 0
        # Refresh immediately: work between try_acquire() and start() is charged to the
        # first lease, so on a short TTL it could expire before tick #1.
        first = True
        while first or not self._stop.wait(self._refresh_interval_seconds):
            if first:
                first = False
                if self._stop.is_set():
                    break
            refreshed = False
            with _swallow("compression lock refresh raised: %s"):
                if self._store is not None:
                    refreshed = self._store.coordination.refresh_compression_lock(
                        session_id=self._session_id, holder=self._holder, ttl_seconds=self._ttl_seconds)
                else:
                    refreshed = self._db.refresh_compression_lock(
                        self._session_id, self._holder, ttl_seconds=self._ttl_seconds)
            if refreshed:
                consecutive_failures = 0
                continue
            consecutive_failures += 1
            if consecutive_failures >= self._max_consecutive_failures:
                logger.debug(
                    "compression lock refresh failed %d times in a row; stopping lease refresher for session %s",
                    consecutive_failures, self._session_id,
                )
                break
