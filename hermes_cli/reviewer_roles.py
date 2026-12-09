"""The live reviewer seat table: who decides, who deploys.

The git-managed authority for this table is ``docs/reviewer-roles.yaml``; the
live copy lives under ``kanban.reviewer_roles`` in the base-home ``config.yaml``
(a production config edit owned per docs/ops/deploy-runbook.md).

Why not ``load_config()``: workers run profile-scoped, so inside a
principal-engineer or ops worker that call reads *that profile's* config, which
does not carry the board's seat table. The table is board-wide truth owned by
the base home (the file the dispatcher/gateway reads), so it is resolved there
directly via :func:`hermes_constants.get_default_hermes_root`, which is
profile-independent.

A board with no table — or with no usable ``deployer`` row — keeps the legacy
single-seat review flow where the reviewer's ``kanban_complete`` is terminal
(nothing here fires, byte-for-byte old behaviour). Adding a distinct deployer
row activates the ship chain:

    author -> decider ``VERDICT: go`` -> deployer merges + deploys -> done

Accepted shapes (both are normalised to ``{role: {"profile": ...}}``)::

    kanban:
      reviewer_roles:
        version: 2
        roles:
          decider:  {profile: principal-engineer, prompt_file: docs/pipeline-prompts/decider.md}
          deployer: {profile: ops,                prompt_file: docs/pipeline-prompts/deployer.md}

    kanban:
      reviewer_roles:
        decider:  {profile: principal-engineer}
        deployer: {profile: ops}

Any parse/validation problem is logged and deactivates the seat table; a dead
seat table must never crash a completion, a dispatch, or a worker spawn.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Only these per-role keys are preserved; unknown keys are dropped (with the
# rest of the entry) rather than guessed at. ``skills``/``prompt_file`` are
# advisory context for the seat worker; ``profile`` is the routing key.
_PASSTHROUGH_KEYS = ("skills", "prompt_file")


def base_home_config_path() -> Path:
    """The base-home ``config.yaml`` the dispatcher owns — profile-independent."""
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "config.yaml"


def _normalize_roles(doc: Any) -> Optional[dict[str, dict[str, Any]]]:
    """Extract + validate the role map from a parsed config doc; None when absent."""
    if not isinstance(doc, dict):
        return None
    section = (doc.get("kanban") or {}).get("reviewer_roles") if isinstance(doc.get("kanban"), dict) else None
    if not isinstance(section, dict) or not section:
        return None
    inner = section.get("roles")
    roles = inner if isinstance(inner, dict) else section
    out: dict[str, dict[str, Any]] = {}
    for raw_name, entry in roles.items():
        name = str(raw_name).strip().lower()
        if name in {"version"} or not name:
            continue
        if not isinstance(entry, dict):
            logger.warning("reviewer_roles: role %r is not a mapping; seat table inactive", raw_name)
            return None
        profile = str(entry.get("profile") or "").strip()
        if not profile:
            logger.warning("reviewer_roles: role %r has no profile; seat table inactive", raw_name)
            return None
        row: dict[str, Any] = {"profile": profile}
        for key in _PASSTHROUGH_KEYS:
            if key in entry:
                # Copy: the parsed doc is the config backend's shared cache.
                row[key] = list(entry[key]) if isinstance(entry[key], (list, tuple)) else entry[key]
        out[name] = row
    return out or None


def load_reviewer_roles() -> Optional[dict[str, dict[str, Any]]]:
    """The live seat table, or None when this board runs single-seat review.

    Fail-soft by contract: an unreadable or malformed config deactivates the
    table (logged warning) instead of raising into the completion/dispatch
    paths that call this.
    """
    path = base_home_config_path()
    try:
        from hermes_cli.config_backend import read_config_doc_readonly

        doc = read_config_doc_readonly(path)
    except FileNotFoundError:
        return None
    except Exception as exc:  # health: allow BLE001 -- fail soft is the documented contract
        logger.warning("reviewer_roles: cannot read %s (%s); seat table inactive", path, exc)
        return None
    try:
        return _normalize_roles(doc)
    except Exception as exc:  # health: allow BLE001 -- a config read never raises into the board
        logger.warning("reviewer_roles: malformed table in %s (%s); seat table inactive", path, exc)
        return None


def seat_profiles() -> tuple[Optional[str], Optional[str]]:
    """``(decider_profile, deployer_profile)`` for this board, or ``(None, None)``.

    Both rows must exist and name *distinct* profiles: a table whose decider is
    also its deployer cannot express a hand-off, so it keeps single-seat review
    rather than handing a card to the seat that just completed.
    """
    roles = load_reviewer_roles()
    if not roles:
        return None, None
    decider = (roles.get("decider") or {}).get("profile")
    deployer = (roles.get("deployer") or {}).get("profile")
    # Profile names are case-folded by routing, so a table whose two seats
    # differ only in case is one seat wearing two hats: keep single-seat review.
    if not decider or not deployer or str(decider).lower() == str(deployer).lower():
        return None, None
    return str(decider), str(deployer)


def deployer_seat_context() -> dict[str, Any]:
    """Advisory context for the deployer seat worker (prompt file + gate notes).

    Returns ``{}`` when there is no deployer row. ``prompt_text`` is the
    git-managed seat prompt read from the *running* code tree — the same
    revision the dispatcher is executing — so a deployed prompt change reaches
    the next worker without a config edit.
    """
    roles = load_reviewer_roles()
    if not roles or "deployer" not in roles:
        return {}
    row = dict(roles["deployer"])
    prompt_file = row.get("prompt_file")
    if isinstance(prompt_file, str) and prompt_file.strip():
        from hermes_cli._startup_fast import project_root_str  # health: install-root sites go through the canonical resolver
        candidate = Path(project_root_str()) / prompt_file.strip()
        try:
            row["prompt_text"] = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            logger.warning("reviewer_roles: deployer prompt_file %s unreadable; omitting", candidate)
    return row
