"""Tests for tools/skill_rot_gate.py — the skill-library rot gate (card t_5d5d0089).

Every check is exercised on a synthetic skill tree; nothing touches the real
~/.hermes. Findings that must NOT fire (cross-skill pointers, repo-path prose
mentions, transitively reachable files) are pinned as hard as the ones that must.
"""

import json
from pathlib import Path

import pytest

from tools.skill_rot_gate import (
    RuleFinding,
    build_registry,
    check_skill,
    discover_skill_dirs,
    main,
    run_gate,
)

FM = """---
name: {name}
description: "Test fixture skill."
---

# {title}

## When to Use

- testing
"""


def make_skill(root: Path, name: str, body: str, files: dict[str, str] | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(FM.format(name=name, title=name) + "\n" + body, encoding="utf-8")
    for rel, content in (files or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return d


def rules(findings: list[RuleFinding]) -> set[str]:
    return {f.rule for f in findings}


def paths(findings: list[RuleFinding], rule: str) -> set[str]:
    return {f.path for f in findings if f.rule == rule}


# ── discovery ────────────────────────────────────────────────────────────────


def test_discovery_finds_nested_and_skips_dotdirs(tmp_path):
    make_skill(tmp_path, "alpha", "body")
    deep = tmp_path / "category" / "beta"
    deep.mkdir(parents=True)
    (deep / "SKILL.md").write_text(FM.format(name="beta", title="beta"), encoding="utf-8")
    make_skill(tmp_path / ".archive", "zombie", "body")
    found = {p.name for p in discover_skill_dirs([tmp_path])}
    assert {"alpha", "beta"} <= found
    assert "zombie" not in found


# ── dangling links ───────────────────────────────────────────────────────────


def test_dangling_local_reference_fails(tmp_path):
    d = make_skill(tmp_path, "solo", "Load `references/gone.md` before acting.")
    f = check_skill(d, build_registry([d]))
    assert "dangling-reference" in rules(f)
    assert "references/gone.md" in paths(f, "dangling-reference")


def test_local_reference_present_does_not_fire(tmp_path):
    d = make_skill(tmp_path, "ok", "Load `references/here.md`.", {"references/here.md": "# hi\n"})
    assert "dangling-reference" not in rules(check_skill(d, build_registry([d])))


def test_cross_skill_reference_resolves(tmp_path):
    make_skill(tmp_path, "owner", "body", {"references/known.md": "# known\n"})
    ptr = make_skill(
        tmp_path, "pointer",
        "See the `owner` skill, `references/known.md` for the procedure.\n")
    reg = build_registry(discover_skill_dirs([tmp_path]))
    assert "dangling-reference" not in rules(check_skill(ptr, reg))


def test_cross_skill_reference_after_form_resolves(tmp_path):
    make_skill(tmp_path, "owner2", "body", {"references/known.md": "# known\n"})
    ptr = make_skill(
        tmp_path, "pointer2",
        "Semantics: see `references/known.md` in `owner2`.\n")
    reg = build_registry(discover_skill_dirs([tmp_path]))
    assert "dangling-reference" not in rules(check_skill(ptr, reg))


def test_skill_view_call_form_resolves(tmp_path):
    make_skill(tmp_path, "owner3", "body", {"references/known.md": "# known\n"})
    ptr = make_skill(
        tmp_path, "pointer3",
        "load `skill_view(name='owner3', file_path='references/known.md')`\n")
    reg = build_registry(discover_skill_dirs([tmp_path]))
    assert "dangling-reference" not in rules(check_skill(ptr, reg))


def test_cross_skill_reference_missing_in_owner_fails(tmp_path):
    make_skill(tmp_path, "owner4", "body")
    ptr = make_skill(tmp_path, "pointer4", "see `owner4` → `references/missing.md`\n")
    reg = build_registry(discover_skill_dirs([tmp_path]))
    f = check_skill(ptr, reg)
    assert "dangling-reference" in rules(f)
    assert "owner4" in next(x.message for x in f if x.rule == "dangling-reference")


def test_named_dead_skill_fails(tmp_path):
    ptr = make_skill(tmp_path, "pointer5", "see `archived-skill` → `references/x.md`\n")
    f = check_skill(ptr, build_registry([ptr]))
    assert "dangling-reference" in rules(f)


def test_repo_path_prose_mentions_are_not_skill_local(tmp_path):
    d = make_skill(
        tmp_path, "prose",
        "run `scripts/run_tests.sh`; probe `shared-scripts/alert_lint.py`; "
        "see `~/.hermes/scripts/thing.py`; the product tree at "
        "`skills/github/scripts/gh-env.sh` is not skill-local.\n")
    f = check_skill(d, build_registry([d]))
    assert not [x for x in f if x.rule == "dangling-reference"]
    assert not [x for x in f if x.rule == "scripts-mention-unresolved"]


def test_scripts_mentions_are_out_of_scope(tmp_path):
    d = make_skill(tmp_path, "dev", "the repo's `scripts/check` gate leg runs ruff.\n")
    assert check_skill(d, build_registry([d])) == []


def test_directory_and_glob_mentions_skipped(tmp_path):
    d = make_skill(tmp_path, "dirs", "files live under `references/` here; see `references/*.md`\n")
    assert "dangling-reference" not in rules(check_skill(d, build_registry([d])))


def test_end_of_sentence_prefix_dot_is_not_a_path(tmp_path):
    d = make_skill(tmp_path, "dots", "All lesson bodies live in the references/. Read them.\n")
    assert "dangling-reference" not in rules(check_skill(d, build_registry([d])))


def test_skill_view_positional_form_resolves(tmp_path):
    make_skill(tmp_path, "owner5", "body", {"templates/audit-prompt.md": "# p\n"})
    ptr = make_skill(
        tmp_path, "pointer6",
        "launch with `skill_view('owner5', file_path='templates/audit-prompt.md')`\n")
    reg = build_registry(discover_skill_dirs([tmp_path]))
    assert "dangling-reference" not in rules(check_skill(ptr, reg))


def test_ignore_marker_suppresses_one_line(tmp_path):
    d = make_skill(
        tmp_path, "marked",
        "record it in its own skill (`references/their.md`) <!-- rot-gate:ignore -->\n")
    assert "dangling-reference" not in rules(check_skill(d, build_registry([d])))


# ── orphans ──────────────────────────────────────────────────────────────────


def test_orphan_reference_fails(tmp_path):
    d = make_skill(tmp_path, "hoard", "body here", {"references/lost.md": "# lost\n"})
    f = check_skill(d, build_registry([d]))
    assert "orphan-file" in rules(f)
    assert "references/lost.md" in paths(f, "orphan-file")


def test_transitive_mention_is_not_orphan(tmp_path):
    d = make_skill(
        tmp_path, "router",
        "index: `references/index.md`\n",
        {"references/index.md": "detail in `references/deep.md`\n",
         "references/deep.md": "# deep\n"})
    assert "orphan-file" not in rules(check_skill(d, build_registry([d])))


def test_unreachable_chain_member_is_orphan(tmp_path):
    d = make_skill(
        tmp_path, "half",
        "index: `references/index.md`\n",
        {"references/index.md": "no pointer here\n", "references/deep.md": "# deep\n"})
    assert "references/deep.md" in paths(check_skill(d, build_registry([d])), "orphan-file")


def test_scripts_are_exempt_from_orphan_rule(tmp_path):
    d = make_skill(tmp_path, "helper", "body", {"scripts/helpers.py": "# nobody names me\n"})
    assert "orphan-file" not in rules(check_skill(d, build_registry([d])))


# ── size caps (must match skill_manager_tool's measure) ──────────────────────


def test_hard_cap_full_file_measure(tmp_path):
    d = make_skill(tmp_path, "fat", "x" * 100_100)
    f = check_skill(d, build_registry([d]))
    assert "over-hard-cap" in rules(f)


def test_near_cap_warns_but_not_fatal(tmp_path):
    d = make_skill(tmp_path, "wall", "x" * 95_500)
    f = check_skill(d, build_registry([d]))
    assert "near-hard-cap" in rules(f)
    assert all(not x.fatal for x in f if x.rule == "near-hard-cap")


def test_supporting_file_over_char_cap_fails(tmp_path):
    d = make_skill(tmp_path, "dump", "see `references/big.md`",
                   {"references/big.md": "x" * 100_001})
    assert "oversized-file" in rules(check_skill(d, build_registry([d])))


def test_supporting_file_over_byte_cap_fails(tmp_path):
    d = make_skill(tmp_path, "dump2", "ship `assets/big.bin`")
    (d / "assets").mkdir()
    (d / "assets" / "big.bin").write_bytes(b"\x00" * (1_048_576 + 1))
    f = check_skill(d, build_registry([d]))
    assert "file-too-large" in rules(f)
    # the char cap is text-only; a binary must not also be flagged by it
    assert "oversized-file" not in rules(f)


# ── gate run + baseline ratchet ──────────────────────────────────────────────


def test_run_gate_exit_and_baseline_suppression(tmp_path):
    make_skill(tmp_path, "bad", "load `references/gone.md`")
    make_skill(tmp_path, "good", "see `references/fine.md`", {"references/fine.md": "# fine\n"})
    findings, suppressed = run_gate([tmp_path], baseline=[])
    assert findings and all(x.skill == "bad" for x in findings)
    baseline = [{"skill": "bad", "rule": findings[0].rule,
                 "path": findings[0].path, "reason": "known, tracked elsewhere"}]
    findings2, suppressed2 = run_gate([tmp_path], baseline=baseline)
    assert findings2 == []
    assert suppressed == []              # first run had no baseline to suppress with
    assert len(suppressed2) == 1         # same finding now suppressed, not deleted


def test_baseline_read_tolerates_bom(tmp_path):
    """A BOM-prefixed baseline must still parse (windows-footgun policy: reads
    take utf-8-sig). Windows tooling (PowerShell Set-Content/Out-File) BOMs
    files it touches; a plain utf-8 read makes json.loads die with
    'Expecting value: line 1 column 1', turning a fully-baselined tree red.
    utf-8-sig strips a BOM and reads BOM-less files byte-identically."""
    make_skill(tmp_path, "bad", "load `references/gone.md`")
    findings, _ = run_gate([tmp_path], baseline=[])
    assert findings  # premise: the tree is dirty until the baseline suppresses it
    bpath = tmp_path / "baseline.json"
    bpath.write_text(json.dumps({"findings": [
        {"skill": "bad", "rule": findings[0].rule,
         "path": findings[0].path, "reason": "tracked elsewhere"}]}),
        encoding="utf-8-sig")            # BOM-prefixed, as Windows writes
    assert main(["--root", str(tmp_path), "--baseline", str(bpath)]) == 0
