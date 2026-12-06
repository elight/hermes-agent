"""Spawn-gate predicates: which assignees this dispatcher may start a worker for.

Three per-row questions kept apart from the tick loop (FILE_LINES: dispatch may
only shrink): does the assignee profile exist here and is it allowlisted
(``_profile_exists_fn``, moved here verbatim), is the profile PARKED —
``gateway.parked``, the persistent intent left by ``hermes -p X gateway stop``
that nothing serves it (t_ebf377a1: its ready cards burned 235 workers on the
owner-attach deadline) — and how a parked deferral is recorded on the board.

Safe at import time — imports nothing from hermes_cli at module level (the
facade binds these names; the ``kanban_db`` handle is imported lazily inside
the functions that log or write events, so there is no cycle).
"""
from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Mapping
from typing import Callable, Optional


def _dispatch_profile_allowlist(normalize_profile_name) -> Optional[frozenset]:
    """Per-home claim allowlist ``kanban.dispatch_profiles`` (#110995).

    On a shared board (one ``kanban.db`` mounted across several Hermes homes),
    every home's ``profile_exists`` returns True for ``default`` — the root
    profile every home has — so a card assigned to ``default`` is claimable by
    every home's dispatcher. A home opts out of foreign claims by declaring
    which assignees it may claim::

        kanban:
          dispatch_profiles: ["sage", "researcher"]   # or "sage,researcher"

    Returns ``None`` only when the key is absent from the user config (upstream
    behavior: any existing profile is claimable). A present value is fail-closed:
    an empty list, ``null`` or a bare ``dispatch_profiles:`` claims nothing, and
    so does a non-mapping ``kanban`` section (a bare ``kanban:`` is absent) or an
    unreadable config (#113620, #147532) — the user layer is read without the
    ``DEFAULT_CONFIG`` merge, whose ``None`` placeholder fakes the key's presence.
    """
    from hermes_cli import kanban_db as _kb
    try:
        from hermes_cli.config_effective import load_user_config_effective
        kanban = (load_user_config_effective(fail_closed=True) or {}).get("kanban")
        if kanban is not None and not isinstance(kanban, Mapping):
            raise TypeError(f"the `kanban` section is {type(kanban).__name__}, not a mapping")
    except Exception as exc:
        _kb._log.warning(
            "kanban: kanban.dispatch_profiles cannot be resolved (%s: %s) — this home claims no cards",
            type(exc).__name__, exc,
        )
        return frozenset()
    if not isinstance(kanban, Mapping) or "dispatch_profiles" not in kanban:
        return None  # key absent (or section absent): upstream behavior, any profile claimable
    raw = kanban["dispatch_profiles"]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        _kb._log.warning(
            "kanban: kanban.dispatch_profiles is present but empty — this home "
            "claims no cards; omit the key to allow any existing profile"
        )
        return frozenset()
    names = [str(n) for n in raw] if isinstance(raw, (list, tuple)) else str(raw).split(",")
    allowed = set()
    for n in names:
        try:
            allowed.add(normalize_profile_name(n))
        except ValueError:
            continue
    return frozenset(allowed)


def _profile_exists_fn() -> Optional[Callable[[str], bool]]:
    """``profile_exists_here``; ``None`` when unimportable and no allowlist is set (callers then trust the assignee).

    With ``kanban.dispatch_profiles`` set (#110995) the predicate also requires the
    assignee to be listed, fail-closed: a ``default`` card is only claimable by homes that
    opted in, and a set allowlist whose gate cannot be built claims nothing (#147531)."""
    from hermes_cli import kanban_db as _kb
    try:
        from hermes_cli.profiles import normalize_profile_name
        from hermes_cli.profiles_run_elsewhere import profile_exists_here as profile_exists
    except Exception:
        if _dispatch_profile_allowlist(str) is None:
            return None
        _kb._log.warning("kanban: hermes_cli.profiles unimportable — claiming no cards", exc_info=True)
        return lambda _name: False
    allowlist = _dispatch_profile_allowlist(normalize_profile_name)
    if allowlist is None:
        return profile_exists

    def _gated(name: str) -> bool:
        try:
            canon = normalize_profile_name(name)
        except ValueError:
            return False
        return canon in allowlist and bool(profile_exists(name))

    return _gated


# Park-marker stats are cached briefly: the tick fans one check per ready row of
# the same assignee, and the marker only ever changes when an operator stops or
# starts a gateway. The TTL bounds the window after unpark before the first
# spawn, and a stat every 2 s per profile is free. Keyed by the marker PATH, not
# the bare name: a name resolving under a different root must never inherit a
# stale verdict.
_PARKED_CHECK_TTL_SECONDS = 2.0
_parked_check_cache: dict[str, tuple[float, bool]] = {}


def _assignee_is_parked(name: str) -> bool:
    """True when the assignee's profile home carries the ``gateway.parked`` marker
    written by ``hermes -p X gateway stop`` — a deliberate, persistent intent that
    nothing serves the profile until an explicit start unparks it. Spawning a worker
    for it can only burn the owner-attach deadline and die (t_ebf377a1).

    ``default`` is never treated as parked, matching ``profiles_to_serve``: parking
    the default profile is a host-gateway stop, never a marker, and a stale root
    marker must not starve every ``default`` card on every board. Unimportable
    profiles fail open — the same posture as :func:`_profile_exists_fn`, whose
    nonspawnable bucket still catches a genuinely missing profile.
    """
    key = (name or "").strip()
    if not key:
        return False
    try:
        from hermes_cli.profiles import get_profile_dir, normalize_profile_name, parked_marker_path
        if normalize_profile_name(key) == "default":
            return False
        marker = str(parked_marker_path(get_profile_dir(key)))
    except Exception:  # health: allow BLE001 -- deliberate fail-open boundary (see docstring)
        return False
    now = time.monotonic()
    hit = _parked_check_cache.get(marker)
    if hit is not None and now - hit[0] < _PARKED_CHECK_TTL_SECONDS:
        return hit[1]
    parked = os.path.lexists(marker)
    _parked_check_cache[marker] = (now, parked)
    return parked


def _record_parked_skip(result, conn: sqlite3.Connection, task_id: str,
                        assignee: str, dry_run: bool) -> bool:
    """Record a parked-assignee deferral on *result*; True when this row must be skipped.

    The card stays ``ready`` unclaimed with no failure counted, and a per-card
    ``skipped_parked`` event naming the profile is appended once per condition
    change (the exact ``skipped_nonspawnable`` dedup pattern). A dry run fills the
    bucket for reporting but writes nothing to the board (t_ebf377a1).
    """
    if not _assignee_is_parked(assignee):
        return False
    result.skipped_parked.append((task_id, assignee))
    if dry_run:
        return True
    from hermes_cli import kanban_db as _kb
    with _kb.write_txn(conn):
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,)).fetchone()
        if (last is None or last["kind"] != "skipped_parked"
                or last["payload"] != _kb._json_or_null({"assignee": assignee})):
            _kb._append_event(conn, task_id, "skipped_parked", {"assignee": assignee})
    return True
