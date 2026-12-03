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
import sys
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


# ------------------------------------------------------- worker-caller regression
#
# A managed worker binds its FROZEN CALLER session config process-wide
# (``agent/safe_worker_policy.py``; ``agent/managed_worker.py`` binds it at exec),
# and every config reader in the process returns that frozen copy. The real
# ``kanban_create`` caller is such a worker, so the guard must read the
# ASSIGNEE's disable list from the assignee's own config.yaml on disk and must
# ignore the caller's own skills-off posture. Frozen policy binds once per
# process, before runtime imports — so these legs run the create in a fresh
# subprocess (same shape as the review probe).

_WORKER_BOOT = '''"""Subprocess body: bind a frozen CALLER config like the worker bootstrap does,
then create cards as the guard-under-test would see them."""
import json, os, sys
from pathlib import Path

home, tmp, mode, caller_cfg_json, out_path = sys.argv[1:6]
preload_ids = sys.argv[6:]
os.environ["HERMES_HOME"] = home
os.environ["HOME"] = tmp
Path.home = lambda: Path(tmp)

from agent import safe_worker_policy as swp  # bind before runtime imports, like the worker bootstrap
caller_cfg = json.loads(caller_cfg_json)
if mode == "safe":
    swp._bind_safe_worker_policy(safe_mode=True, ignore_user_config=False, config=caller_cfg)
else:
    swp._bind_worker_config(caller_cfg)

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

kb.init_db()
results = {}
for sid in preload_ids:
    try:
        with kbc.connect_closing() as conn:
            kb.create_task(conn, title=f"probe-{sid}", assignee="coder", skills=[sid])
        results[sid] = "PASS"
    except ValueError as exc:
        results[sid] = f"REFUSE: {exc}"
Path(out_path).write_text(json.dumps(results), encoding="utf-8")
'''


def _worker_home(tmp_path) -> Path:
    """Assignee profile ``coder``: owns ``coder-good`` and ``banned-skill``, and
    its OWN ``skills.disabled`` lists only ``banned-skill``. The caller legs
    below freeze a config that disables ``coder-good`` — the correct verdict is
    always coder-good PASS, banned-skill REFUSE, no matter what the caller
    thinks or whether the caller is in safe mode."""
    home = tmp_path / ".hermes"
    coder = home / "profiles" / "coder"
    (coder).mkdir(parents=True)
    (coder / "config.yaml").write_text(
        "skills:\n  disabled:\n    - banned-skill\n", encoding="utf-8")
    _mk_skill(coder / "skills" / "coder-good", "coder-good")
    _mk_skill(coder / "skills" / "banned-skill", "banned-skill")
    return home


def _run_worker_probe(tmp_path, *, mode: str, caller_cfg: dict, ids: list[str]) -> dict:
    import json
    import os
    import subprocess

    home = _worker_home(tmp_path)
    script = tmp_path / "worker_boot.py"
    script.write_text(_WORKER_BOOT, encoding="utf-8")
    out = tmp_path / "results.json"
    repo_root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update({
        "HOME": str(tmp_path), "HERMES_HOME": str(home),
        "PYTHONPATH": str(repo_root),
    })
    proc = subprocess.run(
        [sys.executable, str(script), str(home), str(tmp_path), mode,
         json.dumps(caller_cfg), str(out), *ids],
        cwd=str(repo_root), env=env, capture_output=True, text=True, timeout=180,
        check=False,  # verdict comes from results.json; returncode asserted below with stderr
    )
    assert proc.returncode == 0, f"worker-boot failed ({proc.returncode}):\n{proc.stderr[-3000:]}"
    return json.loads(out.read_text(encoding="utf-8"))


def test_bound_worker_config_does_not_leak_into_the_guard(tmp_path):
    """RED on the render-path guard: it read skills.disabled through process
    config readers, which inside a bound worker return the CALLER's frozen
    config — turning the assignee's resolvable ``coder-good`` into a false
    refusal and letting the assignee-disabled ``banned-skill`` pass."""
    results = _run_worker_probe(
        tmp_path, mode="ordinary",
        caller_cfg={"skills": {"disabled": ["coder-good"]}},
        ids=["coder-good", "banned-skill"],
    )
    assert results["coder-good"] == "PASS", f"false refusal from caller config: {results}"
    assert results["banned-skill"].startswith("REFUSE"), \
        f"assignee's own skills.disabled was ignored: {results}"
    assert "banned-skill" in results["banned-skill"]


def test_safe_mode_worker_caller_is_not_blinded(tmp_path):
    """RED on the render-path guard: a safe-mode caller has ``_skills_off()``
    true, which reported EVERY id as missing and refused every preload a
    troubleshooting worker tried to create. The caller's skills posture has
    nothing to do with the assignee's disk."""
    results = _run_worker_probe(
        tmp_path, mode="safe",
        caller_cfg={"skills": {"disabled": ["coder-good"]}},
        ids=["coder-good", "banned-skill"],
    )
    assert results["coder-good"] == "PASS", f"safe-mode caller poisoned the check: {results}"
    assert results["banned-skill"].startswith("REFUSE"), \
        f"assignee's own skills.disabled was ignored: {results}"


def test_create_does_not_execute_or_record_skill_content(tmp_path, monkeypatch):
    """RED on the render-path guard: create_task ran the full render, so it
    bumped curator telemetry (``skills/.usage.json`` written/updated on every
    create) and EXPANDED — i.e. EXECUTED — ``inline_shell`` snippets from
    SKILL.md bodies at create time (a SKILL.md with a ``!`touch canary``` line
    created the canary file). The guard resolves; it must run nothing and
    write nothing outside the card row."""
    home = tmp_path / ".hermes"
    coder = home / "profiles" / "coder"
    coder.mkdir(parents=True)
    (coder / "config.yaml").write_text("skills:\n  inline_shell: true\n", encoding="utf-8")
    canary = tmp_path / "INLINE_SHELL_RAN"
    sk = coder / "skills" / "coder-good"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text(
        "---\nname: coder-good\ndescription: probe\n---\n\n"
        f"now: !`touch {canary} && echo ran`\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    with kbc.connect_closing() as conn:
        tid = _create(conn, assignee="coder", skills=["coder-good"])
    assert tid, "a resolvable preload must still pass"
    assert not canary.exists(), "create must NOT execute SKILL.md inline shell"
    assert not (sk / ".usage.json").exists() and not (coder / "skills" / ".usage.json").exists(), \
        "create must NOT bump curator usage telemetry"
