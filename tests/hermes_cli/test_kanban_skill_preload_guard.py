"""Kanban skill-preload validation against the ASSIGNEE profile (hermes_cli.kanban_skill_guard).

A card's ``skills=`` preload used to be stored unvalidated. When the assignee profile
could not resolve EVERY id, the first spawn died before turn one with
``ValueError('kanban_skills_unavailable')`` (``gateway/session_kanban.py``
``_run_task_turns``), burning a board-wide ``max_in_progress`` slot and auto-blocking
the card (observed 2026-11-30 as a fleet-wide storm). ``create_task`` and
``assign_task`` now resolve every id against the assignee profile's real lookup set
(profile skills dir + external/shared dirs minus ``skills.disabled`` — the same
semantics ``agent.skill_commands.build_preloaded_skills_prompt`` uses at spawn) and
refuse with the missing ids named.

Posture mirrors the dispatcher itself: an assignee with no live profile dir is never
dispatched (``kanban_db_dispatch`` skips unknown assignees), so its preload list is
inert and creation is NOT refused for it.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


SKILL_MD = """---
name: {name}
description: Fixture skill {name} for preload-validation tests.
---

Body of {name}.
"""


def _mk_skill(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(SKILL_MD.format(name=name), encoding="utf-8")


@pytest.fixture
def skill_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with two live profiles and a shared skills dir.

    ``coder``   — owns ``coder-good`` (profile tier) and ``banned-skill`` (on disk but
                  listed in its own ``skills.disabled``, so the spawn loader treats it
                  as missing); its config adds ``../../skills`` (the shared root) as an
                  external dir, the fixture stand-in for ``~/.hermes/skills``.
    ``reviewer``— owns ``review-skill`` only, and has no external dirs: a preload id
                  living in another profile must not resolve for it (the census bug:
                  reviewer-side skills copied onto code-monkey cards).
    """
    home = tmp_path / ".hermes"
    coder = home / "profiles" / "coder"
    reviewer = home / "profiles" / "reviewer"
    coder.mkdir(parents=True)
    reviewer.mkdir(parents=True)
    # config.yaml is a profile identity marker (named_profile_is_live) — without it
    # resolve_profile_env sees no live profile and the guard stands down.
    (coder / "config.yaml").write_text(
        "skills:\n"
        "  external_dirs:\n"
        "    - ../../skills\n"
        "  disabled:\n"
        "    - banned-skill\n",
        encoding="utf-8",
    )
    (reviewer / "config.yaml").write_text("model: fixture-model\n", encoding="utf-8")
    _mk_skill(coder / "skills" / "coder-good", "coder-good")
    _mk_skill(coder / "skills" / "banned-skill", "banned-skill")
    _mk_skill(reviewer / "skills" / "review-skill", "review-skill")
    _mk_skill(home / "skills" / "shared-skill", "shared-skill")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _create(conn, *, title="t", assignee=None, skills=None, **kw):
    return kb.create_task(conn, title=title, assignee=assignee, skills=skills, **kw)


# ------------------------------------------------------------------ create seam


def test_create_with_resolvable_profile_skill_passes(skill_home):
    """The guard must not reject a preload the assignee profile really resolves."""
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["coder-good"])
        task = kb.get_task(conn, tid)
    assert task.skills == ["coder-good"]


def test_create_with_shared_external_skill_passes(skill_home):
    """Resolution covers the profile's external dirs (shared ~/.hermes/skills stand-in)."""
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["shared-skill"])
        task = kb.get_task(conn, tid)
    assert task is not None and task.skills == ["shared-skill"]


def test_create_refuses_missing_skill_and_names_the_id(skill_home):
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError) as exc:
            _create(conn, assignee="coder", skills=["nope-missing"])
    assert "nope-missing" in str(exc.value)
    with kbc.connect_closing() as conn:
        rows = conn.execute("SELECT id FROM tasks WHERE title = 't'").fetchall()
    assert rows == [], "refused create must not insert a row"


def test_create_refuses_partial_missing_list(skill_home):
    """Any unresolvable id refuses the create: a silently-dropped preload is the
    degraded-worker defect the census recorded, not a warning to sleep through."""
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError) as exc:
            _create(conn, assignee="coder", skills=["coder-good", "nope-missing"])
    assert "nope-missing" in str(exc.value)


