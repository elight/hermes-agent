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
     Architect 1 pinned to ``architect-a`` and Architect 2 to ``architect-b``
     (live seat profiles; re-ruled on t_dd916d85).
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

# skill directory -> tag present INSIDE the shipped skill body. Retagged at
# t_a2990ee2 to the live seat profiles (Evan ruling 2026-12-04, executed from
# t_dd916d85): the architect bodies sign architect-a / architect-b, the profile
# each skill directory is installed on. Seat truth: test_reviewer_seat_tags.py.
ROLE_SKILLS = {
    "architect1-review": "architect-a",
    "architect2-review": "architect-b",
    "correctness-review": "correctness",
    "test-review": "test-viewer",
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
        "FINDING: src/a.py#L1-L2 bad anchor, must-fix"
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
    assert "Strategy A" in strat1 and "architect-a" in strat1
    assert "Strategy B" in strat2 and "architect-b" in strat2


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
# Re-pinned at t_b1bf1bd3 (Evan's ruling 2026-12-04): the Test seat's profile is
# renamed test -> test-viewer (`test` is a reserved profile name in
# hermes_cli/profiles.py); re-tag follows profile (skill tags, architect routing
# rows, spec seat table). Method and grammar unchanged.
# Re-pinned again at t_b1bf1bd3 review round 2 (principal-engineer, 2026-12-04):
# completes the same rename where it was missed — spec sections 2.4/2.5 examples and
# section 3 rows retagged, checker EXAMPLES verbatim pairs mirrored, and
# correctness-review's two lane references renamed. No grammar, method, or role-key
# changes.
# Re-worked at t_c8119c41 (2026-12-06, reverting the t_80a878f7 rename): the
# reviewer-side ladder stays must-fix / should-fix / nit (spec v1.0). These six
# files are byte-identical with main again — pins unchanged. Prompt TEXT moved to
# git-managed files under docs/pipeline-prompts/ (schema v2, no inline prompts in
# docs/reviewer-roles.yaml); the prompts are gated by tests/skills/
# test_pipeline_prompts.py, not by these pins.
# Re-pinned at t_a2990ee2 (card approved 2026-12-07; ruling dates to Evan 2026-12-04):
# reviewer skill bodies, the spec's seat table + section 2.1/2.2 examples, and the
# checker EXAMPLES are retagged from the tentative names (principal-engineer as an
# architect seat, architect2) to the LIVE seat profiles architect-a / architect-b.
# The architect bodies' shared tail swaps the chatty-clean-review example to the
# seat-agnostic [<your-profile>] placeholder. Grammar, method, role keys, and
# strategy semantics unchanged; directory names stay architect1-review/architect2-review
# (the live install mapping routes those names). Note: the checker pin here had
# already drifted on main after t_dd916d85 shipped (recorded on t_b677bb0e); this
# re-pin folds that delta in — the pin now matches main@retag byte-for-byte.
APPROVED_SHA256 = {
    "docs/reviewer-comment-format.md": "a67a7420a0319f36b664c124f3aeb75e036e5ce314f8b1db4ea38297ba35cb12",
    "hermes_cli/review_format_check.py": "8ea51377ebd9db390a5f0747b3139ed02480fe9e46f6d2601c10e6c85296b28d",
    "optional-skills/review/architect1-review/SKILL.md": "443120a4f550cc3f70296083f1299528310a722c809273979fbb5722e703f30c",
    "optional-skills/review/architect2-review/SKILL.md": "842002d8fbc9d677753116b58dc9c3ae75dac2b9d18c499fbc71baed11496ecf",
    "optional-skills/review/correctness-review/SKILL.md": "0021cadb39cdf1026eeb3e54dad7f39bd376588921be1979878339dfa97c2231",
    "optional-skills/review/test-review/SKILL.md": "2deecc8e8e7312d9beb0c6f58d668e1562e5250b78ad731c430a92c6e57342ac",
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
    # config_defaults became a package (PR #178, 199d221218), but the split
    # left FLAT siblings that feed DEFAULT_CONFIG/OPTIONAL_ENV_VARS through the
    # package __init__ (e.g. VOICE_DEFAULTS IS DEFAULT_CONFIG["voice"]). Scan
    # every shipped defaults module: the pre-split flat module if it returns,
    # the package modules, and the config_defaults_* siblings. A key wired into
    # any of them is still a shipped default.
    cli = ROOT / "hermes_cli"
    parts = [
        p.read_text(encoding="utf-8")
        for p in sorted(cli.glob("config_defaults*.py"))
        + sorted((cli / "config_defaults").glob("*.py"))
    ]
    assert parts, "hermes_cli/config_defaults (module or package) must ship"
    defaults = "\n".join(parts)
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
    # Acceptance (re-ruled; card t_dd916d85): both architect seats route to
    # their own live profiles; principal-engineer only holds the decider seat.
    assert roles["architect1"]["profile"] == "architect-a"
    assert roles["architect2"]["profile"] == "architect-b"
    assert roles["correctness"]["profile"] == "correctness"
    # Evan's ruling 2026-12-04: `test` is a reserved profile name; the Test
    # seat's profile is `test-viewer` (role key stays `test`).
    assert roles["test"]["profile"] == "test-viewer"


def test_mapping_skills_resolve_and_prompts_sign(mapping: dict):
    """Prompt TEXT moved to files at schema v2 (card t_80a878f7); the pinning the
    old inline prompts did is now asserted against the referenced prompt files.
    Seat profiles follow the live names (Evan ruling 2026-12-04, card t_dd916d85);
    role skills keep their shipped directory names."""
    for role, profile, skill in (
        ("architect1", "architect-a", "architect1-review"),
        ("architect2", "architect-b", "architect2-review"),
        ("correctness", "correctness", "correctness-review"),
        ("test", "test-viewer", "test-review"),
    ):
        row = mapping["roles"][role]
        assert row["profile"] == profile
        assert row["skills"] == [skill], f"{role}: skills row must name {skill}"
        assert all((REVIEW_SKILLS / s / "SKILL.md").is_file() for s in row["skills"])
        prompt = (ROOT / row["prompt_file"]).read_text(encoding="utf-8")
        assert f"[{profile}]" in prompt, f"{role}: prompt file must pin the signed tag"
        assert "shared format" in prompt and "reviewer-comment-format.md" in prompt
    assert "strategy a" in (ROOT / mapping["roles"]["architect1"]["prompt_file"]).read_text(
        encoding="utf-8").lower()
    assert "strategy b" in (ROOT / mapping["roles"]["architect2"]["prompt_file"]).read_text(
        encoding="utf-8").lower()
    assert mapping["roles"]["architect1"]["prompt_file"] != mapping["roles"]["architect2"]["prompt_file"]
