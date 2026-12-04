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

* **Same lookup as spawn, resolution-only.** The spawn-time loader's resolution
  core (``normalize_skill_lookup_name`` + the shared roots order + ``locate_skill``
  + the platform gate) is run under the assignee's bound profile scope
  (``bind_profile_scope``, the dispatcher's own seam from
  ``kanban_db_dispatch._worker_profile_scope``), so the search roots follow the
  assignee. The guard resolves and never RENDERS: no ``bump_use`` telemetry, no
  ``inline_shell`` execution, no skill body reads. ``skills.disabled`` counts as
  missing (``disabled_as_missing`` on the preload path) and is read from the
  ASSIGNEE's own ``config.yaml`` on disk — process config readers return the
  caller's frozen worker config inside a managed worker, which is not the
  assignee's answer. Known limits (spawn-time crash stays the backstop):
  external-dirs roots still follow process config, plugin-namespaced ids stand
  down, ``skills.platform_disabled`` is not applied at create time.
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

import json
import logging
import sqlite3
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
        logger.debug("skill-preload guard: profiles module unimportable", exc_info=True)
        return
    try:
        profile = normalize_profile_name(assignee or "")
    except Exception:
        logger.debug("skill-preload guard: assignee normalisation failed", exc_info=True)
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
            exc_info=True,
        )
        return
    try:
        _loaded, missing = _resolve_for_profile(ids, profile_home)
    except Exception:
        logger.warning(
            "kanban skill-preload guard skipped (resolver failed)", exc_info=True,
        )
        return
    if not missing:
        return
    raise ValueError(_refusal(profile, action, profile_home, list(missing)))


def validate_task_preload_on_assign(
    conn: sqlite3.Connection,
    task_id: str,
    profile: Optional[str],
) -> None:
    """Assign-seam façade: validate the stored preload of *task_id* against *profile*.

    Reads the row OUTSIDE any write txn so a ``ValueError`` here leaves the row
    untouched (same refusal contract as :func:`validate_skill_preload`). A no-op
    when unassigning (*profile* falsy) or when the task carries no preload.
    """
    if not profile:
        return
    row = conn.execute("SELECT skills FROM tasks WHERE id = ?", (task_id,)).fetchone()
    raw = row["skills"] if row is not None else None
    if not raw:
        return
    try:
        skills_now = json.loads(raw)
    except (TypeError, ValueError):
        return  # column unreadable: leave it to the spawn-time backstop
    validate_skill_preload(skills_now, profile, action="assign")


def _resolve_for_profile(ids: list[str], profile_home: str) -> tuple[list[str], list[str]]:
    """Resolve *ids* with the spawn-time loader's lookup — and NOTHING else.

    Same resolution core as what ``build_preloaded_skills_prompt`` drives at
    spawn time (``normalize_skill_lookup_name`` + the shared ``(tier, dir)``
    root order + ``locate_skill`` precedence + the platform gate), run under
    the dispatcher's own ``bind_profile_scope`` seam so the search roots follow
    the assignee's home. Deliberately does NOT call
    ``build_preloaded_skills_prompt`` itself: that renders skill blocks, and the
    render path has side effects a create call must never carry — ``bump_use``
    writes the curator's ``skills/.usage.json`` on every create, and
    ``preprocess_skill_content`` EXPANDS (executes) ``inline_shell`` snippets
    from SKILL.md bodies at card-creation time.

    The disabled check reads the ASSIGNEE's own ``config.yaml`` on disk (see
    ``_assignee_disabled_names``); process config readers are poisoned inside
    managed workers, and the caller's skills-off posture is irrelevant to what
    resolves on the assignee's disk.
    """
    from agent.runtime_scope import bind_profile_scope

    with bind_profile_scope(profile_home, hydrate_secrets=False):
        disabled = _assignee_disabled_names(profile_home)
        loaded: list[str] = []
        missing: list[str] = []
        for sid in ids:
            (loaded if _resolves_for_assignee(sid, disabled) else missing).append(sid)
        return loaded, missing


def _assignee_disabled_names(profile_home: str) -> frozenset[str]:
    """``skills.disabled`` read from the ASSIGNEE's own ``config.yaml`` on disk.

    Never a process config reader: a managed worker binds its FROZEN CALLER
    session config process-wide (``agent/safe_worker_policy.py``) and every
    reader (``load_config``, ``skill_utils._skills_cfg``) returns that copy —
    inside a ``kanban_create`` call that would answer with the CALLER profile's
    disable list, not the assignee's. The ``ESSENTIAL_SKILLS`` subtraction and
    the JSON-array-string form mirror ``agent.skill_utils.get_disabled_skill_names``.
    Scope note: global list only — ``skills.platform_disabled`` is keyed by the
    platform a worker eventually runs under, which is not knowable at create
    time; that narrow case stays a spawn-time concern (crash backstop).
    """
    from hermes_cli.config_backend import read_config_doc_readonly

    try:
        # The sanctioned read seam (config-reader gate); FileBackend reads this
        # exact path. A missing config raises like open() -> nothing disabled.
        cfg = read_config_doc_readonly(Path(profile_home) / "config.yaml") or {}
        block = cfg.get("skills") if isinstance(cfg, dict) else None
        raw = block.get("disabled") if isinstance(block, dict) else None
        if raw is None:
            return frozenset()
        from agent.skill_utils import ESSENTIAL_SKILLS, parse_config_string_list

        return frozenset(set(parse_config_string_list(raw)) - set(ESSENTIAL_SKILLS))
    except FileNotFoundError:
        return frozenset()
    except Exception:
        # Unreadable/odd config: treat as nothing disabled. Refusing every
        # preload because a config file is malformed would be a false refusal.
        logger.debug("skill-preload guard: assignee config unreadable", exc_info=True)
        return frozenset()


def _resolves_for_assignee(identifier: str, disabled: frozenset[str]) -> bool:
    """Pure lookup of one preload id under the already-bound assignee scope.

    Mirrors ``agent.skill_commands._load_skill_payload`` (the loader the spawn
    path runs): normalize the identifier, search the shared roots via
    ``locate_skill``, apply the same platform gate ``skill_view`` applies.
    Deliberately NOT ``skill_view`` itself: its body render touches config
    seams the guard must stay out of, and its internal disabled gate reads the
    poisoned process config — the assignee's own ``skills.disabled`` (already
    fetched) is applied here instead. The SKILL.md read is frontmatter-only in
    effect: nothing executes content from here.
    """
    name = (identifier or "").strip()
    if not name:
        return False
    if ":" in name and not Path(name).is_absolute():
        # plugin-namespaced preload id: stands down (unvalidated). Plugin
        # enablement lives in process config, which a bound worker caller
        # cannot answer for the assignee — refusing would be a false refusal.
        # The spawn-time crash remains the backstop for a dead plugin id.
        return True
    from agent.skill_utils import normalize_skill_lookup_name, parse_frontmatter, skill_matches_platform
    from tools.skills_tool import locate_skill, skill_lookup_path_error, skill_search_dirs

    normalized = normalize_skill_lookup_name(name)
    if skill_lookup_path_error(normalized):
        return False
    roots, _active = skill_search_dirs()
    error, _skill_dir, skill_md = locate_skill(normalized, None, roots)
    if error is not None or skill_md is None:
        return False
    try:
        frontmatter, _body = parse_frontmatter(
            Path(skill_md).read_text(encoding="utf-8-sig")
        )
    except Exception:
        logger.debug("skill-preload guard: SKILL.md unreadable", exc_info=True)
        frontmatter = {}
    if not skill_matches_platform(frontmatter):
        return False  # skill_view refuses to load an unsupported-platform skill
    resolved_name = str(frontmatter.get("name") or Path(skill_md).parent.name)
    # disabled == missing, per build_preloaded_skills_prompt's disabled_as_missing.
    return resolved_name not in disabled and name not in disabled and normalized not in disabled


