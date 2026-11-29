"""Dispatch-limit resolution: what the effective caps are, and who counts against them.

Extracted from :mod:`hermes_cli.kanban_db_dispatch` so the spawn-budget inputs
have one home: the running-task counters (host-level counting across boards)
and the ``kanban_dispatch_limits`` plugin-hook fire-site helper that lets a
plugin supply ``max_spawn`` / ``max_in_progress`` / ``max_in_progress_per_profile``
at dispatch time. The dispatcher's own behaviour is unchanged when no plugin
registers the hook: the configured/derived caps pass through untouched.

Like ``kanban_db_dispatch``, late-binds ``_kb`` / ``_kbc`` at the bottom of the
module (import-cycle breaking, matching that module's convention).
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

# Fields a ``kanban_dispatch_limits`` hook may set. All three are the caps
# ``dispatch_once`` already takes; the hook feeds the SAME numbers the static
# ``kanban.*`` config feeds — it does not create new limits, and it says
# nothing about the unrelated caps in ``gateway.max_concurrent_sessions`` or
# ``delegation.max_concurrent_children`` (different resources, other
# processes). Deliberately excludes ``failure_limit`` / ``stale_timeout``:
# a limit resolver is about concurrency, not error policy.
_LIMIT_FIELDS = frozenset({"max_spawn", "max_in_progress", "max_in_progress_per_profile"})


def _valid_limit(value: Any) -> Optional[int]:
    """A limit override is a positive int (bools are not ints here); else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def apply_dispatch_limits_hook(
    *, board: Optional[str], dry_run: bool,
    max_spawn: Optional[int], max_in_progress: Optional[int],
    max_in_progress_per_profile: Optional[int],
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Fire ``kanban_dispatch_limits``; return the effective caps for this tick.

    The fire-site helper for the plugin-supplied dispatch limits. Callers pass
    the caps exactly as config/CLI/daemon resolved them (None = unset); dict
    results apply field-by-field in registration order, last-writer-wins per
    key (the ``pre_transcription`` idiom). A returned value replaces the
    configured cap for this tick — up OR down; omitting a key (or returning
    None/invalid for it) keeps the configured value.

    Gated on ``has_hook`` (the no-hook path never builds kwargs and returns the
    inputs untouched), and fail-open: a callback failure is isolated by
    ``invoke_hook``, and any plumbing error here keeps the configured caps.
    The dispatcher must never lose its concurrency cap because a resolver
    misbehaved. Fired BEFORE the board's single-writer dispatch lock — a slow
    resolver must not extend the writer critical section (the #64231 rule).
    """
    try:
        from hermes_cli.plugins import has_hook, invoke_hook

        if not has_hook("kanban_dispatch_limits"):
            return max_spawn, max_in_progress, max_in_progress_per_profile
        overrides: dict[str, int] = {}
        for hook_result in invoke_hook(
            "kanban_dispatch_limits",
            board=board, dry_run=bool(dry_run),
            max_spawn=max_spawn, max_in_progress=max_in_progress,
            max_in_progress_per_profile=max_in_progress_per_profile,
        ):
            for key, value in (hook_result.items() if isinstance(hook_result, Mapping) else ()):
                if key not in _LIMIT_FIELDS:
                    logger.debug(
                        "kanban_dispatch_limits hook returned unsupported field %r — ignoring.", key)
                    continue
                if value is None:
                    continue  # explicit "no opinion"; keeps the configured cap
                valid = _valid_limit(value)
                if valid is None:
                    logger.debug(
                        "kanban_dispatch_limits hook returned invalid %s=%r (need positive int) — ignoring.",
                        key, value)
                    continue
                overrides[key] = valid
        return (
            overrides.get("max_spawn", max_spawn),
            overrides.get("max_in_progress", max_in_progress),
            overrides.get("max_in_progress_per_profile", max_in_progress_per_profile),
        )
    except Exception as _hook_err:
        logger.debug("kanban_dispatch_limits hook error: %s", _hook_err, exc_info=True)
        return max_spawn, max_in_progress, max_in_progress_per_profile


def count_running_tasks(conn: sqlite3.Connection) -> int:
    """Number of tasks in ``status='running'``.

    Used by the multi-board sweep to count OTHER boards' workers against the
    host-level budget — the memory-derived cap bounds the machine, not the
    board. Fails open to 0 so a broken board doesn't brick dispatch on healthy ones.
    """
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = 'running'"
            ).fetchone()[0]
        )
    except Exception:
        return 0


def count_running_tasks_other_boards(board: Optional[str] = None) -> int:
    """Total ``running`` tasks across every board EXCEPT ``board``.

    Caps bound the HOST, but each board's tick only sees its own DB; without
    this a derived cap of N gets multiplied by the number of active boards.
    Boards are matched by resolved DB path, so ``HERMES_KANBAN_DB`` (pins every
    board to one file) yields 0. Fails open per board.
    """
    try:
        current_path = str(_kb.kanban_db_path(board=board).expanduser().resolve())
    except Exception:
        current_path = None
    try:
        boards = _kb.list_boards(include_archived=False)
    except Exception:
        return 0
    total = 0
    for meta in boards:
        slug = meta.get("slug") or _kb.DEFAULT_BOARD
        try:
            path = _kb.kanban_db_path(board=slug).expanduser()
            resolved = str(path.resolve())
            if current_path is not None and resolved == current_path:
                continue
            if not path.exists():
                continue
            other = _kbc.connect(board=slug)
            try:
                total += count_running_tasks(other)
            finally:
                with contextlib.suppress(Exception):
                    other.close()
        except Exception:
            continue
    return total


# Late-bound like kanban_db_dispatch (import-cycle breaking); monkeypatch the
# hermes_cli.kanban_db / kanban_db_connect MODULE attributes to fake board or DB behaviour.
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc
