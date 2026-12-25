"""Self-quarantine of restart obligations pinned to an abandoned SHA.

An update-restart obligation is discharged by a restart that serves ``expected_sha``. When the
tree later moves off a detached checkout that nothing ever merged (an abandoned update, a rebased
pull), that SHA becomes permanently unreachable: no restart can ever contain it, and the
fail-closed startup warning fires forever — through any number of real, healthy restarts.

This module proves a debt is undischargeable — git reports ``expected_sha`` NOT an ancestor of
HEAD (or the object is gone entirely) AND no live inventoried runtime reports it as the code it
serves — and then moves the record into a durable quarantine receipt beside the obligation, so
the warning stops without ever silently dropping an obligation whose terms are merely UNKNOWN.

Every uncertain answer keeps the obligation standing (fail-closed, the same rule as
``update_cmd_fleet_checkout.checkout_contains``): a build-stamped image has no history to walk,
an unreadable fleet proves nothing, and a record that changed under the judgment is refused.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Literal

logger = logging.getLogger(__name__)

AncestryProof = Literal["reachable", "unreachable", "unknown"]

# A git object id (full or abbreviated). Quarantine-qualifying proof of a lost object requires the
# record to have named something git could have held in the first place.
_OBJECT_ID = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")


def _ancestry_proof(expected_sha: str) -> AncestryProof:
    """Is *expected_sha* reachable from this checkout's HEAD — asked of git, WITHOUT fail-closed
    collapsing: ``checkout_contains`` reports an unknown probe as ``False``, and an unknown is not
    proof of absence. ``rc == 1`` from ``merge-base --is-ancestor`` is git's definite "no"; a
    missing object ("not a valid object name") for an object-id-shaped name is a stronger no;
    everything else is unknown."""
    from hermes_cli.build_info import get_code_identity

    identity = get_code_identity() or {}
    if identity.get("source") == "build-file":
        # A Docker/ZIP image has no .git: "contained" collapses to equality with the baked stamp
        # (see update_cmd_fleet_checkout), so no ancestry can be PROVED missing. Keep warning.
        return "unknown"
    from hermes_cli._subprocess_compat import NO_LAZY_FETCH_ENV, noninteractive_git_env
    from hermes_cli.update_custody import run_git

    try:
        from hermes_cli.update_cmd import _m

        result = run_git(
            ["git"],
            ["merge-base", "--is-ancestor", expected_sha, "HEAD"],
            cwd=_m().PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            # Never ask a promisor remote for the object: an on-demand fetch would download the
            # commit's whole history just to answer, and a fetched object is not the local truth.
            env={**noninteractive_git_env(), **NO_LAZY_FETCH_ENV},
        )
    except Exception as exc:  # health: allow BLE001 -- a failed probe is unknown, never proof: an unjudgeable debt keeps its obligation (fail-closed)
        logger.debug("SHA-reachability probe for %s failed: %s", expected_sha[:10], exc)
        return "unknown"
    if result.returncode == 0:
        return "reachable"
    if result.returncode == 1:
        return "unreachable"
    if (
        _OBJECT_ID.match(expected_sha)
        and "not a valid object name" in (result.stderr or "").lower()
    ):
        return "unreachable"  # the object itself is gone: no restart could ever serve it
    # ``not a valid object name`` for a NON-object token (a short word, a hand-written record)
    # proves the name never existed here, not that a commit was lost: unknown, obligation stands.
    return "unknown"


def live_runtime_reports(expected_sha: str) -> bool | None:
    """Is any live runtime serving *expected_sha* right now? ``None`` = the fleet could not be read.

    A runtime still serving the abandoned code is the reason the obligation exists; quarantining
    its debt would silence the only warning that gets it restarted. Full-SHA equality only: a
    partial reported identity is not proof of a match.
    """
    try:
        from hermes_cli.update_receipt import collect_fleet_versions

        fleet = collect_fleet_versions()
    except Exception as exc:  # health: allow BLE001 -- an unreadable fleet returns None: unknown, never proof the debt is safe to quarantine (fail-closed)
        logger.debug("SHA-reachability fleet probe failed: %s", exc)
        return None
    return any(str(row.get("code_sha") or "") == expected_sha for row in fleet or [])


def quarantine_if_unreachable(expected_sha: str) -> bool:
    """True when the armed obligation was moved into a quarantine receipt.

    Callers hold no lock; the read-judge-write runs under the obligation's own record mutex. The
    judgment (git + fleet) runs before the lock, and the locked pass re-reads the record and
    refuses if it no longer names *expected_sha* — an update that re-armed in the meantime owns
    fresh terms, not this undischargeable debt. The receipt is written BEFORE the record is
    removed: a crash in between leaves the obligation standing and the warning intact, never a
    void without its durable reason. Never raises.
    """
    expected_sha = (expected_sha or "").strip()
    if not expected_sha:
        return False
    if _ancestry_proof(expected_sha) != "unreachable":
        return False
    if live_runtime_reports(expected_sha) is not False:
        return False  # a live runtime serves it, or the fleet is unreadable: still owed

    from hermes_cli.update_host_obligation import (
        _owed_path,
        _read_record,
        _record_mutex,
        _write_record,
    )

    path = _owed_path()
    try:
        with _record_mutex(path):
            record = _read_record(path)
            if record is None:
                return True  # discharged or cleared under us: nobody owes this dead SHA anymore
            if str(record.get("expected_sha") or "") != expected_sha:
                return False  # re-armed to a new SHA: a fresh, dischargeable obligation
            receipt_path = (
                path.parent
                / "update-restart-quarantine"
                / f"{path.stem}.unreachable-sha.json"
            )
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            _write_record(
                receipt_path,
                {
                    **record,
                    "quarantined": {
                        "reason": (
                            "expected_sha is not an ancestor of this checkout and no live "
                            "runtime reports it: no restart can ever discharge this obligation"
                        ),
                        "expected_sha": expected_sha,
                        "head_sha": _head_sha(),
                        "at": time.time(),
                        "pid": os.getpid(),
                    },
                },
            )
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Could not quarantine the unreachable-SHA obligation: %s", exc)
        return False
    logger.warning(
        "Update-restart obligation for %s was pinned to code this checkout can never serve; "
        "archived undischargeable to %s. Nothing to restart for it any more.",
        expected_sha[:10],
        receipt_path,
    )
    return True


def _head_sha() -> str:
    from contextlib import suppress

    with suppress(Exception):
        from hermes_cli.version_info import read_checkout_sha

        return str(read_checkout_sha() or "")
    return ""
