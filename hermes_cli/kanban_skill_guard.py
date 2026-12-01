"""Create/assign-time validation of kanban skill preloads against the ASSIGNEE profile.

The bug this closes (observed fleet-wide 2026-11-30): a card's ``skills=`` preload was
stored unvalidated. When the assignee profile resolved NONE of the ids, the very first
worker spawn died before turn one — ``gateway/session_kanban.py`` ``_run_task_turns``
raises ``ValueError('kanban_skills_unavailable')`` — burning a board-wide
``max_in_progress`` slot per attempt, tripping the ``consecutive_failures`` breaker,
and auto-blocking the card (``gave_up``). The census found live cards carrying
reviewer-side skills (``llmbox-pr-review``, ``kanban-delivery-review``) that exist
only under ``profiles/principal-engineer/skills/``.

Decisions (see PR):

* **Same lookup as spawn, literally.** ``build_preloaded_skills_prompt`` is run under
  the assignee's bound profile scope (``bind_profile_scope``, the dispatcher's own
  seam from ``kanban_db_dispatch._worker_profile_scope``), so this guard can never
  disagree with the loader about what resolves — external/shared dirs, the
  ``skills.disabled`` list (disabled == missing on the preload path), and
  skills-off posture all follow automatically.
* **Any unresolvable id refuses the create/assign.** Partial-missing used to pass
  with a silent warning; a silently-dropped preload is the degraded-worker defect
  the census recorded, not something to sleep through. Spawn-time tolerance
  (partial -> warn+run, all-missing -> crash) is untouched as the runtime backstop.
* **An assignee with no live profile dir stands down.** ``kanban_db_dispatch`` never
  dispatches unknown assignees, so such a preload is inert; refusing would break
  hermetic fixtures and hosts whose gateway serves a store without profile dirs.
  The same posture as the dispatcher's ``resolve_profile_env`` FileNotFoundError
  carve-out at spawn-env build. ``default`` is always resolvable, so cards assigned
  to it validate against the store root's skills universe — tests that carry a
  fake preload id on a ``default`` card must seed a fixture skill (as
  ``tests/gateway/fixtures/kanban_owner_probe.py`` already does).
* **Internal resolver failure fails open.** The guard must never wedge the board;
  the spawn-time crash remains the backstop if this module itself breaks.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)


def validate_skill_preload(
    skills: Optional[Iterable[str]],
    assignee: Optional[str],
    *,
    action: str = "create",
) -> None:
    """Raise ``ValueError`` when *assignee* cannot resolve every skill id in *skills*.

    Callers: ``kanban_db.create_task`` (before the insert txn) and
    ``kanban_db.assign_task`` (before the update txn). Both surfaces (CLI,
    ``kanban_create``/``kanban_update`` tools, swarm, decomposer) funnel through
    them, and both already render ``ValueError`` as a clean error with no side
    effects (``kanban_command`` catch, ``_kanban_handler`` structured tool error).
    """
    ids = [str(s).strip() for s in (skills or []) if str(s).strip()]
    if not ids:
        return
    try:
        from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    except Exception:  # pragma: no cover — profiles module unimportable: no gate
        return
    try:
        profile = normalize_profile_name(assignee or "")
    except Exception:
        profile = None
    if not profile:
        # Unassigned card: the assign seam validates when a profile is picked.
        return
    try:
        profile_home = resolve_profile_env(profile)
    except Exception:
        logger.debug(
            "kanban skill-preload guard: no live profile dir for %r; preload left "
            "unvalidated (dispatcher never spawns unknown assignees)", profile,
        )
        return
    try:
        _loaded, missing = _resolve_for_profile(ids, profile_home)
    except Exception as exc:
        logger.warning(
            "kanban skill-preload guard skipped (resolver failed): %s", exc,
        )
        return
    if not missing:
        return
    raise ValueError(_refusal(profile, action, profile_home, list(missing)))


def _resolve_for_profile(ids: list[str], profile_home: str) -> tuple[list[str], list[str]]:
    """Resolve *ids* exactly as the spawn-time preload will.

    The dispatcher spawns under ``bind_profile_scope(assignee_home)`` and the turn
    then calls ``build_preloaded_skills_prompt`` in that home; running the same call
    under the same seam is the only way this guard stays honest about external dirs,
    the disabled list, and skills-off posture. Prompt text is discarded — only the
    loaded/missing partition matters here.
    """
    from agent.runtime_scope import bind_profile_scope
    from agent.skill_commands import build_preloaded_skills_prompt

    with bind_profile_scope(profile_home, hydrate_secrets=False):
        _prompt, loaded, missing = build_preloaded_skills_prompt(list(ids), task_id=None)
    return list(loaded), list(missing)


def _hermes_root(profile_home: str) -> Path:
    """Store root from a resolved profile home (``<root>`` for default,
    ``<root>/profiles/<name>`` for a named profile)."""
    p = Path(profile_home)
    return p.parent.parent if p.parent.name == "profiles" else p


def _display(path: Path) -> str:
    try:
        return str(path.expanduser())
    except Exception:  # pragma: no cover
        return str(path)


def _find_in(base: Path, sid: str) -> list[Path]:
    """Skill dirs under *base* whose path matches *sid* (direct ``dir/<sid>`` or the
    ``<category>/<leaf>`` form), with a SKILL.md. Best-effort diagnostic probe:
    directory-name matching only (frontmatter renames are the house rarity)."""
    leaf = sid.rsplit("/", 1)[-1]
    out: list[Path] = []
    try:
        for cand in (base / sid, *base.glob(f"*/{leaf}")):
            if (cand / "SKILL.md").is_file() and cand not in out:
                out.append(cand)
    except OSError:
        pass
    return out


def _refusal(profile: str, action: str, profile_home: str, missing: list[str]) -> str:
    root = _hermes_root(profile_home)
    own_dir = Path(profile_home) / "skills"
    parts = []
    for sid in missing:
        if _find_in(own_dir, sid):
            parts.append(
                f"{sid!r} is on disk under the assignee's own skills dir but does not "
                f"resolve there (its skills.disabled list?)"
            )
            continue
        others: list[Path] = []
        for cand in [root / "skills", *sorted((root / "profiles").glob("*/skills"))]:
            if cand == own_dir:
                continue
            others.extend(_find_in(cand, sid))
        if others:
            shown = ", ".join(_display(p) for p in others[:3])
            more = f" (+{len(others) - 3} more)" if len(others) > 3 else ""
            parts.append(f"{sid!r} resolves only elsewhere: {shown}{more}")
        else:
            parts.append(
                f"{sid!r} not found under {_display(own_dir)}, {_display(root / 'skills')},"
                f" or any profile's skills dir"
            )
    plural = "s" if len(missing) != 1 else ""
    return (
        f"{action} refused for assignee {profile!r}: cannot resolve skill preload"
        f"{plural} — {'; '.join(parts)}. A preload the assignee cannot load kills its "
        "worker before turn one (kanban_skills_unavailable). Drop the id, install the "
        "skill where the assignee can see it, or assign the card to a profile that "
        "owns it."
    )
