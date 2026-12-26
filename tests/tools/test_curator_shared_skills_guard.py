"""Regression tests for autonomous writes to the fleet shared-skills directory."""

from contextlib import contextmanager
import json
from unittest.mock import patch

import pytest

from tools.skill_manager_guards import _background_review_preflight
from tools.skill_manager_tool import _patch_skill, skill_manage
from tools.skill_manager_guards import mark_background_review_skill_read
from tools.skill_provenance import (
    BACKGROUND_REVIEW,
    reset_current_write_origin,
    set_current_write_origin,
)


VALID_SKILL = """---
name: shared-skill
description: A shared skill used by the regression test.
---

# Shared skill

OLD_MARKER
"""


@contextmanager
def _shared_layout(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    local = home / "skills"
    shared = home / "shared-skills"
    local.mkdir(parents=True)
    shared.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    with (
        patch("tools.skills_tool.SKILLS_DIR", local),
        patch("agent.skill_utils.get_all_skills_dirs", return_value=[local, shared]),
        patch("agent.skill_utils.get_skill_create_dir", return_value=shared),
        patch("hermes_constants.get_default_hermes_root", return_value=home),
    ):
        yield local, shared


@contextmanager
def _background_review():
    token = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        yield
    finally:
        reset_current_write_origin(token)


def _write_shared_skill(shared):
    skill_dir = shared / "shared-skill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(VALID_SKILL, encoding="utf-8")
    return skill_dir, skill_md


@pytest.mark.parametrize("action", ["edit", "patch", "write_file", "remove_file", "delete"])
def test_background_review_preflight_refuses_every_shared_mutation(tmp_path, monkeypatch, action):
    with _shared_layout(tmp_path, monkeypatch) as (_, shared):
        _write_shared_skill(shared)
        with _background_review():
            result = _background_review_preflight(action, "shared-skill")
        assert result is not None
        assert result["success"] is False
        assert "shared-skills" in result["error"]
        assert "elight/hermes-reconciler" in result["error"]


def test_background_review_patch_does_not_change_shared_file(tmp_path, monkeypatch):
    with _shared_layout(tmp_path, monkeypatch) as (_, shared):
        _, skill_md = _write_shared_skill(shared)
        with _background_review():
            mark_background_review_skill_read(skill_md)
            result = json.loads(skill_manage(
                action="patch",
                name="shared-skill",
                old_string="OLD_MARKER",
                new_string="NEW_MARKER",
            ))
        assert result["success"] is False
        assert "shared-skills" in result["error"]
        assert "elight/hermes-reconciler" in result["error"]
        assert "OLD_MARKER" in skill_md.read_text(encoding="utf-8")


def test_background_review_create_in_shared_directory_is_refused(tmp_path, monkeypatch):
    with _shared_layout(tmp_path, monkeypatch) as (_, shared):
        with _background_review():
            result = json.loads(skill_manage(
                action="create",
                name="new-shared-skill",
                content=VALID_SKILL.replace("shared-skill", "new-shared-skill"),
            ))
        assert result["success"] is False
        assert "shared-skills" in result["error"]
        assert not (shared / "new-shared-skill").exists()


def test_background_review_batch_cannot_patch_shared_file(tmp_path, monkeypatch):
    with _shared_layout(tmp_path, monkeypatch) as (_, shared):
        _, skill_md = _write_shared_skill(shared)
        with _background_review():
            mark_background_review_skill_read(skill_md)
            result = json.loads(skill_manage(action="batch", name="shared-skill", operations=[{
                "action": "patch",
                "name": "shared-skill",
                "old_string": "OLD_MARKER",
                "new_string": "NEW_MARKER",
            }]))
        assert result["success"] is False
        assert "shared-skills" in result["error"]
        assert "OLD_MARKER" in skill_md.read_text(encoding="utf-8")


def test_numeric_create_category_returns_validation_error(tmp_path, monkeypatch):
    with _shared_layout(tmp_path, monkeypatch):
        with _background_review():
            result = json.loads(skill_manage(
                action="create",
                name="new-shared-skill",
                content=VALID_SKILL.replace("shared-skill", "new-shared-skill"),
                category=123,  # type: ignore[arg-type] — intentionally invalid runtime input
            ))
        assert result["success"] is False
        assert result["error"] == "Category must be a string."


def test_foreground_patch_of_shared_skill_remains_allowed(tmp_path, monkeypatch):
    with _shared_layout(tmp_path, monkeypatch) as (_, shared):
        _, skill_md = _write_shared_skill(shared)
        result = _patch_skill("shared-skill", "OLD_MARKER", "NEW_MARKER")
        assert result["success"] is True
        assert "NEW_MARKER" in skill_md.read_text(encoding="utf-8")
