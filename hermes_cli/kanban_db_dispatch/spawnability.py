# house: t_69607cbc — spawnability gates live behind one dispatch choke point
"""Pre-claim spawnability introspection: can this assignee host an owner here?

Three questions the dispatcher asks before claiming a card, moved out of the
package ``__init__`` per the code-health FILE_LINES ratchet (topic module in the
``<stem>/`` package, same facade pattern as ``suppression.py``):

* ``_profile_exists_fn`` / ``_dispatch_profile_allowlist`` — does the assignee
  exist on this home, and is this home allowed to claim it
  (``kanban.dispatch_profiles``, #110995)? Both names stay re-exported from
  ``hermes_cli.kanban_db_dispatch`` because external plugin import targets pin
  them there (catalog rows in ``scripts/ci/catalog_core_imports``).
* ``parked_assignee_profile`` / ``defer_parked_assignee`` — the
  ``gateway.parked`` gate (t_7dcb7881): a parked profile is not in
  ``profiles_to_serve``, so no owner gateway will ever admit a worker and every
  spawn is doomed at admission.

Like ``suppression.py``, imports nothing from ``hermes_cli`` at import time
(no cycle): ``hermes_cli.kanban_db`` and friends are imported lazily inside the
functions that need them.
"""
from __future__ import annotations

from typing import Callable, Mapping, Optional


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
    if not isinstance(kanban, dict) or "dispatch_profiles" not in kanban:
        return None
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


def parked_assignee_profile(assignee) -> Optional[str]:
    """Canonical profile name when the assignee's profile is parked, else ``None``.

    The ``gateway.parked`` marker (written by ``hermes -p X gateway stop``) removes
    the profile from ``profiles_to_serve``, so the host multiplexer never serves an
    owner for it and every spawned worker dies ~300s later at admission
    ("Kanban owner silent for ...s: Gateway starting: deadline"), burning the card's
    crash retry budget tick after tick (live incident 2026-12-05: board-wide
    ``spawned=N crashed=N`` churn on the parked ``code-monkey`` profile). Checking
    the marker pre-spawn defers the doomed work for free.

    Fail-open (``None``) when the profiles module cannot be imported or the name is
    invalid — same posture as the non-spawnable gate, which trusts the assignee when
    it cannot introspect. Never gates the default home: ``profiles_to_serve``
    deliberately ignores a marker there (stop the host gateway instead), and a
    running dispatcher is itself proof the default owner is up — gating on it would
    deadlock the board on a stale marker.
    """
    from hermes_cli import kanban_db as _kb
    try:
        from hermes_cli.profiles import (get_profile_dir, normalize_profile_name,
                                         profile_is_parked)
        canon = normalize_profile_name(str(assignee))
        home = get_profile_dir(canon)
        if home == get_profile_dir("default"):
            return None
        return canon if profile_is_parked(home) else None
    except Exception as exc:  # health: allow BLE001 -- deliberate fail-open boundary: no introspection failure may crash a dispatcher tick or gate a board that may be served; logged with traceback below.
        # Deliberate fail-open boundary (see docstring): log, don't hide.
        _kb._log.warning("kanban: parked-profile check failed for %r — not gating: %s",
                         assignee, exc, exc_info=True)
        return None


PARKED_PROFILE_DEFERRAL = (
    "assignee profile '{profile}' is parked (gateway.parked): the host does not "
    "serve an owner for it, so any worker spawn dies at admission. Unpark with: "
    "hermes -p {profile} gateway start"
)


def _parked_deferral_event(conn, task_id: str, canon: str) -> None:
    """One-shot ``skipped_parked_profile`` event (t_14777936 discipline: the
    deferral repeats every tick, the event must not — a repeat only when the
    latest event is not an identical parked row)."""
    from hermes_cli import kanban_db as _kb
    payload = {"assignee": canon, "reason": PARKED_PROFILE_DEFERRAL.format(profile=canon)}
    with _kb.write_txn(conn):
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,)).fetchone()
        if (last is None or last["kind"] != "skipped_parked_profile"
                or last["payload"] != _kb._json_or_null(payload)):
            _kb._append_event(conn, task_id, "skipped_parked_profile", payload)


def defer_parked_assignee(conn, task_id: str, assignee: str,
                          parked_skips: list[tuple[str, str]], *,
                          dry_run: bool) -> bool:
    """Gate one task: when the assignee's profile is parked, record the deferral
    in ``parked_skips`` (``DispatchResult.skipped_parked_profile``), write the
    one-shot board event (unless ``dry_run``), and return True — the caller must
    then leave the row in ``ready`` and NOT claim it. Returns False (claim
    proceeds) when the profile can host an owner.

    Deferring costs nothing: no worker process, no failure counted, and the
    first tick after ``hermes -p <profile> gateway start`` spawns the card —
    no manual rescue (t_7dcb7881 acceptance)."""
    parked = parked_assignee_profile(assignee)
    if parked is None:
        return False
    parked_skips.append((task_id, parked))
    if not dry_run:
        _parked_deferral_event(conn, task_id, parked)
    return True
