"""Approved pipeline-skill data + checker gates (kanban card t_c9ddff52).

Two things are proven in CI:
  1. ``tools/pipeline_skills_approved.json`` (the skill list Evan approved for the
     review fan-out, written down as data) is internally sane: the shared removal
     group has its 43 entries, the eight pipeline profiles are all present, the
     four reviewer seats are compared exactly, no skill is simultaneously
     expected and removed, and each reviewer seat expects its own charter.
  2. ``tools/check_pipeline_skills.py`` (the script ops runs before turning the
     fan-out on) really fails on each drift shape: a removed skill creeping back,
     a missing expected skill, a bad frontmatter name, a missing required file —
     and really passes a compliant synthetic profile tree.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import json

import pytest

ROOT = Path(__file__).resolve().parents[2]
DATA_PATH = ROOT / "tools" / "pipeline_skills_approved.json"
CHECKER_PATH = ROOT / "tools" / "check_pipeline_skills.py"

PIPELINE_PROFILES = {
    "architect-a", "architect-b", "correctness", "test-viewer",
    "principal-engineer", "pm", "code-monkey", "ops",
}
REVIEWER_PROFILES = {"architect-a", "architect-b", "correctness", "test-viewer"}
CHARTERS = {
    "architect-a": "architect1-review",
    "architect-b": "architect2-review",
    "correctness": "correctness-review",
    "test-viewer": "test-review",
}


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_pipeline_skills", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def data():
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def test_profiles_complete(data):
    assert set(data["profiles"]) == PIPELINE_PROFILES


def test_reviewer_removed_group_is_43(data):
    group = data["groups"]["reviewer_removed_43"]
    assert len(group) == 43
    assert len(set(group)) == 43
    assert "software-development/requesting-code-review" in group
    assert "wiki-maintenance" in group


def test_reviewers_exact_and_seated_on_their_charter(data):
    for name, spec in data["profiles"].items():
        if name in REVIEWER_PROFILES:
            assert spec["mode"] == "exact", name
            assert CHARTERS[name] in spec["expected"], name
            assert "autonomous-ai-agents/hermes-agent" in spec["expected"], name
            assert "software-development/codebase-inspection" in spec["expected"], name
            assert "software-development/github" in spec["expected"], name
        else:
            assert spec["mode"] == "subset", name


def test_no_skill_both_expected_and_removed(data):
    for name, spec in data["profiles"].items():
        removed = set()
        for group in spec["removed_groups"]:
            removed.update(data["groups"][group])
        removed.update(spec["removed_extra"])
        assert not set(spec["expected"]) & removed, name


def test_customized_implementer_skills_pinned(data):
    """The three customized code-monkey skills must be pinned present, not removed."""
    expected = set(data["profiles"]["code-monkey"]["expected"])
    for skill in ("software-development/test-driven-development",
                  "software-development/systematic-debugging",
                  "software-development/requesting-code-review"):
        assert skill in expected


# ---------------------------------------------------------------- checker behaviour

def _make_profile(root: Path, name: str, skills: set[str], bad_name: str | None = None):
    skills_root = root / name / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)  # the seat itself must be provisioned
    for skill in skills:
        target = skills_root / skill
        target.mkdir(parents=True, exist_ok=True)
        declared = bad_name if skill == bad_name else Path(skill).name
        (target / "SKILL.md").write_text(
            f"---\nname: {declared}\n---\n\n# {declared}\n", encoding="utf-8")


def _compliant_tree(root: Path, data: dict) -> None:
    for name, spec in data["profiles"].items():
        _make_profile(root, name, set(spec["expected"]))
    ref = root / "principal-engineer" / "skills" / "writing-plans" / "references"
    ref.mkdir(parents=True, exist_ok=True)
    (ref / "builder-check-prompt.md").write_text("ladder\n", encoding="utf-8")


def test_checker_passes_on_compliant_tree(tmp_path, data):
    _compliant_tree(tmp_path, data)
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 0


def test_checker_fails_when_removed_skill_reappears(tmp_path, data):
    _compliant_tree(tmp_path, data)
    _make_profile(tmp_path, "architect-a", {"software-development/requesting-code-review"})
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_fails_on_unexpected_skill_in_exact_reviewer(tmp_path, data):
    _compliant_tree(tmp_path, data)
    _make_profile(tmp_path, "architect-b", {"fleet-model-pins"})
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_fails_when_expected_skill_missing(tmp_path, data):
    _compliant_tree(tmp_path, data)
    missing = tmp_path / "correctness" / "skills" / "verification-before-completion"
    (missing / "SKILL.md").unlink()
    missing.rmdir()
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_tolerates_extra_skills_in_subset_profiles(tmp_path, data):
    """The implementer seats own their own working knowledge; extras are legal there."""
    _compliant_tree(tmp_path, data)
    _make_profile(tmp_path, "code-monkey", {"hermes-lcm"})
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 0


def test_checker_fails_on_frontmatter_name_mismatch(tmp_path, data):
    skills = set(data["profiles"]["code-monkey"]["expected"])
    _compliant_tree(tmp_path, data)
    # rebuild one seat with a bad declared name
    bad = tmp_path / "code-monkey" / "skills" / "receiving-code-review" / "SKILL.md"
    bad.write_text("---\nname: something-else\n---\n", encoding="utf-8")
    assert skills  # sanity
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_fails_on_missing_required_file(tmp_path, data):
    _compliant_tree(tmp_path, data)
    (tmp_path / "principal-engineer" / "skills" / "writing-plans"
     / "references" / "builder-check-prompt.md").unlink()
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_fails_on_missing_profile(tmp_path, data):
    _compliant_tree(tmp_path, data)
    import shutil
    shutil.rmtree(tmp_path / "test-viewer")
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(DATA_PATH)]) == 1


def test_checker_survives_bom_prefixed_inputs(tmp_path, data):
    """House footgun rule: Windows tooling BOMs files it touches.

    CI's footguns guard caught the checker reading utf-8; both readers now use
    utf-8-sig. This pins the fix: a BOM on the data file or on a SKILL.md is
    read like a BOM-less one, not a drift report.
    """
    _compliant_tree(tmp_path, data)
    skill_md = next((tmp_path / "architect-a" / "skills").glob("*/SKILL.md"))
    skill_md.write_bytes(b"\xef\xbb\xbf" + skill_md.read_bytes())
    bom_data = tmp_path / "approved_bom.json"
    bom_data.write_bytes(b"\xef\xbb\xbf" + DATA_PATH.read_bytes())
    checker = _load_checker()
    assert checker.main(["--profiles-root", str(tmp_path), "--data", str(bom_data)]) == 0
