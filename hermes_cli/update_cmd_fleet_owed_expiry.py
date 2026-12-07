# house: t_de6b1691 — owed restart rows whose profile can never run again are voided
"""Expiry for owed gateway rows whose profile can never run a gateway again (card t_de6b1691).

A host obligation's owed set is fail-closed by design — absence cannot prove recovery — so a
row stays owed until a CURRENT runtime appears to cover it. A profile that was deleted
(tombstoned) or hollowed until it carries none of the identity markers that make ``-p <name>``
resolve can never produce that runtime: its row keeps the warning alive on every later ``hermes``
CLI invocation forever (verified on this host 2026-12-05: two standing obligations each owed the
manual ``qa-rate429`` gateway whose profile dir now holds only ``cache/``, ``logs/``, ``skills/``,
while the whole fleet ran current code).

Voiding is kept deliberately narrow. A row is voided only where the filesystem POSITIVELY
proves the profile can never run a gateway again, by the same identity rule
``hermes_constants.named_profile_is_live`` uses for ``-p`` resolution, so the obligation and the
CLI agree on what a runnable profile is. A profile directory that is simply ABSENT is not proof:
an inventory may name a profile whose home this process cannot see, and main's own contract
(``test_startup_warn_kept_when_receipt_owed_gateway_is_down``) keeps a gateway owed whose profile
dir was never created at all — absence of the directory leaves the row owed. Anything the probe
cannot read (unreachable root, permission refused) is unknown, not dead: the row stays owed.
``default`` never voids — its home is the root this very CLI is resolving from, and a probe that "loses" it
is a broken probe. A stopped-unmapped row has no identity to probe and never voids; it keeps its
own, stricter successor rule in ``_marker_only_restart_obsolete``.

The facade owns when this runs and persists the reasons into the record
(``update_cmd_fleet._void_expired_owed_rows``); this module answers one question and splits a set.
"""

from __future__ import annotations

import os
import stat

from hermes_constants import (
    PROFILE_ID_RE,
    _PROFILE_IDENTITY_MARKERS,
    profile_tombstone_path,
)

# Single lstat seam: the fail-closed tests darken exactly this to prove unknown != dead.
_lstat = os.lstat

REASON_DELETED = (
    "profile delete was recorded (tombstone present); no gateway can restart it"
)
REASON_HOLLOW = (
    "no runnable config: profile dir carries none of "
    + "/".join(_PROFILE_IDENTITY_MARKERS)
    + ", so -p cannot resolve it and no gateway can restart it"
)


def _probe_mode(path) -> int | None:
    """``st_mode`` for ``path``; ``None`` only when the kernel says it is not there.

    Raises ``OSError`` for every other answer. ``is_dir()``/``is_file()`` collapse EIO/EACCES
    into False, and False-on-error is exactly the fail-open this rule must not have: a
    permission problem would read as "hollow" and void a live profile's restart obligation.
    """
    try:
        return _lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        if getattr(exc, "errno", None) == getattr(os, "ENOENT", 2):
            return None
        raise


def _probe_marker_is_identity(home, marker: str) -> bool:
    """Mirror ``named_profile_has_identity`` without its error-swallowing.

    A symlinked marker is an identity claim even when dangling; ``.env`` counts only when
    non-empty (an empty ``.env`` is all a crashed ``hermes profile create`` leaves behind). An
    unreadable marker raises — the caller treats every unreadable as unknown, never as absence.
    """
    try:
        mode = _lstat(home / marker).st_mode
    except FileNotFoundError:
        return False
    except OSError as exc:
        if getattr(exc, "errno", None) == getattr(os, "ENOENT", 2):
            return False
        raise
    if stat.S_ISLNK(mode):
        return True
    if not stat.S_ISREG(mode):
        return False
    if marker != ".env":
        return True
    return (
        os.stat(home / marker).st_size > 0
    )  # non-empty .env counts; an empty one does not


def profile_is_unrunnable(profile: object) -> tuple[bool, str]:
    """True + reason when ``profile`` provably can never host a gateway again; else False + ""."""
    if not isinstance(profile, str) or not profile or profile == "default":
        return False, ""  # unmapped row, or the root this CLI itself is running from
    if not PROFILE_ID_RE.match(profile):
        return False, ""  # cannot name a profile directory: nothing provable about it
    try:
        from hermes_constants import get_default_hermes_root

        profiles_dir = get_default_hermes_root() / "profiles"
    except Exception:  # health: allow BLE001 -- any resolution failure is unknown, not dead: the row stays owed (fail-closed)
        return False, ""  # cannot resolve where profiles live — unknown, not dead
    home = profiles_dir / profile
    try:
        if _probe_mode(profile_tombstone_path(home)) is not None:
            return True, REASON_DELETED
        # Below here the directory's ABSENCE proves nothing (see module docstring): a missing
        # profiles/, home, or non-directory home is unknown, and the row stays owed.
        if _probe_mode(profiles_dir) is None:
            return False, ""
        home_mode = _probe_mode(home)
        if home_mode is None or not stat.S_ISDIR(home_mode):
            return False, ""
        for marker in _PROFILE_IDENTITY_MARKERS:
            if _probe_marker_is_identity(home, marker):
                return (
                    False,
                    "",
                )  # identity present: the gateway for this profile can return
        return True, REASON_HOLLOW
    except (OSError, ValueError):
        return False, ""  # unreadable is unknown: keep the debt (fail-closed)


def voided_owed_rows(inventory: object) -> list[tuple[dict, str]]:
    """``(row, reason)`` for every inventory gateway row whose profile is provably unrunnable.

    Callers persist these as voided and drop them from the owed set. Only rows
    ``_marker_owed_gateways`` would put in the owed set are considered (kind == gateway, not
    stopped_unmapped, identified profile); serve/dashboard rows are not this function's question.
    """
    if not isinstance(inventory, dict):
        return []
    runtimes = inventory.get("runtimes")
    if not isinstance(runtimes, list):
        return []
    voided: list[tuple[dict, str]] = []
    for runtime in runtimes:
        if not isinstance(runtime, dict) or runtime.get("kind") != "gateway":
            continue
        if runtime.get("stopped_unmapped"):
            continue  # no identity to probe; its successor rule is stricter than this one
        unrunnable, reason = profile_is_unrunnable(runtime.get("profile"))
        if unrunnable:
            voided.append((runtime, reason))
    return voided
