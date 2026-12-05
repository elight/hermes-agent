"""Reviewer-role wiring gates (kanban card t_25a0538e).

Proves the review fan-out's shared contract in CI:
  1. the four reviewer skills ship under ``optional-skills/review/`` with their
     frontmatter ``name`` matching the directory (this is what makes them loadable);
  2. every fenced comment example inside the skills parses VALID under the vendored
     canonical checker (``hermes_cli/review_format_check.py``), so no skill can teach
     a format the auditor would reject;
  3. the checker's own ``--self-test`` still passes from the vendored copy;
  4. drift gate: ``architect1-review`` and ``architect2-review`` are one shared body —
     they may differ ONLY at the frontmatter ``name:`` line and the Starting strategy
     section (acceptance: same skills, different starting strategy);
  5. the architect skills keep test files out of scope and keep the No-taste rule;
  6. ``docs/reviewer-roles.yaml`` maps the four roles to profiles/skills/prompts, with
     Architect 1 pinned to ``principal-engineer`` and Architect 2 to ``architect2``.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
REVIEW_SKILLS = ROOT / "optional-skills" / "review"
CHECKER = ROOT / "hermes_cli" / "review_format_check.py"
MAPPING = ROOT / "docs" / "reviewer-roles.yaml"

# skill directory -> the profile tag that skill signs reports with.
ROLE_SKILLS = {
    "architect1-review": "principal-engineer",
    "architect2-review": "architect2",
    "correctness-review": "correctness",
    "test-review": "test",
}

STRATEGY_MARKER = "### Strategy"
PROCEDURE_MARKER = "## Procedure"


def _skill_text(name: str) -> str:
    return (REVIEW_SKILLS / name / "SKILL.md").read_text(encoding="utf-8")


def _load_checker():
    spec = importlib.util.spec_from_file_location("review_format_check", CHECKER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fenced_blocks(text: str) -> list[str]:
    return re.findall(r"^```[a-z-]*\n(.*?)^```\n", text, re.MULTILINE | re.DOTALL)


def _split_frontmatter(text: str) -> tuple[str, str]:
    assert text.startswith("---\n")
    frontmatter, rest = text[4:].split("\n---\n", 1)
    return frontmatter, rest


def _split_strategy(rest: str) -> tuple[str, str, str]:
    start = rest.index(STRATEGY_MARKER)
    end = rest.index(PROCEDURE_MARKER)
    return rest[:start], rest[start:end], rest[end:]


def test_checker_vendored_and_self_test_green():
    assert CHECKER.is_file(), "canonical checker must be vendored for the auditor"
    proc = subprocess.run(
        [sys.executable, "-I", str(CHECKER), "--self-test"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_body_file_with_bom_validates_like_bomless(tmp_path):
    """Regression (card t_c1498029): a UTF-8 BOM must not kill a well-formed report.

    ``--body-file`` is how the auditor feeds in a comment written by other
    tooling, and Windows editors prepend a BOM. With the file read as plain
    ``utf-8`` the BOM stays in the text, line 1 stops matching the tag regex,
    and a valid report is rejected E_TAG — burning a reviewer retry for a
    comment that counts. The read must be ``utf-8-sig``, which strips the BOM
    and is byte-identical for BOM-less input.
    """
    body = (
        "[test] Review of the retry change.\n"
        "FINDING: src/a.py#L1-L2 bad anchor, major"
    )
    runs = {}
    for label, text in (("bom", "\ufeff" + body), ("plain", body)):
        path = tmp_path / f"{label}.md"
        path.write_bytes(text.encode("utf-8"))
        runs[label] = subprocess.run(
            [sys.executable, "-I", str(CHECKER),
             "--author", "test", "--body-file", str(path)],
            capture_output=True, text=True, timeout=120, check=False,
        )
    assert runs["plain"].returncode == 0, runs["plain"].stdout + runs["plain"].stderr
    assert runs["bom"].returncode == 0, (
        "BOM-prefixed valid comment was rejected "
        f"(stdout={runs['bom'].stdout!r}): the --body-file read must use utf-8-sig"
    )
    assert runs["bom"].stdout == runs["plain"].stdout


@pytest.mark.parametrize("skill", sorted(ROLE_SKILLS))
def test_skill_loadable_identity(skill: str):
    frontmatter, _ = _split_frontmatter(_skill_text(skill))
    names = [line for line in frontmatter.splitlines() if line.startswith("name:")]
    assert names == [f"name: {skill}"], f"{skill}: frontmatter name must match directory"


@pytest.mark.parametrize("skill", sorted(ROLE_SKILLS))
def test_skill_examples_parse_valid(skill: str):
    tag = ROLE_SKILLS[skill]
    checker = _load_checker()
    blocks = [b for b in _fenced_blocks(_skill_text(skill))
              if re.match(rf"^\[{re.escape(tag)}\](\s|$)", b)]
    assert blocks, f"{skill}: no fenced [{tag}] comment examples found"
    for block in blocks:
        errors = checker.check_comment(block.rstrip("\n"), author=tag)
        assert errors == [], f"{skill}: example fails canonical checker: {errors}"
    finding_blocks = [b for b in blocks if "FINDING:" in b]
    clean_blocks = [b for b in blocks if b.rstrip("\n") == f"[{tag}] No findings."]
    assert finding_blocks, f"{skill}: needs a sample findings comment"
    assert clean_blocks, f"{skill}: needs the exact no-findings comment"


def test_architect_drift_gate():
    """One shared body; only the name line and the Starting strategy section may differ."""
    fm1, rest1 = _split_frontmatter(_skill_text("architect1-review"))
    fm2, rest2 = _split_frontmatter(_skill_text("architect2-review"))
    lines1, lines2 = fm1.splitlines(), fm2.splitlines()
    assert len(lines1) == len(lines2)
    for a, b in zip(lines1, lines2):
        if a != b:
            assert a.startswith("name: ") and b.startswith("name: "), (
                f"architect frontmatter drifted outside name:: {a!r} vs {b!r}"
            )
    pre1, strat1, tail1 = _split_strategy(rest1)
    pre2, strat2, tail2 = _split_strategy(rest2)
    assert pre1 == pre2, "architect bodies drifted before the strategy section"
    assert tail1 == tail2, "architect bodies drifted after the strategy section"
    assert strat1 != strat2, "the two architects must carry different starting strategies"
    assert "Strategy A" in strat1 and "principal-engineer" in strat1
    assert "Strategy B" in strat2 and "architect2" in strat2


@pytest.mark.parametrize("skill", ["architect1-review", "architect2-review"])
def test_architects_keep_tests_out_of_scope(skill: str):
    text = _skill_text(skill)
    assert "Test files are out of scope: never open them." in text
    assert "test_*.py" in text and "*_test.py" in text
    assert "No-taste rule" in text


@pytest.mark.parametrize("skill", sorted(ROLE_SKILLS))
def test_skill_points_at_canonical_spec(skill: str):
    text = _skill_text(skill)
    assert "docs/reviewer-comment-format.md" in text
    assert "review_format_check.py" in text


# Byte-for-byte identity with the reviewed/approved artifacts, as recorded in the
# parent cards' completion metadata (t_6c466bc6, t_a15f7e2f, t_b5b866b8, t_e172814a).
# Any content change to these six files must go through review of that content first.
# Re-pinned at t_c1498029 (PR #85 gate, ordered by principal-engineer 2026-12-04):
# checker --body-file read utf-8 -> utf-8-sig (BOM footgun); the three role skills
# drop related_skills: [requesting-code-review] (auto-fix semantics contradict the
# read-only reviewer contract; empty list matches the shipped test-review shape).
# Re-pinned at t_80a878f7 (2026-12-05, principal-engineer ruling under Evan's
# one-scale ruling): severity ladder renamed to the shared scale — checker
# SEVERITIES = (major, moderate, minor, critical), spec bumped to v2.0, four role
# skill bodies re-severitied. Skill-body edits are in scope for the severity words
# only; nothing else in those bodies changed on this card.
APPROVED_SHA256 = {
    "docs/reviewer-comment-format.md": "1e8dc77da5f6d4746841db55cfaf21ac1cc7d1f89a4db4d3ad56a437d72c2c74",
    "hermes_cli/review_format_check.py": "1038bcfecc4458a6898571c593f65a6befab25eeda998ae813c65a33206da88d",
    "optional-skills/review/architect1-review/SKILL.md": "7442686d15326bebe1b2ebc46eaf7cd23baf37f97a6c2ac099d98e6da6aacaaf",
    "optional-skills/review/architect2-review/SKILL.md": "5284ca5c041782449ff537968c38f44c8bbf0a5e500d4354e7aa4dedf040cb69",
    "optional-skills/review/correctness-review/SKILL.md": "d99554dbf2d8f562c8969d1b337de5be98ab59ffef03368a4a875578017854a9",
    "optional-skills/review/test-review/SKILL.md": "dbe5ca1586415e0cc0b58b49d27daf365ea473f2b17b5b2e33e1dd43338272e3",
}


def test_shipment_is_exact_copy_of_approved_artifacts():
    import hashlib

    for rel, digest in APPROVED_SHA256.items():
        actual = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
        assert actual == digest, f"{rel}: drifted from the approved artifact bytes"


def test_no_shipped_default_wires_the_reviewer_mapping():
    """Negative guard: nothing shipped may consume docs/reviewer-roles.yaml yet.

    The review fan-out / auditor (t_1f2a243c) is the card that will teach the
    dispatcher to read role mappings, and deploying the mapping into a live
    config.yaml is a principal-engineer action. Until then the key must not
    appear in the shipped default configuration.
    """
    defaults = (ROOT / "hermes_cli" / "config_defaults.py").read_text(encoding="utf-8")
    assert "reviewer_roles" not in defaults


@pytest.mark.parametrize("skill", sorted(ROLE_SKILLS))
def test_skill_has_no_machine_local_paths(skill: str):
    text = _skill_text(skill)
    for needle in ("/home/", "/Users/", "C:\\"):
        assert needle not in text, f"{skill}: machine-local path {needle!r}"


@pytest.fixture(scope="module")
def mapping() -> dict:
    assert MAPPING.is_file(), "docs/reviewer-roles.yaml must ship with the mapping"
    return YAML(typ="safe").load(MAPPING.read_text(encoding="utf-8"))


def test_mapping_roles_and_profiles(mapping: dict):
    assert mapping["version"] == 2
    roles = mapping["roles"]
    assert set(roles) == {
        "architect1", "architect2", "correctness", "test", "decider", "deployer",
    }
    # Acceptance: Architect 1 stays principal-engineer; Architect 2 is its own profile.
    assert roles["architect1"]["profile"] == "principal-engineer"
    assert roles["architect2"]["profile"] == "architect2"
    assert roles["correctness"]["profile"] == "correctness"
    assert roles["test"]["profile"] == "test"


def test_mapping_skills_resolve_and_prompts_sign(mapping: dict):
    """Prompt TEXT moved to files at schema v2 (card t_80a878f7); the pinning the old
    inline prompts did is now asserted against the referenced prompt files."""
    profile_to_skill = {tag: skill for skill, tag in ROLE_SKILLS.items()}
    for role, tag in (("architect1", "principal-engineer"), ("architect2", "architect2"),
                      ("correctness", "correctness"), ("test", "test")):
        row = mapping["roles"][role]
        assert row["profile"] == tag
        expected = profile_to_skill[row["profile"]]
        assert row["skills"] == [expected], f"{role}: skills row must name {expected}"
        for skill in row["skills"]:
            assert (REVIEW_SKILLS / skill / "SKILL.md").is_file(), f"{role}: skill {skill} not shipped"
        prompt = (ROOT / row["prompt_file"]).read_text(encoding="utf-8")
        assert f"[{row['profile']}]" in prompt, f"{role}: prompt file must pin the signed tag"
        assert "shared format" in prompt and "reviewer-comment-format.md" in prompt
    assert "strategy a" in (ROOT / mapping["roles"]["architect1"]["prompt_file"]).read_text(
        encoding="utf-8").lower()
    assert "strategy b" in (ROOT / mapping["roles"]["architect2"]["prompt_file"]).read_text(
        encoding="utf-8").lower()
    assert mapping["roles"]["architect1"]["prompt_file"] != mapping["roles"]["architect2"]["prompt_file"]
