"""Gates for the fixed, git-managed pipeline prompts (kanban card t_80a878f7).

One file per pipeline step under ``docs/pipeline-prompts/``. These gates are
the card's done-when checks:

1. Every step in ``docs/reviewer-roles.yaml`` points at a prompt file BY PATH
   (``prompt_file``), and a referenced file that does not exist fails here.
2. No prompt text lives inline in the YAML: a key named ``prompt`` anywhere in
   the mapping fails.
3. Every prompt file carries a machine-checkable version (frontmatter
   ``version:``) so the launcher log line ``prompt=<file>@<git sha>`` traces to
   a reviewable version.
4. Reviewer prompts teach exactly the shared ladder that
   ``hermes_cli/review_format_check.py`` enforces — ``SEVERITIES`` imported
   from the checker, never a second list here — and no prompt carries a word
   from a foreign severity ladder (the pre-2026-12-05 ladder included).
5. Hard rules every prompt carries: reviewers and the decider are read-only;
   no seat runs interactively, so no prompt may tell its reader to ask a human.
6. Every example comment inside a reviewer prompt parses VALID under the
   canonical checker (the same bar the role skills hold themselves to).

Ruling provenance: Evan's one-scale ruling (2026-12-05) plus principal-engineer
ruling on card t_80a878f7 (2026-12-05): one vocabulary
``pass``/``minor``/``moderate``/``major``/``critical``; reviewers emit the last
four; the verdict, not the finding word, is the blocking bit; ``pass`` stays
the product manager's word.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROMPT_DIR = ROOT / "docs" / "pipeline-prompts"
MAPPING = ROOT / "docs" / "reviewer-roles.yaml"

# role -> expected signing profile, or None for the non-reviewing seats whose
# prompts must not carry reviewer comment examples at all.
PROMPT_FILES = {
    "reviewer-architect-a.md": "principal-engineer",
    "reviewer-architect-b.md": "architect2",
    "reviewer-correctness.md": "correctness",
    "reviewer-test.md": "test",
    "decider.md": None,
    "deployer.md": None,
}
REVIEWER_FILES = {f: p for f, p in PROMPT_FILES.items() if p}
READ_ONLY_FILES = [*REVIEWER_FILES, "decider.md"]

# Foreign ladders: the pre-2026-12-05 scale (dead on the wire — the checker
# rejects these tokens now), plus generic ladders that must never leak into a
# fixed prompt. Matched word-boundary, case-insensitive.
FOREIGN_WORDS = [
    r"must-fix",
    r"should-fix",
    r"nits?",
    r"blockers?",
    r"sev-?[12](?![0-9])",
    r"(?<![a-z0-9])p[012](?![0-9])",
    r"high priority",
    r"medium priority",
    r"low priority",
]
FOREIGN_RE = re.compile(
    "|".join(rf"(?:\b{w}\b)" for w in FOREIGN_WORDS), re.IGNORECASE
)


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "review_format_check", ROOT / "hermes_cli" / "review_format_check.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CHECKER = _load_checker()


def _load_mapping_raw() -> str:
    return MAPPING.read_text(encoding="utf-8")


def _load_mapping() -> dict:
    from ruamel.yaml import YAML

    return YAML(typ="safe", pure=True).load(_load_mapping_raw())


def _frontmatter(text: str) -> dict:
    """Parse the leading `--- ... ---` YAML block of a prompt file."""
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    assert m, "prompt file must open with a `---` frontmatter block"
    from ruamel.yaml import YAML

    data = YAML(typ="safe", pure=True).load(m.group(1))
    assert isinstance(data, dict)
    return data


def _review_comment_blocks(text: str) -> list[str]:
    return re.findall(r"^```review-comment\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("name", sorted(PROMPT_FILES))
def test_prompt_file_exists(name: str) -> None:
    assert (PROMPT_DIR / name).is_file(), f"missing prompt file docs/pipeline-prompts/{name}"


@pytest.mark.parametrize("name", sorted(PROMPT_FILES))
def test_frontmatter_names_and_versions_the_file(name: str) -> None:
    fm = _frontmatter((PROMPT_DIR / name).read_text(encoding="utf-8"))
    assert fm.get("name") == name.removesuffix(".md")
    version = fm.get("version")
    assert isinstance(version, int) and version >= 1, "version: must be a positive integer"


def test_yaml_references_every_prompt_file_by_path_and_files_exist() -> None:
    """The card's guard: a referenced prompt file that does not exist fails."""
    mapping = _load_mapping()
    assert mapping.get("version") == 2, "docs/reviewer-roles.yaml must be schema v2"
    roles = mapping["roles"]
    assert set(roles) == {"architect1", "architect2", "correctness", "test",
                          "decider", "deployer"}
    referenced = set()
    for role, row in roles.items():
        prompt_file = row.get("prompt_file")
        assert prompt_file, f"role {role} has no prompt_file"
        assert str(prompt_file).startswith("docs/pipeline-prompts/"), (
            f"role {role} prompt_file must live in docs/pipeline-prompts/"
        )
        path = ROOT / str(prompt_file)
        assert path.is_file(), f"role {role} references missing prompt file {prompt_file}"
        referenced.add(path.name)
    # No orphan prompt files either.
    on_disk = {p.name for p in PROMPT_DIR.glob("*.md")}
    assert on_disk == referenced | set(PROMPT_FILES), (
        "prompt files on disk and referenced by the YAML must match"
    )


