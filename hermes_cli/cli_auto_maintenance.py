"""Startup auto-maintenance for the classic CLI: state-db pack/vacuum.

Split out of ``cli.py``; ``cli`` re-exports every public name and moved bodies late-bind
cli-level names through ``from cli import ...`` at call time so facade monkeypatch seams hold.
"""

from __future__ import annotations

import logging
import sqlite3

# Log-record parity with the origin module.
logger = logging.getLogger("cli")


def _run_state_db_auto_maintenance(session_db) -> None:
    """One-time repairs + auto-archive/prune/vacuum per the ``sessions:`` config. Never raises."""
    if session_db is None:
        return
    try:
        from hermes_cli.config import load_config as _load_full_config
        from hermes_constants import get_hermes_home as _get_hermes_home  # lazy: tests patch it
        _hermes_home_maint = _get_hermes_home()

        # One-time repairs, each latched in state_meta once it has run.
        for meta_key, repair, done_msg, skip_msg in (
            (
                "ghost_session_prune_v1",
                lambda: session_db.prune_empty_ghost_sessions(sessions_dir=_hermes_home_maint / "sessions"),
                "Pruned %d empty TUI ghost sessions", "Ghost session prune skipped: %s",
            ),
            (
                "orphaned_compression_finalize_v1",
                session_db.finalize_orphaned_compression_sessions,
                "Finalized %d orphaned compression sessions", "Orphan compression finalize skipped: %s",
            ),
        ):
            if session_db.get_meta(meta_key):
                continue
            try:
                count = repair()
            # Every SessionDB refusal: sqlite/IO, AuthorityRefusal (ValueError), and the
            # hermes_state_errors busy/replaced family (RuntimeError).
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as _exc:
                # Latched below regardless: a repair this store refuses (live ledger work,
                # locked file) must surface once, not retry silently on every start.
                logger.warning(skip_msg, _exc)
                count = 0
            session_db.set_meta(meta_key, "1")
            if count:
                logger.info(done_msg, count)

        cfg = (_load_full_config().get("sessions") or {})

        # Auto-archive is independent of auto_prune: run it before prune's early return.
        if cfg.get("auto_archive", False):
            session_db.maybe_auto_archive(
                idle_days=float(cfg.get("auto_archive_days", 3)),
                min_interval_hours=int(cfg.get("min_interval_hours", 24)),
            )

        if cfg.get("auto_prune", True):
            session_db.maybe_auto_prune_and_vacuum(
                retention_days=int(cfg.get("retention_days", 30)),
                min_interval_hours=int(cfg.get("min_interval_hours", 24)),
                min_vacuum_interval_days=int(cfg.get("min_vacuum_interval_days", 30)),
                vacuum=bool(cfg.get("vacuum_after_prune", True)),
                sessions_dir=_hermes_home_maint / "sessions",
            )

        # Byte budget (sessions.max_bytes): age-based retention cannot bound a store on a busy
        # box, so the same startup path enforces size too. A separate short-lived store handle
        # keeps this independent of whatever the legacy façade exposes.
        if cfg.get("max_bytes"):
            from gateway.session_ingress_media import native_inputs_root
            from persistence_assembly import open_persistence, open_store_admin, profile_scope
            from session_retention import run_session_budget
            with open_persistence(profile_scope(home=_hermes_home_maint)) as _store:
                run_session_budget(
                    _store, open_store_admin(profile_scope(home=_hermes_home_maint), read_only=False),
                    max_bytes=int(cfg["max_bytes"]),
                    archive_dir=cfg.get("budget_archive_dir"),
                    grace_days=int(cfg.get("budget_grace_days", 14)),
                    store_home=_hermes_home_maint,
                    media_root=str(native_inputs_root()),
                    sessions_dir=_hermes_home_maint / "sessions",
                )
    except Exception as exc:
        logger.debug("state.db auto-maintenance skipped: %s", exc)

