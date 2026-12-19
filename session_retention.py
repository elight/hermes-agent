"""Post-commit work of the session delete, prune and archive verbs, and the automatic archive and prune passes, over the persistence contracts.

A delete or prune verb returns the ids it removed; its caller runs ``after_sessions_removed`` right after the verb commits: the ``on_session_delete`` plugin hook, then retired-media collection, then transcript-file removal. An archive that hid rows runs ``emit_session_deleted`` with ``reason="archive"``. The plugin dispatch, the media release and the spillover reference scan are application services, imported where they run.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional, Sequence

from hermes_startup_watchdog import report_startup_progress
from persistence.core.admin import AdminUnsupported, StoreAdmin
from persistence.core.artifacts import SessionArtifacts
from persistence.core.identity import SessionId
from persistence.housekeeping.maintenance import AUTO_PRUNE_STALE_OPEN_SOURCES, PruneCriteria

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

#: The automatic VACUUM runs only when more than this fraction of the store's pages is free.
AUTO_VACUUM_MIN_FREELIST_RATIO = 0.25
#: Online (incremental) reclaim is nearly free — it moves only tail pages and never retires a WAL
#: generation — so it runs at a lower freelist fraction than the full rewrite.
ONLINE_RECLAIM_MIN_FREELIST_RATIO = 0.15
#: A mode-0 (pre-incremental) file blocked from its one-time conversion VACUUM alerts the operator
#: from this fraction up: below it the stranding costs little; above it growth outruns reuse.
RECLAIM_DEFER_ALERT_RATIO = 0.25


def emit_session_deleted(store_home, deleted_ids, *, reason, primary=None, sessions_dir=None):
    """Fire ``on_session_delete`` after a committed delete or deliberate archive.

    Call right after the write commits (before follow-up cleanup that can raise), with the ids it removed or, for ``reason="archive"``, hid. *primary* is the session the caller asked for; without it the first id stands in (bulk sweeps). ``deleted_ids`` rides along when more than one row went. Dispatch runs under the store's own profile home *store_home*, so a process touching another profile's store reaches THAT profile's plugins. Late-bound and fail-open: never breaks the delete.
    """
    ids = sorted({sid for sid in (deleted_ids or ()) if isinstance(sid, str) and sid})
    if not ids:
        return
    try:
        from hermes_cli.lifecycle import invoke_hook
        from hermes_constants import (
            get_hermes_home, profile_name_for_home, reset_hermes_home_override, set_hermes_home_override,
        )

        home = os.path.abspath(os.fspath(store_home))
        profile = profile_name_for_home(home)
        payload: dict = {"session_id": primary if primary in ids else ids[0], "reason": reason, "profile": profile}
        if len(ids) > 1:
            payload["deleted_ids"] = ids
        if sessions_dir is not None:
            payload["sessions_dir"] = str(sessions_dir)
        rebind = profile is not None and os.path.realpath(home) != os.path.realpath(get_hermes_home())
        # health: allow HX016 -- main's on_session_delete dispatch binds the store's whole profile, as it does at the pin
        token = set_hermes_home_override(home) if rebind else None
        try:
            invoke_hook("on_session_delete", **payload)
        finally:
            if token is not None:
                reset_hermes_home_override(token)
    except Exception:
        logger.warning("on_session_delete dispatch failed", exc_info=True)


def remove_session_files(sessions_dir: Optional[Path], session_ids: Sequence[str]) -> None:
    """Remove each id's ``<id>.json``/``.jsonl``, the legacy ``session_<id>.json`` snapshot, and gateway ``request_dump_<id>_*.json``, listing the directory once for the whole batch; OSError is swallowed so a filesystem hiccup never blocks a store operation. Every historical writer name is swept because a deleted session's snapshot can carry plaintext secrets."""
    if sessions_dir is not None:
        SessionArtifacts(Path(sessions_dir)).remove_for(SessionId(sid) for sid in session_ids)


def collect_retired_spillover(store, store_home) -> None:
    """Unlink retired archives (spillover, and the proactive prune's originals) no surviving message references (a branch or compression sibling sharing the pointer keeps it until it dies too), then drop the collected candidates. A candidate is a spillover basename or a ``cache/pruned/<name>`` reference. Unknown reference set for a directory: keep its files and candidates."""
    from session_rules.media import PRUNED_SUBDIR, SPILLOVER_SUBDIR
    from tools.results import referenced_spillover_names
    by_dir: dict[str, list[tuple[str, str]]] = {}
    for key, ref in store.admissions.retired_candidates("spillover"):
        subdir, name = (PRUNED_SUBDIR, ref[len(PRUNED_SUBDIR) + 1:]) if ref.startswith(PRUNED_SUBDIR + "/") else (SPILLOVER_SUBDIR, ref)
        by_dir.setdefault(subdir, []).append((key, name))
    done = []
    for subdir, rows in by_dir.items():
        archive_dir = Path(store_home) / subdir
        if (referenced := referenced_spillover_names(archive_dir)) is None:
            continue
        for key, name in rows:
            try:
                if name not in referenced:
                    (archive_dir / name).unlink(missing_ok=True)
            except OSError:
                continue  # stays a candidate for the next delete/prune pass
            done.append(key)
    if done:
        store.admissions.drop_retired_candidates(done)


def collect_retired_media(store, store_home) -> None:
    """Release retired media candidates no admission or retained transcript row owns, and drop the candidates whose file is gone; spillover candidates first. Synchronous store reads and writes: async callers run it off the event loop."""
    from gateway.session_ingress_media import release_unheld_media
    collect_retired_spillover(store, store_home)
    rows = store.admissions.retired_candidates("media")
    if rows:
        release_unheld_media(store, [reference for _key, reference in rows])
        gone = [key for key, reference in rows if not Path(reference["path"]).exists()]
        if gone:
            store.admissions.drop_retired_candidates(gone)


def after_sessions_removed(store, store_home, removed_ids: Sequence[str], *, reason: str, primary: Optional[str] = None,
                           sessions_dir: Optional[Path] = None) -> None:
    """The work a delete or prune runs after its write commits, in order: the plugin hook over *removed_ids*, retired-media collection (also when nothing was removed), then the transcript files of every removed id under *sessions_dir*."""
    emit_session_deleted(store_home, removed_ids, reason=reason, primary=primary, sessions_dir=sessions_dir)
    collect_retired_media(store, store_home)
    if removed_ids:
        remove_session_files(sessions_dir, removed_ids)


def archive_sessions(store, store_home, older_than_days: Optional[float] = None, source: Optional[str] = None, *,
                     criteria: PruneCriteria = PruneCriteria()) -> int:
    """Bulk soft-hide with the prune filter surface, archiving each match's lineage as a unit; idempotent. Returns the matches. Unarchived rows only unless ``criteria.archived`` says otherwise. A lineage is matched through its TIP only: an old compression ancestor never qualifies on its own age, or the fan-out would hide an open, recently active continuation."""
    criteria = replace(criteria, archived=False if criteria.archived is None else criteria.archived, lineage_tips_only=True)
    rows = store.maintenance.list_prune_candidates(older_than_days, source, criteria=criteria)
    for row in rows:
        change = store.sessions.set_archived(row.session_id, True)
        emit_session_deleted(store_home, change.archived_ids, reason="archive", primary=row.session_id)
    return len(rows)


def run_auto_archive(store, idle_days: float = 3, min_interval_hours: int = 24, exclude_pinned: bool = True) -> dict[str, Any]:
    """Idempotent, non-destructive auto-archive of sessions idle for ``idle_days``; the ``last_auto_archive`` state key gates runs within ``min_interval_hours``. Never raises."""
    result: dict[str, Any] = {"skipped": False, "archived": 0}
    try:
        now = time.time()
        try:
            last = float(store.state_meta.get("last_auto_archive") or 0.0)
        except (TypeError, ValueError):
            last = 0.0  # corrupt meta; treat as no prior run
        if last and now - last < min_interval_hours * 3600:
            result["skipped"] = True
            return result
        # Startup-watchdog lease: the archive sweep is I/O-bound (near-zero CPU),
        # which the watchdog's CPU fallback misreads as a parked deadlock.
        # No-op when the watchdog is not armed; never raises.
        report_startup_progress(900.0, phase="state_db_auto_archive")
        ids = () if idle_days is None else store.maintenance.list_idle_archive_candidates(idle_days, exclude_pinned=exclude_pinned)
        for session_id in ids:
            # Sweep provenance: a later compression/resume of this lineage un-hides it.
            store.maintenance.auto_archive_lineage(session_id)
        archived = result["archived"] = len(ids)
        # Record even a zero-archive run so we don't re-sweep every call.
        store.state_meta.set("last_auto_archive", str(now))
        if archived > 0:
            logger.info(
                "state.db auto-archive: archived %d session(s) idle >= %s days", archived, idle_days,
            )
    except Exception as exc:  # health: allow BLE001 -- the automatic archive never raises; the error rides in the result
        logger.warning("state.db auto-archive failed: %s", exc)
        result["error"] = str(exc)
    return result


def _seconds_since(now: float, raw) -> Optional[float]:
    """Age of a state key timestamp; None when unset or corrupt (= no prior run)."""
    try:
        return now - float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _reclaim_after_prune(store, admin: StoreAdmin, result: dict[str, Any], *, now: float,
                         min_vacuum_freelist_ratio: float) -> None:
    """VACUUM / online-reclaim decision tree for a prune that freed rows (mutates *result*).

    The exclusive full rewrite is automatic only while no other holder exists. While holders
    exist: an INCREMENTAL file hands its tail pages back online; a mode-none file at
    ``RECLAIM_DEFER_ALERT_RATIO`` or above warns loudly (one-time conversion via
    ``hermes sessions vacuum``). Reclaim/VACUUM failures never spoil the prune result.
    """
    result["freelist_ratio"] = ratio = admin.freelist_ratio()
    # The ratio gate runs BEFORE the holder scan: on a 30+ process box the holder scan is
    # a full psutil walk. Skip only when NEITHER arm has anything to win: a full VACUUM
    # needs the ratio above its (injectable) threshold, and online reclaim needs the
    # 15% floor — between the floors an INCREMENTAL file can still hand tail pages back.
    if ratio is not None and ratio <= min_vacuum_freelist_ratio and ratio < ONLINE_RECLAIM_MIN_FREELIST_RATIO:
        logger.debug("state.db auto-maintenance: skipping VACUUM, only "
                     "%.1f%% of pages reclaimable (threshold %.0f%%)",
                     ratio * 100.0, min_vacuum_freelist_ratio * 100.0)
    else:
        # VACUUM retires the store generation another writer still holds, which every agent
        # then refuses turns in: automatic maintenance only ever SKIPS while a holder exists.
        holders = admin.vacuum_blockers()
        if holders:
            result["vacuum_skipped_holders"] = len(holders)
            logger.debug(
                "state.db auto-maintenance: skipping VACUUM, %d other process(es) hold the "
                "store or a WAL sidecar (%s)",
                len(holders), ", ".join(f"{pid}:{target}" for pid, target in holders[:3]))
            # Online reclaim arm. A full VACUUM needs the store to ourselves, but an INCREMENTAL
            # file can hand its tail pages back RIGHT NOW: PRAGMA incremental_vacuum only moves
            # pages at/after the trusted-page mark, holds the write lock per page batch, and —
            # unlike the full rewrite — never issues the TRUNCATE checkpoint that retires the WAL
            # generation sibling writers hold. This is what makes shrinkage possible on a live
            # multiplexed gateway, where the holder gate above otherwise means VACUUM never runs.
            if ratio is not None and ratio >= ONLINE_RECLAIM_MIN_FREELIST_RATIO:
                mode = admin.auto_vacuum_mode()
                if mode == "incremental":
                    try:
                        reclaimed = admin.incremental_reclaim()
                    except Exception as exc:  # health: allow BLE001 -- a reclaim hiccup leaves the prune result standing
                        reclaimed = None
                        logger.warning("Incremental reclaim on state.db failed: %s (pages stay reserved for "
                                       "in-place reuse: growth stops, size does not shrink)", exc)
                    if reclaimed is None and "reclaim_pages" not in result:
                        logger.warning("Incremental reclaim on state.db reported no progress; pages stay "
                                       "reserved for in-place reuse")
                    elif reclaimed is not None and reclaimed > 0:
                        result["reclaim_pages"] = reclaimed
                        logger.info("state.db online reclaim: reclaimed %d free page(s) while %d process(es) "
                                    "hold the store", reclaimed, len(holders))
                elif ratio >= RECLAIM_DEFER_ALERT_RATIO:
                    # auto_vacuum=none (a file born before conversion): stranding until the one-time
                    # full-VACUUM conversion, and holders block that conversion. Silent unbounded
                    # growth is the worst outcome — say so, loudly, with the operator's next step.
                    result["reclaim_deferred"] = True
                    logger.warning(
                        "state.db reclaim DEFERRED: %.1f%% of pages are free but the file is "
                        "auto_vacuum=none and %d process(es) hold the store, so VACUUM cannot run. "
                        "Pages are reused in place: growth will stop, size will not shrink. "
                        "Schedule a quiet window for `hermes sessions vacuum` — it converts the file "
                        "to incremental auto-vacuum once, and online reclaim works from then on.",
                        ratio * 100.0, len(holders))
        else:
            if ratio is not None and ratio <= min_vacuum_freelist_ratio:
                logger.debug("state.db auto-maintenance: skipping VACUUM, only "
                             "%.1f%% of pages reclaimable (threshold %.0f%%)",
                             ratio * 100.0, min_vacuum_freelist_ratio * 100.0)
            else:
                try:
                    # VACUUM rewrites every page with ~zero CPU: renew the lease here so
                    # a multi-minute rewrite on a large store never outlives the clamp.
                    report_startup_progress(900.0, phase="state_db_auto_vacuum")
                    admin.vacuum()
                    result["vacuumed"] = True
                    store.state_meta.set("last_vacuum", str(now))
                except Exception as exc:  # health: allow BLE001 -- a failed VACUUM leaves the prune result standing
                    logger.warning("state.db VACUUM failed: %s", exc)


def run_auto_prune_and_vacuum(
    store, admin: StoreAdmin | AdminUnsupported | None, *, store_home, media_root: str, retention_days: int = 30, min_interval_hours: int = 24, vacuum: bool = True,
    sessions_dir: Optional[Path] = None, min_vacuum_interval_days: int = 30,
    min_vacuum_freelist_ratio: float = AUTO_VACUUM_MIN_FREELIST_RATIO,
    stale_open_close_days: float = 14, receipts_retention_days: float = 7,
) -> dict[str, Any]:
    """Idempotent startup auto-maintenance (never raises): prune inactive sessions, reap stale open state-owned rows, close abandoned open rows, reclaim aged receipts, optional VACUUM.

    Runs at most once per ``min_interval_hours`` (the ``last_auto_prune`` state key). Stale-open reconciliation: cron, kanban, subagent and one-shot CLI rows never set ``ended_at`` when their process dies and prune only deletes ended rows, so after pruning, open rows from ``AUTO_PRUNE_STALE_OPEN_SOURCES`` older than ``retention_days`` are closed (``startup_orphan_reap``); they stay resumable and age from their close. Untitled, message-less open rows of the fire-driven subset ``STALE_OPEN_EMPTY_SOURCES`` hold nothing to resume, so they are deleted outright once ``STALE_OPEN_EMPTY_MIN_AGE`` old and equally idle (``reaped_open_empty``) instead of waiting out the sweep. Transcript files of pruned sessions under *sessions_dir* are removed in the same sweep. Messaging and UI sources are never touched here.

    Then the ADR-284 arms. ADR-284 leak 3: state-owned sources are not the whole leak — abandoned messaging/UI rows (root store census: 318 open, 117 over two weeks old, ~111 MB) are immortal to closed-only retention, so every source's open rows idle past ``stale_open_close_days`` are closed as ``stale_open_close`` (0 = never; the verb's guards spare pinned rows, live leases/locks, pending worker executions, live gateway schedules and live backend heartbeats; gateway heartbeats are NOT consulted here — a heartbeat proves a live backend, not a live session, and a serve running for months would spare every row forever). ADR-284 leak 2: receipts of terminal worker executions written more than ``receipts_retention_days`` ago are reclaimed (0 = never). Both closed classes stay resumable and age from their close.

    *admin* is the store's physical admin handle, or ``AdminUnsupported`` (or None) when the backend has none. With it, the pass holds the auto-maintenance lock (held elsewhere: skipped) and may VACUUM: only when rows were freed, ``min_vacuum_interval_days`` passed since ``last_vacuum``, the freelist ratio is above ``min_vacuum_freelist_ratio`` (default 25%: below it the rewrite gives little back for its exclusive lock), and no other holder blocks it. The freelist gate is evaluated BEFORE the holder scan (a psutil walk on busy boxes) with the online-reclaim floor of 15%, since incremental reclaim wins between those bounds. Without it, the lock and VACUUM steps are skipped. When holders block a full VACUUM: an ``auto_vacuum=incremental`` file reclaims its tail pages online (no shrink for mid-file pages: they are reused in place); an ``auto_vacuum=none`` file at >=25% free logs a loud reclaim-deferred warning naming ``hermes sessions vacuum`` as the conversion step. Returns ``{"skipped", "pruned", "reaped_open_empty", "closed", "stale_closed", "receipts_reclaimed", "vacuumed"}`` plus ``"freelist_ratio"`` when a VACUUM was considered, ``"vacuum_skipped_holders"`` when holders blocked it, ``"reclaim_pages"``/``"reclaim_deferred"`` from the online arm, and ``"error"`` on failure.
    """
    result: dict[str, Any] = {"skipped": False, "pruned": 0, "reaped_open_empty": 0,
                              "closed": 0, "stale_closed": 0,
                              "receipts_reclaimed": 0, "vacuumed": False}
    if retention_days is None or retention_days < 0:
        # A negative retention would build a future cutoff and match every ended
        # session; auto_prune=false is the disable switch, not a negative bound.
        logger.warning(
            "state.db auto-maintenance skipped: sessions.retention_days=%r is outside the allowed "
            "range (a whole number of days >= 0); set sessions.auto_prune: false to disable pruning",
            retention_days)
        result["skipped"] = True
        return result
    if isinstance(admin, AdminUnsupported):
        admin = None
    maintenance_lock = None
    if admin is not None:
        maintenance_lock = admin.try_acquire_auto_maintenance_lock()
        if maintenance_lock is None:
            result["skipped"] = True
            return result
    try:
        now = time.time()
        since_prune = _seconds_since(now, store.state_meta.get("last_auto_prune"))
        if since_prune is not None and since_prune < min_interval_hours * 3600:
            result["skipped"] = True
            return result
        # Prune first: orphans closed below get a full retention window.
        # Startup-watchdog leases: each long step is I/O-bound (near-zero CPU), which the
        # watchdog's CPU fallback misreads as a parked deadlock; the lease is renewed per step.
        report_startup_progress(900.0, phase="state_db_auto_prune")
        outcome = store.maintenance.prune_sessions(
            older_than_days=retention_days, exclude_active_write_guards=True, media_root=media_root)
        after_sessions_removed(store, store_home, outcome.deleted_ids, reason="prune", sessions_dir=sessions_dir)
        result["pruned"] = pruned = outcome.count
        # Stale open-empty reconciliation before the orphan sweep: an empty row of a fire-driven
        # source holds nothing to resume, so it is deleted outright (past STALE_OPEN_EMPTY_MIN_AGE,
        # under the write guards) instead of waiting out the sweep's retention-day window while its
        # open row keeps weighing on every live-session iteration. Isolated like the VACUUM step:
        # a failing reap must not starve the sweep or the throttle stamp below it.
        report_startup_progress(900.0, phase="state_db_auto_open_empty_reap")
        # The post-delete work (hook, media, transcript files) sits inside the same boundary, and
        # ``reaped`` is bound before it runs: a failure there keeps the freed rows in the count
        # (and in the VACUUM consideration) and still lets the sweep and the throttle stamp run.
        reaped: tuple = ()
        try:
            reaped = store.maintenance.prune_stale_open_empty_sessions(media_root=media_root)
            if reaped:
                logger.info("state.db auto-maintenance: deleted %d stale open empty session(s)", len(reaped))
                after_sessions_removed(store, store_home, reaped, reason="prune", sessions_dir=sessions_dir)
        except Exception as exc:  # health: allow BLE001 -- a failing reap never blocks the sweep
            logger.warning("state.db stale open-empty reap failed: %s", exc)
        result["reaped_open_empty"] = reaped_count = len(reaped)
        report_startup_progress(900.0, phase="state_db_auto_sweep")
        closed = store.maintenance.sweep_orphaned_sessions(
            max_idle_seconds=float(retention_days) * 86400.0,
            sources=AUTO_PRUNE_STALE_OPEN_SOURCES, exclude_pinned=True,
            respect_gateway_heartbeats=False,  # state-owned lifecycles, not gateway heartbeats
        )
        result["closed"] = len(closed)
        report_startup_progress(900.0, phase="state_db_auto_close")
        # ADR-284 leak 3: the state-owned sweep above is not enough — abandoned messaging/UI rows
        # are immortal to closed-only retention. Every source's open rows idle past the knob close
        # with their own reason; the verb spares pinned rows, live leases/locks, pending worker
        # executions and live gateway schedules. Gateway heartbeats are deliberately NOT consulted:
        # a heartbeat proves a live backend, not a live session.
        stale_closed = store.maintenance.close_stale_open_sessions(
            max_idle_seconds=float(stale_open_close_days) * 86400.0,
            exclude_pinned=True, respect_gateway_heartbeats=False,
        )
        result["stale_closed"] = len(stale_closed)
        # ADR-284 leak 2: aged receipts of terminal executions (live executions keep their replay rows).
        result["receipts_reclaimed"] = store.maintenance.reclaim_aged_receipts(
            retention_days=receipts_retention_days)
        # VACUUM only if rows were freed, the time throttle passed AND the
        # freelist ratio passed: it holds an exclusive lock for a full rewrite.
        since_vacuum = _seconds_since(now, store.state_meta.get("last_vacuum"))
        vacuum_due = since_vacuum is None or since_vacuum >= min_vacuum_interval_days * 86400
        if admin is not None and vacuum and (pruned + reaped_count) > 0 and vacuum_due:
            _reclaim_after_prune(store, admin, result, now=now,
                                 min_vacuum_freelist_ratio=min_vacuum_freelist_ratio)
        # Record even when pruned == 0 so the throttle holds.
        store.state_meta.set("last_auto_prune", str(now))
        if closed or stale_closed or pruned > 0 or reaped_count > 0:
            logger.info("state.db auto-maintenance: closed %d stale open session(s), "
                        "pruned %d session(s) inactive for %d days%s",
                        len(closed) + len(stale_closed), pruned, retention_days,
                        " + VACUUM" if result["vacuumed"] else "")
    except Exception as exc:  # health: allow BLE001 -- maintenance never blocks startup; the error rides in the result
        # Maintenance must never block startup.
        logger.warning("state.db auto-maintenance failed: %s", exc)
        result["error"] = str(exc)
    finally:
        if maintenance_lock is not None:
            admin.release_auto_maintenance_lock(maintenance_lock)
    return result


def run_housekeeping_from_config(store, sess_cfg: dict[str, Any], *, scope, store_home,
                                 media_root: str, sessions_dir: Optional[Path] = None) -> dict[str, Any]:
    """Config-gated sessions housekeeping, shared by the gateway tick and any caller holding an open store.

    Age-based prune (+VACUUM/online reclaim) first, then the byte budget -- prune may already
    bring the store under ``max_bytes``, and if it does not, only the oldest closed sessions
    past the grace window are budget candidates. ``auto_prune`` defaults ON (bounded history
    is the fleet-safe posture); the budget runs whenever ``max_bytes`` is set, archive-first.
    The physical admin handle is opened only when one of the two passes needs it.
    """
    from persistence_assembly import open_store_admin  # local: matches the gateway's lazy-import style
    auto_prune = bool(sess_cfg.get("auto_prune", True))
    budget = sess_cfg.get("max_bytes")
    admin = open_store_admin(scope, read_only=False) if (auto_prune or budget) else None
    out: dict[str, Any] = {}
    if auto_prune:
        out["prune"] = run_auto_prune_and_vacuum(
            store, admin, store_home=store_home, media_root=media_root,
            retention_days=int(sess_cfg.get("retention_days", 30)),
            min_interval_hours=int(sess_cfg.get("min_interval_hours", 24)),
            min_vacuum_interval_days=int(sess_cfg.get("min_vacuum_interval_days", 30)),
            vacuum=bool(sess_cfg.get("vacuum_after_prune", True)), sessions_dir=sessions_dir,
            stale_open_close_days=float(sess_cfg.get("stale_open_close_days", 14)),
            receipts_retention_days=float(sess_cfg.get("receipts_retention_days", 7)))
    if budget:
        out["budget"] = run_session_budget(
            store, admin, max_bytes=int(budget),
            archive_dir=sess_cfg.get("budget_archive_dir"),
            grace_days=int(sess_cfg.get("budget_grace_days", 14)),
            store_home=store_home, media_root=media_root, sessions_dir=sessions_dir)
    return out


def run_session_budget(
    store, admin: StoreAdmin | AdminUnsupported | None, *, max_bytes: Optional[int], archive_dir,
    grace_days: int = 14, store_home, media_root: str, sessions_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Per-profile byte budget for ``state.db`` (never raises): over ``max_bytes``, export-verify-delete the oldest closed sessions.

    Retention bounds age; this bounds SIZE. On a busy fleet a single active writer measured ~55 MB/h, so a
    store can blow through any age window between prune passes. When ``admin.logical_size_bytes()`` exceeds
    *max_bytes*, the OLDEST closed sessions that are also older than *grace_days* are exported as JSONL to
    *archive_dir* (one ``{"session": {...}}`` line per session, the same dict shape ``hermes sessions
    export`` writes), the archive is re-read and verified to carry every exported id, and only then do the
    rows go — through the lease-guarded bulk delete (``delete_many(skip_guarded=True)``: active-lease and
    compression-locked lineages are kept). Pinned rows are never candidates. No *archive_dir* means NO
    deletion: an unbounded store beats an unrecoverable one, and that refusal is logged at WARNING. After a
    real delete an online (incremental) reclaim runs when the file supports it — the shrink path a live
    multiplexed gateway has, since full VACUUM stays holder-blocked. Deletion cascades a root's lineage
    children (the bulk-delete contract); children younger than the grace window go with their root.

    Runs inside the housekeeping tick (the caller serialises it with the prune pass); takes no lock of its
    own. Returns ``{"over_budget", "deleted", "skipped_guarded"}`` plus ``"exported_to"``, ``"reclaim_pages"``
    when they happened and ``"error"`` on failure.
    """
    result: dict[str, Any] = {"over_budget": False, "deleted": 0}
    if max_bytes is None or max_bytes <= 0 or isinstance(admin, AdminUnsupported) or admin is None:
        return result
    try:
        size = admin.logical_size_bytes()
        if size is None or size <= max_bytes:
            return result
        result["over_budget"] = True
        if archive_dir is None or not str(archive_dir).strip():
            logger.warning(
                "state.db is over its byte budget (%.1f MB > %.1f MB) but sessions.budget_archive_dir is not "
                "set: NOTHING deleted. Set an archive directory (NAS preferred) to let the budget pass free "
                "space, or raise sessions.max_bytes.",
                size / 1e6, max_bytes / 1e6)
            return result
        from hermes_cli.session_export import to_legacy_export_dict  # local: keeps this module importable at bootstrap

        archive_dir = Path(archive_dir)
        archive_dir.mkdir(parents=True, exist_ok=True)
        candidates = store.maintenance.list_prune_candidates(older_than_days=float(grace_days))
        ids = [row.session_id for row in candidates]
        if not ids:
            logger.info("state.db over byte budget (%.1f MB) but nothing older than the %d-day grace window "
                        "is eligible; nothing deleted", size / 1e6, grace_days)
            return result
        exports = []
        for session_id in ids:
            export = store.maintenance.export_session(session_id)
            if export is not None:
                exports.append(to_legacy_export_dict(export))
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        archive_path = archive_dir / f"session-budget-{stamp}.jsonl"
        with open(archive_path, "w", encoding="utf-8") as handle:
            handle.writelines(json.dumps({"session": payload}, ensure_ascii=False) + "\n"
                              for payload in exports)
        # Verify before deleting: every exported id must be present in the archive file we just wrote.
        # An archive we cannot read back is no archive; a delete behind it is data loss.
        archived_ids: set = set()
        with open(archive_path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    archived_ids.add(str(json.loads(line)["session"].get("id")))
        missing = [str(sid) for sid in ids if str(sid) not in archived_ids]
        if missing:
            logger.warning("state.db budget archive %s failed verification (%d id(s) missing after write): "
                           "delete aborted, nothing removed", archive_path, len(missing))
            result["error"] = f"budget archive failed verification: {len(missing)} id(s) missing"
            return result
        outcome = store.sessions.delete_many(ids, skip_guarded=True, media_root=media_root)
        after_sessions_removed(store, store_home, outcome.removed_ids, reason="budget", sessions_dir=sessions_dir)
        result["deleted"] = outcome.deleted
        result["skipped_guarded"] = len(outcome.skipped_guarded)
        result["exported_to"] = str(archive_path)
        logger.info("state.db byte budget: over %.1f MB — archived %d and deleted %d closed session(s) older "
                    "than %d days to %s%s", max_bytes / 1e6, len(exports), outcome.deleted, grace_days,
                    archive_path, f" ({len(outcome.skipped_guarded)} kept by a live lease)"
                    if outcome.skipped_guarded else "")
        if outcome.deleted > 0 and admin.auto_vacuum_mode() == "incremental":
            try:
                reclaimed = admin.incremental_reclaim()
            except Exception as reclaim_exc:  # health: allow BLE001 -- a reclaim hiccup leaves the delete standing
                reclaimed = None
                logger.warning("Incremental reclaim after the byte-budget delete failed: %s", reclaim_exc)
            if reclaimed:
                result["reclaim_pages"] = reclaimed
                logger.info("state.db byte budget: reclaimed %d page(s) online", reclaimed)
    except Exception as exc:  # health: allow BLE001 -- maintenance never blocks startup; the error rides in the result
        logger.warning("state.db byte budget pass failed: %s", exc)
        result["error"] = str(exc)
    return result