def _hermes_root(profile_home: str) -> Path:
    """Store root from a resolved profile home (``<root>`` for default,
    ``<root>/profiles/<name>`` for a named profile)."""
    p = Path(profile_home)
    return p.parent.parent if p.parent.name == "profiles" else p


def _display(path: Path) -> str:
    return str(path.expanduser())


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


# --- Spawn-time backstop: park-once classification (t_a98faace, R3) ----------
# This module refuses poison at CREATE time, but pre-existing bad cards and hosts
# without the guard still reach spawn, where ``gateway/session_kanban.py``
# ``_run_task_turns`` dies before turn one. That death used to burn the whole
# ``consecutive_failures`` budget on identical retries (observed: one card, ten
# deaths in seven hours). The crash-accounting lane now parks the card on the
# FIRST such death with a named reason, like ``terminal_provider`` before it
# (precedent 88a1c1f4b1: classify what cannot heal by retry; book it once; keep
# the breaker meaningful for real faults). The marker below is the on-board text
# contract between the raise site and ``skill_preload_death`` — one home, here.

SKILL_PRELOAD_FAILURE_MARKER = "kanban_skills_unavailable:"


class SkillPreloadUnavailable(ValueError):
    """Every demanded ``skills=`` id is unresolvable for the assignee profile.

    Raised pre-first-turn by ``_run_task_turns`` (message = the text contract:
    ``<marker> skills=[...] profile=...``, carried into
    ``worker_result.last_output`` by ``_failure_output``). Stays a ``ValueError``
    so every pre-classification caller and handler is unchanged.
    """


def is_skill_preload_failure(text: str) -> bool:
    """True when *text* carries the spawn-side poison marker."""
    return SKILL_PRELOAD_FAILURE_MARKER in (text or "")


def skill_preload_death(
    conn: sqlite3.Connection, task_id: str, claimer: Optional[str]
) -> Optional[str]:
    """Named diagnosis if this claim's worker died pre-turn-1 on the poison.

    Reads back the worker's own ``worker_result`` event — the ONLY board-visible
    home of the marker (the traceback itself goes to the profile's
    managed-worker.log, and the per-task log the crash sweep tail-reads never
    carries it; verified against the t_47c55b4e storm). The match is per-claim:
    a stale run's poison text must not park a card whose current worker died of
    something else. Returns ``None`` on any absence — pure read, books nothing.
    """
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'worker_result'"
        " ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0] or "")
    except (TypeError, ValueError):  # malformed payload: never let the classifier wedge the tick
        return None
    if not isinstance(payload, dict) or payload.get("claim_lock") != claimer:
        return None
    last_output = str(payload.get("last_output") or "")
    if not is_skill_preload_failure(last_output):
        return None
    return last_output[-300:]


def park_skill_preload_death(
    conn: sqlite3.Connection,
    task_id: str,
    pid: Optional[int],
    claimer: Optional[str],
    record_failure,
) -> Optional[bool]:
    """Book a poison crash as park-once; ``None`` when this death is not the poison.

    The dispatcher's crash-accounting seam (``kanban_db_dispatch._account_crashes``
    elif): on a marker match, books via *record_failure* with ``force_trip`` —
    the same shape as ``terminal_provider``, because a retry cannot heal a
    misconfigured ``skills=`` — and returns the breaker verdict. ``sticky`` is
    implied by the force-trip park: ``recompute_ready`` must not resume the card
    before the operator fixes the preload (precedent 88a1c1f4b1).

    *record_failure* is ``kanban_db_dispatch._record_task_failure`` passed by the
    caller: keeps this module import-light (no cycle into the dispatcher) and
    keeps the dispatcher's monkeypatch seam authoritative in tests.
    """
    reason = skill_preload_death(conn, task_id, claimer)
    if reason is None:
        return None
    return record_failure(
        conn, task_id,
        error=f"skill preload unavailable — {reason}",
        outcome="crashed",
        force_trip=True,
        release_claim=False,
        end_run=False,
        event_payload_extra={"pid": pid, "claimer": claimer, "skill_preload_unavailable": True},
    )