def test_no_prompt_text_inline_in_yaml() -> None:
    """Schema v2: no key named `prompt` may appear anywhere in the mapping."""
    mapping = _load_mapping()

    def walk(node, where):
        if isinstance(node, dict):
            assert "prompt" not in node, f"inline `prompt:` key at {where}"
            for key, value in node.items():
                walk(value, f"{where}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{where}[{i}]")

    walk(mapping, "mapping")


def test_prompt_files_carry_no_foreign_severity_ladder() -> None:
    """One scale (Evan, 2026-12-05): foreign severity words never appear.

    This includes the pre-2026-12-05 ladder (must-fix / should-fix / nit):
    those tokens die at the auditor now, so a prompt that mentions them would
    train reviewers into invalid comments.
    """
    for name in sorted(PROMPT_FILES):
        text = (PROMPT_DIR / name).read_text(encoding="utf-8")
        hits = sorted({m.group(0).lower() for m in FOREIGN_RE.finditer(text)})
        assert not hits, f"{name} carries foreign severity words: {hits}"


def test_reviewer_prompts_teach_exactly_the_checkers_ladder() -> None:
    """SEVERITIES from the checker is the single source; `pass` stays out.

    That `pass` can never act as a severity is enforced where it matters: the
    example gate below runs the canonical checker over every example, and the
    checker rejects a `pass` token. The prose guard is
    ``test_reserved_pass_note_present``.
    """
    assert CHECKER.SEVERITIES == ("major", "moderate", "minor", "critical")
    for name in sorted(REVIEWER_FILES):
        text = (PROMPT_DIR / name).read_text(encoding="utf-8")
        for sev in CHECKER.SEVERITIES:
            assert re.search(rf"\b{sev}\b", text), f"{name} never defines severity {sev}"


def test_reserved_pass_note_present() -> None:
    """Every reviewer prompt says pass belongs to the product manager."""
    for name in sorted(REVIEWER_FILES):
        text = (PROMPT_DIR / name).read_text(encoding="utf-8")
        assert re.search(r"`pass`", text) and "product manager" in text, (
            f"{name} must carry the pass-is-PM-only reservation"
        )


@pytest.mark.parametrize("name", sorted(REVIEWER_FILES))
def test_reviewer_prompt_examples_parse_valid(name: str) -> None:
    profile = REVIEWER_FILES[name]
    blocks = _review_comment_blocks((PROMPT_DIR / name).read_text(encoding="utf-8"))
    assert blocks, f"{name} must carry at least one fenced review-comment example"
    for block in blocks:
        body = block.strip("\n")
        assert body.startswith(f"[{profile}]"), f"{name} example not signed [{profile}]"
        assert CHECKER.check_comment(body, profile) == [], (
            f"{name} example fails the canonical checker: {body!r}"
        )


@pytest.mark.parametrize("name", ["decider.md", "deployer.md"])
def test_non_reviewer_prompts_carry_no_reviewer_comment_examples(name: str) -> None:
    """Decider/deployer do not post reviewer-format comments; no examples."""
    assert _review_comment_blocks((PROMPT_DIR / name).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("name", READ_ONLY_FILES)
def test_read_only_rule_present(name: str) -> None:
    text = (PROMPT_DIR / name).read_text(encoding="utf-8")
    assert "You are read-only: never modify the checkout." in text, (
        f"{name} must carry the read-only hard rule verbatim"
    )


@pytest.mark.parametrize("name", sorted(PROMPT_FILES))
def test_headless_rule(name: str) -> None:
    text = (PROMPT_DIR / name).read_text(encoding="utf-8")
    assert "headless" in text.lower(), f"{name} must state the seat runs headless"
    for banned in ("ask your human", "human partner", "ask the user"):
        assert banned not in text.lower(), f"{name} tells the reader to {banned!r}"


@pytest.mark.parametrize("name", sorted(PROMPT_FILES))
def test_task_id_placeholder(name: str) -> None:
    """Prompts are static text; the launcher composes them with the task id."""
    text = (PROMPT_DIR / name).read_text(encoding="utf-8")
    assert "{task_id}" in text, f"{name} must reference the task via {{task_id}}"
