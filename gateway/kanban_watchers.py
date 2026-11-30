"""Kanban board watcher methods for GatewayRunner.

Background loops that subscribe to kanban boards, deliver notifications and
artifacts, and drive the multi-agent dispatcher. They use only ``self`` state,
so they live on a mixin ``GatewayRunner`` inherits. Per-tick work lives in
``kanban_watchers_notifier`` / ``kanban_watchers_dispatcher``; shared plumbing
in ``kanban_watchers_common``.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from gateway.kanban_watchers_common import (
    _acquire_singleton_lock,
    _kanban_dispatch_allowed,
    _release_singleton_lock,
    _resolve_auto_decompose_settings,
    _gc_retention_days,
    _to_thread_process_service,
    logger,
)
from gateway.kanban_watchers_notifier import _KanbanNotification, _notifier_collect
from gateway.kanban_watchers_dispatcher import (
    _DispatcherPhaseTimeout,
    _KanbanDispatcher,
    _log_spawn_results,
    _resolve_dispatcher_settings,
)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
_GC_INTERVAL_SECONDS = 3600.0
_HEALTH_WINDOW = 6
# How often the hang/stuck warnings repeat while a dispatcher tick is stuck
# (seconds). Class attribute on the mixin so tests can collapse the cadence.
_HUNG_WARN_SECONDS = 300.0


class GatewayKanbanWatchersMixin:
    """Kanban watcher / notifier / dispatcher loops for GatewayRunner."""

    def _owns_kanban_dispatcher_lock(self) -> bool:
        return getattr(self, "_kanban_dispatcher_lock_handle", None) is not None

    def _release_kanban_dispatcher_lock(self) -> None:
        """Clear notifier-visible ownership before releasing the OS lock."""
        handle = getattr(self, "_kanban_dispatcher_lock_handle", None)
        self._kanban_dispatcher_lock_handle = None
        _release_singleton_lock(handle)

    async def _sleep_between_ticks(self, interval: float) -> None:
        """Sleep *interval* (floored to 1s) in 1s slices so stop() never waits a full interval."""
        interval = max(interval, 1.0)
        slept = 0.0
        while slept < interval and self._running:
            await asyncio.sleep(min(1.0, interval - slept))
            slept += 1.0

    async def _kanban_notifier_watcher(self, interval: float = 5.0) -> None:
        """Poll ``kanban_notify_subs`` and deliver terminal events to users.

        Per subscription, claims ``task_events`` newer than the stored cursor
        (kinds in TERMINAL_KINDS), sends one message per event, then advances
        the cursor. The subscription is removed only when the task is
        ``archived``: ``done`` is reversible, so the cursor — not unsubscribing
        — is the dedup mechanism (unsub-on-terminal dropped users when the
        dispatcher respawned a crashed task). All SQLite work runs in a thread;
        one tick's failure never stops the next.
        """
        try:
            from hermes_cli.config import load_config as _load_config

            cfg = _load_config()
            kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
        except Exception as exc:
            logger.warning("kanban notifier: cannot load config (%s); continuing enabled", exc)
            kanban_cfg = {}
        if not kanban_cfg.get("notify_in_gateway", True):
            logger.info("kanban notifier: disabled via config kanban.notify_in_gateway=false")
            return

        from gateway.config import Platform as _Platform
        try:
            from hermes_cli import kanban_db as _kb
        except Exception:
            logger.warning("kanban notifier: kanban_db not importable; notifier disabled")
            return

        sub_fail_counts: dict[tuple, int] = getattr(self, "_kanban_sub_fail_counts", {})
        self._kanban_sub_fail_counts = sub_fail_counts
        notifier_profile = getattr(self, "_kanban_notifier_profile", None) or self._active_profile_name()
        self._kanban_notifier_profile = notifier_profile

        # Initial delay so the gateway can finish wiring adapters.
        await asyncio.sleep(5)

        # Stale done-sub GC: subs survive ``done``, so boards that never
        # archive would accumulate rows scanned every tick. One DELETE per
        # board, at startup (0 → first tick) and at most hourly.
        _gc_next_at = 0.0

        while self._running:
            try:
                _gc_due = time.monotonic() >= _gc_next_at
                _retention = 30
                if _gc_due:
                    _gc_next_at = time.monotonic() + _GC_INTERVAL_SECONDS
                    _retention = _gc_retention_days()

                deliveries = await asyncio.to_thread(
                    _notifier_collect, self, _kb,
                    notifier_profile=notifier_profile, gc_due=_gc_due, gc_retention_days=_retention,
                )
                for d in deliveries:
                    await _KanbanNotification(
                        self, d, platform_cls=_Platform, sub_fail_counts=sub_fail_counts,
                    ).deliver()
            except Exception as exc:
                logger.warning("kanban notifier tick failed: %s", exc)
            await self._sleep_between_ticks(interval)

    def _kanban_sub_op(self, board: Optional[str], op: str, sub: dict, **extra: Any) -> None:
        """Sync helper (runs in to_thread): call ``kanban_db_notify.<op>`` for one subscription on its board."""
        from hermes_cli import kanban_db as _kb
        from hermes_cli import kanban_db_connect as _kbc
        from hermes_cli import kanban_db_notify as _kbn
        # Cursor writes are machine flow: the sub's board slug must resolve
        # through the env pin on a dispatcher-pinned box (same as the notifier
        # tick), or advance/rewind land on a per-slug DB the notifier never
        # reads and cursors silently reset.
        with _kb.pin_first_board_resolution():
            conn = _kbc.connect(board=board)
            try:
                getattr(_kbn, op)(
                    conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
                    thread_id=sub.get("thread_id") or "", **extra,
                )
            finally:
                conn.close()

    def _kanban_advance(self, sub: dict, cursor: int, board: Optional[str] = None) -> None:
        self._kanban_sub_op(board, "advance_notify_cursor", sub, new_cursor=cursor)

    def _kanban_unsub(self, sub: dict, board: Optional[str] = None) -> None:
        self._kanban_sub_op(board, "remove_notify_sub", sub)

    def _kanban_rewind(self, sub: dict, claimed_cursor: int, old_cursor: int, board: Optional[str] = None) -> None:
        """Undo a claimed notification cursor after send failure."""
        self._kanban_sub_op(board, "rewind_notify_cursor", sub, claimed_cursor=claimed_cursor, old_cursor=old_cursor)

    async def _deliver_kanban_artifacts(self, *, adapter, chat_id: str, metadata: dict, event_payload: Optional[dict], task) -> None:
        """Upload artifact files referenced by a completed kanban task.

        Sources, in priority order: ``event_payload['artifacts']``,
        ``event_payload['summary']``, then ``task.result`` (legacy). Paths are
        deduplicated, missing files are skipped (may be mentioned for
        reference only), and upload errors are logged, never raised.
        """
        raw_paths: list[str] = []
        prose_paths: list[str] = []
        if isinstance(event_payload, dict):
            raw = event_payload.get("artifacts")
            if isinstance(raw, (list, tuple)):
                raw_paths += [item for item in raw if isinstance(item, str)]
            summary = event_payload.get("summary")
            if isinstance(summary, str) and summary:
                prose_paths += adapter.extract_local_files(summary)[0]
        if task is not None and getattr(task, "result", None):
            prose_paths += adapter.extract_local_files(str(task.result))[0]
        # A staged copy and the scratch original it was copied from are the
        # same deliverable; on a review handoff the original still exists, so
        # prose mentions of it must not upload the file a second time.
        staged_names = {os.path.basename(p) for p in raw_paths}
        raw_paths += [p for p in prose_paths if os.path.basename(p) not in staged_names]
        candidates: list[str] = []
        for path in raw_paths:
            expanded = os.path.expanduser(path) if path else ""
            if expanded and expanded not in candidates and os.path.isfile(expanded):
                candidates.append(expanded)
        if not candidates:
            return

        from gateway.platforms.base import BasePlatformAdapter
        candidates = BasePlatformAdapter.filter_local_delivery_paths(candidates)
        if not candidates:
            return

        from urllib.parse import quote as _quote

        # Images ride one send_multiple_images call (batch uploads on Signal/Slack).
        image_paths = [p for p in candidates if Path(p).suffix.lower() in _IMAGE_EXTS]
        other_paths = [p for p in candidates if Path(p).suffix.lower() not in _IMAGE_EXTS]
        if image_paths:
            try:
                batch = [(f"file://{_quote(p)}", "") for p in image_paths]
                await adapter.send_multiple_images(chat_id=chat_id, images=batch, metadata=metadata)
            except Exception as exc:
                logger.warning("kanban notifier: image batch upload failed: %s", exc)
        for path in other_paths:
            try:
                if Path(path).suffix.lower() in _VIDEO_EXTS:
                    await adapter.send_video(chat_id=chat_id, video_path=path, metadata=metadata)
                else:
                    await adapter.send_document(chat_id=chat_id, file_path=path, metadata=metadata)
            except Exception as exc:
                logger.warning("kanban notifier: artifact upload (%s) failed: %s", path, exc)

    def _kanban_dispatcher_boot(self) -> Optional[tuple]:
        """Resolve config, kanban_db and the singleton lock; None when the dispatcher must not run.

        Config is read once at boot (restart to apply), except the auto-decompose
        toggle which is re-read every tick. The env var is an escape hatch to
        disable without editing YAML.
        """
        try:
            from hermes_cli.config import load_config as _load_config
        except Exception:
            logger.warning("kanban dispatcher: config loader unavailable; disabled")
            return None
        env_override = os.environ.get("HERMES_KANBAN_DISPATCH_IN_GATEWAY", "").strip().lower()
        if env_override in {"0", "false", "no", "off"}:
            logger.info("kanban dispatcher: disabled via HERMES_KANBAN_DISPATCH_IN_GATEWAY env")
            return None
        try:
            cfg = _load_config()
        except Exception as exc:
            logger.warning("kanban dispatcher: cannot load config (%s); disabled", exc)
            return None
        kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
        if not kanban_cfg.get("dispatch_in_gateway", True):
            logger.info("kanban dispatcher: disabled via config kanban.dispatch_in_gateway=false")
            return None
        try:
            from hermes_cli import kanban_db as _kb
        except Exception:
            logger.warning("kanban dispatcher: kanban_db not importable; dispatcher disabled")
            return None

        # Single-dispatcher backstop (see _acquire_singleton_lock). The lock
        # lives at the machine-global kanban root, so it serialises ALL gateways.
        self._kanban_dispatcher_lock_handle = None
        _lock_path = _kb.kanban_home() / "kanban" / ".dispatcher.lock"
        _lock_handle, _lock_state = _acquire_singleton_lock(_lock_path)
        if _lock_state == "contended":
            logger.info("kanban dispatcher: another gateway already holds the dispatcher "
                        "lock (%s); this gateway will NOT dispatch.", _lock_path)
            return None
        if _lock_state == "held":
            self._kanban_dispatcher_lock_handle = _lock_handle  # hold for process lifetime
            logger.info("kanban dispatcher: holding singleton dispatcher lock (%s)", _lock_path)
        else:
            logger.warning("kanban dispatcher: advisory lock unavailable at %s; proceeding "
                           "on config control alone.", _lock_path)
        return _load_config, _kb, kanban_cfg

    async def _dispatcher_phase(self, phase: str, timeout: float, fn, /, *args):
        """Run one dispatcher tick phase in a thread with a deadline.

        t_8b8889bb: on 2026-11-28 an embedded tick awaited a thread that never
        returned. ``_spawn_supervised`` respawns loops that DIE but a HUNG loop
        looks healthy, and the "kanban dispatcher stuck" warning lives inside
        the same frozen coroutine — so the gateway went perfectly silent for
        hours while CLI dispatch kept working. This wrapper makes a hung phase
        loud (ERROR the moment the deadline blows), keeps the stuck bookkeeping
        for the loop's stuck warning, and records the phase as in-flight so the
        loop SKIPS ticks instead of fanning out concurrent dispatchers over the
        same DB (concurrent claims/checkpoints are exactly what the singleton
        lock exists to prevent).

        Python cannot kill the stuck thread; the entry clears when the thread
        itself returns (``_tracked``'s finally), and the late return is logged
        as discarded. ``timeout <= 0`` disables the deadline (pre-fix wait).
        """
        loop = asyncio.get_running_loop()
        # Lazily created per instance (runner __init__ may be bypassed in
        # tests; a class-level dict would be shared mutable state).
        inflight = getattr(self, "_kanban_dispatcher_inflight", None)
        if inflight is None:
            inflight = self._kanban_dispatcher_inflight = {}
        hb: dict[str, Any] = getattr(self, "_kanban_dispatcher_heartbeat", None)
        if hb is None:
            hb = self._kanban_dispatcher_heartbeat = {"last_tick_completed_at": 0.0}
        hb["phase"] = phase
        hb["phase_started_at"] = time.time()

        returned = threading.Event()
        timed_out = [False]

        def _tracked():
            # The thread's own finally is the ONLY place the in-flight entry
            # clears: the awaited future can settle early (cancelled by
            # wait_for) while this thread is still stuck, and clearing then
            # would re-open the concurrent-tick door.
            try:
                return fn(*args)
            finally:
                returned.set()
                if timed_out[0]:
                    stuck_for = time.monotonic() - started
                    loop.call_soon_threadsafe(
                        logger.info,
                        "kanban dispatcher: phase '%s' finally returned after "
                        "%.1fs stuck — its late result is discarded",
                        phase, stuck_for,
                    )
                inflight.pop(phase, None)

        started = time.monotonic()
        inflight[phase] = {"started": started, "since_boot": hb["phase_started_at"]}
        # Via _to_thread_process_service (fresh empty context) so the process-
        # owned writer keeps tripping the delegated-child DB guard correctly,
        # exactly like the pre-watchdog tick did.
        fut = asyncio.ensure_future(_to_thread_process_service(_tracked))
        try:
            return await asyncio.wait_for(fut, timeout if timeout > 0 else None)
        except TimeoutError as exc:
            timed_out[0] = True
            hb["phase_timed_out_at"] = time.time()
            raise _DispatcherPhaseTimeout(phase, timeout) from exc

    def _kanban_dispatcher_stuck_phase(self) -> Optional[str]:
        """Name of the oldest still-in-flight tick phase, or None.

        While this is non-None the loop must not start another board tick: the
        previous tick's thread still holds (or may still hold) the DB
        connection and claim bookkeeping of that tick.
        """
        inflight = getattr(self, "_kanban_dispatcher_inflight", None) or {}
        if not inflight:
            return None
        return min(inflight.items(), key=lambda kv: kv[1]["started"])[0]

    async def _kanban_dispatcher_watcher(self) -> None:
        """Embedded kanban dispatcher — one tick every `dispatch_interval_seconds`.

        Gated by `kanban.dispatch_in_gateway` (default True); when false the
        loop exits and an external `hermes kanban daemon` is expected. Each
        tick runs :func:`kanban_db_dispatch.dispatch_once` in a thread; one tick's
        failure never stops the next. Shutdown: ``self._running`` is checked
        between ticks and the in-flight ``to_thread`` returns on its own.

        Hang watchdog (t_8b8889bb): every tick phase goes through
        :meth:`_dispatcher_phase` with a per-phase deadline
        (``kanban.dispatch_tick_timeout_seconds``, default 10 intervals floored
        at 600s). A blown deadline is a loud ERROR plus a repeating stuck
        warning that KEEPS COUNT while the thread is frozen (the pre-fix
        warning shared the frozen coroutine and went silent exactly when it
        should have shouted), and ticks are skipped until the thread returns.
        The loop coroutine itself never blocks on the stuck thread, so
        ``_spawn_supervised`` supervision, the heartbeat stamp, and the stuck
        warning all survive a hang — self-healing the moment the block clears.
        """
        boot = self._kanban_dispatcher_boot()
        if boot is None:
            return
        _load_config, _kb, kanban_cfg = boot
        settings = _resolve_dispatcher_settings(kanban_cfg, _kb)
        interval = settings.interval
        tick_timeout = settings.tick_timeout_seconds

        # Initial delay so adapters are wired before workers spawn (matches the notifier).
        await asyncio.sleep(5)

        # Health telemetry (mirrors `_cmd_daemon`): warn when the ready queue
        # is non-empty but spawns are 0 for N consecutive ticks — usually a
        # broken PATH, missing venv, or credential loss.
        bad_ticks = 0
        last_warn_at = 0.0
        results: Optional[list] = None
        ready_pending = False
        dispatcher = _KanbanDispatcher(_kb, settings)

        logger.info("kanban dispatcher: embedded in gateway (interval=%.1fs)", interval)
        while self._running:
            hung = False
            stuck_phase = self._kanban_dispatcher_stuck_phase()
            if stuck_phase is not None:
                # A previous tick's thread is still in flight. Everything that
                # does NOT touch the board DB still runs, so this iteration
                # still produces log lines and still counts toward the stuck
                # warning below — the loop must never go silent on a hang.
                hung = True
            else:
                try:
                    # Reap zombies before per-board work so a board DB failure
                    # cannot block cleanup of unrelated workers.
                    from hermes_cli import kanban_db_dispatch as _kbd
                    pids = await self._dispatcher_phase(
                        "reap_workers", tick_timeout, _kbd.reap_worker_zombies)
                    if pids:
                        logger.info("kanban dispatcher: reaped %d zombie worker(s), pids=%s", len(pids), pids)
                except _DispatcherPhaseTimeout as exc:
                    hung = True
                    logger.error(
                        "kanban dispatcher: %s — the tick thread is HUNG and "
                        "still running (DB lock, I/O stall, or CPU starvation). "
                        "Board ticks SKIPPED until it returns. Ops workaround: "
                        "manual `hermes kanban --board <board> dispatch`.", exc)
                except Exception:
                    logger.exception("kanban dispatcher: zombie reaper failed")

            if not hung:
                try:
                    # Emergency stop (`hermes pause`): no auto-decompose or
                    # dispatch while paused; running workers finish naturally.
                    if not _kanban_dispatch_allowed():
                        bad_ticks = 0
                    else:
                        # Re-read the auto-decompose toggle live so disabling it
                        # takes effect on the next tick, not on restart.
                        _ad_enabled, _ad_per_tick = _resolve_auto_decompose_settings(_load_config)
                        # See #49638.
                        if _ad_enabled:
                            await self._dispatcher_phase(
                                "auto_decompose", tick_timeout,
                                dispatcher.auto_decompose_tick, _ad_per_tick)
                        results = await self._dispatcher_phase(
                            "tick_once", tick_timeout, dispatcher.tick_once)
                        any_spawned = _log_spawn_results(results)
                        ready_pending = await self._dispatcher_phase(
                            "ready_probe", tick_timeout, dispatcher.ready_nonempty)
                        bad_ticks = bad_ticks + 1 if ready_pending and not any_spawned else 0
                except _DispatcherPhaseTimeout as exc:
                    hung = True
                    logger.error(
                        "kanban dispatcher: %s — the tick thread is HUNG and "
                        "still running (DB lock, I/O stall, or CPU starvation). "
                        "This matches the 2026-11-28 silent stall where CLI "
                        "dispatch worked while the embedded tick froze. Board "
                        "ticks SKIPPED until it returns; no concurrent fan-out "
                        "will pile on. Ops workaround meanwhile: manual "
                        "`hermes kanban --board <board> dispatch`.", exc)
                except asyncio.CancelledError:
                    logger.debug("kanban dispatcher: cancelled")
                    self._release_kanban_dispatcher_lock()
                    raise
                except Exception:
                    logger.exception("kanban dispatcher: unexpected watcher error")

            if hung and ready_pending:
                # The 2026-11-28 lesson: a hang ALSO means ready work is
                # backed up, so it feeds the same health counter — the stuck
                # warning keeps counting (and firing) while the thread is
                # frozen instead of going silent with the tick.
                bad_ticks += 1

            now = time.monotonic()
            if bad_ticks >= _HEALTH_WINDOW and now - last_warn_at >= _HUNG_WARN_SECONDS:
                stuck_phase = self._kanban_dispatcher_stuck_phase()
                if stuck_phase is not None:
                    _inflight = getattr(self, "_kanban_dispatcher_inflight", None) or {}
                    age = now - _inflight[stuck_phase]["started"]
                    logger.warning(
                        "kanban dispatcher stuck: tick phase '%s' has been in "
                        "flight for %.0fs and the ready queue is non-empty "
                        "(%d ticks with no spawn). Ticks are being SKIPPED, "
                        "not failing — the stuck thread is not killed and no "
                        "concurrent dispatch is attempted. Investigate the "
                        "block; ops workaround: `hermes kanban --board "
                        "<board> dispatch` from CLI (proven safe: singleton "
                        "lock serialises claim+spawn).",
                        stuck_phase, age, bad_ticks,
                    )
                else:
                    held = ""
                    try:
                        from hermes_cli import kanban_db_dispatch as _kbd
                        held = _kbd.describe_suppression(
                            res for _slug, res in (results or []))
                    except Exception:
                        pass
                    logger.warning(
                        "kanban dispatcher stuck: ready queue non-empty for "
                        "%d consecutive ticks but 0 workers spawned.%s Check "
                        "profile health (venv, PATH, credentials) and "
                        "`hermes kanban list --status ready`.",
                        bad_ticks, f" Last tick held back: {held}." if held else "",
                    )
                last_warn_at = now

            hb = getattr(self, "_kanban_dispatcher_heartbeat", None)
            if hb is not None and not hung:
                hb["last_tick_completed_at"] = time.time()

            await self._sleep_between_ticks(interval)

        self._release_kanban_dispatcher_lock()