def test_create_error_names_the_owning_profile_path(skill_home):
    """The census fix needs the error to say WHO owns the skill (reviewer-side ids
    pasted onto coder cards were the storm's bulk)."""
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError) as exc:
            _create(conn, assignee="coder", skills=["review-skill"])
    msg = str(exc.value)
    assert "review-skill" in msg
    assert "reviewer" in msg, f"error should name the owning profile path: {msg}"


def test_create_refuses_profile_disabled_skill_as_missing(skill_home):
    """skills.disabled counts as missing: build_preloaded_skills_prompt reports a
    disabled id as missing and a worker crash with every id 'missing' follows."""
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError) as exc:
            _create(conn, assignee="coder", skills=["banned-skill"])
    assert "banned-skill" in str(exc.value)


def test_create_without_preload_or_assignee_unaffected(skill_home):
    with kbc.connect_closing() as conn:
        t_plain = _create(conn, title="plain")
        t_ghost_skills = _create(conn, title="unassigned-skills", skills=["nope-missing"])
    # No skills -> guard invisible; skills without an assignee -> the assign seam
    # validates when a profile is picked (an unassigned card never dispatches).
    assert t_plain and t_ghost_skills


def test_unknown_assignee_profile_stands_down(skill_home):
    """No live profile dir -> the dispatcher never spawns this card, so the preload
    cannot crash anything; refusing here would break fixtures and remote-gateway
    hosts. Mirrors kanban_db_dispatch's unknown-assignee skip."""
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="ghost", skills=["anything-at-all"])
        assert kb.get_task(conn, tid).assignee == "ghost"


def test_default_assignee_resolves_against_store_root_skills(skill_home):
    """``default`` is always resolvable (resolve_profile_env never liveness-checks
    it), so its preload validates against the store root's skills dir: the shared
    ``shared-skill`` passes, an invented id refuses with the id named."""
    with kbc.connect_closing() as conn:
        ok = _create(conn, title="default ok", assignee="default", skills=["shared-skill"])
        with pytest.raises(ValueError) as exc:
            _create(conn, title="default bad", assignee="default", skills=["nope-missing"])
    assert ok and "nope-missing" in str(exc.value)


def test_disabled_guard_keeps_board_usable_on_internal_failure(skill_home, monkeypatch):
    """If the resolver itself breaks, the create must proceed (the spawn-time crash
    stays the backstop) — the guard may never wedge the board."""
    from hermes_cli import kanban_skill_guard as ksg

    def boom(*a, **k):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(ksg, "_resolve_for_profile", boom)
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["nope-missing"])
    assert tid


# ------------------------------------------------------------------ assign seam


def test_assign_refuses_profile_lacking_the_preload(skill_home):
    """Moving a card to a profile that cannot load its preload re-arms the spawn
    bomb: refuse the move and keep the card where it was."""
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["coder-good"])
        with pytest.raises(ValueError) as exc:
            kb.assign_task(conn, tid, "reviewer")
        assert "coder-good" in str(exc.value)
        assert kb.get_task(conn, tid).assignee == "coder"


def test_reassign_propagates_the_refusal(skill_home):
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["coder-good"])
        with pytest.raises(ValueError):
            kb.reassign_task(conn, tid, "reviewer")
        assert kb.get_task(conn, tid).assignee == "coder"


def test_assign_to_profile_that_owns_the_preload_passes(skill_home):
    with kbc.connect_closing() as conn:
        tid = _create(conn, title="owned", skills=["review-skill"])
        assert kb.assign_task(conn, tid, "reviewer") is True
        assert kb.get_task(conn, tid).assignee == "reviewer"


def test_assign_unassign_never_validates(skill_home):
    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["coder-good"])
        assert kb.assign_task(conn, tid, None) is True


# -------------------------------------------------------------------- CLI seam


def _cli_args(argv):
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)
    return parser.parse_args(argv)


def test_cli_create_refuses_missing_skill(skill_home, capsys):
    args = _cli_args(["kanban", "create", "CLI bomb", "--assignee", "coder",
                      "--skill", "nope-missing"])
    rc = kc.kanban_command(args)
    assert rc != 0
    err = capsys.readouterr().err
    assert "nope-missing" in err
    with kbc.connect_closing() as conn:
        rows = conn.execute("SELECT id FROM tasks WHERE title = 'CLI bomb'").fetchall()
    assert rows == []


def test_cli_create_resolvable_preload_passes(skill_home, capsys):
    args = _cli_args(["kanban", "create", "CLI ok", "--assignee", "coder",
                      "--skill", "coder-good"])
    rc = kc.kanban_command(args)
    assert rc == 0
    assert "Created" in capsys.readouterr().out
