"""Contract tests for the `forget` skill (card t_8c3b1273).

These pin the command's safety shape — the guard born from the 2026-11-29
incident (a config-less sweep deleted live sessions) must survive at the
COMMAND layer, not only in the CLI. The mechanical authoring standards are
already enforced repo-wide by test_authoring_standards.py; this file tests
only the forget-specific contract prose.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "skills" / "note-taking" / "forget" / "SKILL.md"


def _content() -> str:
    return SKILL.read_text(encoding="utf-8-sig")


def _shell_fence_body(content: str) -> str:
    """Text inside ```bash fences — what an agent would actually paste/run."""
    chunks, fence = [], None
    for line in content.splitlines():
        if fence is None:
            m = re.match(r"^\s*(`{3,})\s*(bash|sh|shell|zsh)\b", line)
            if m:
                fence = m.group(1)
            continue
        if line.strip().startswith(fence):
            fence = None
            continue
        chunks.append(line)
    return "\n".join(chunks)


def test_skill_exists_with_expected_frontmatter():
    content = _content()
    assert content.startswith("---")
    assert "\nname: forget\n" in content
    # the five-store proof is the product; the description must carry both words
    m = re.search(r"^description:\s*[\"']?(.*?)[\"']?\s*$", content, re.MULTILINE)
    assert m and "forget" in m.group(1).lower()
    assert re.search(r"proof|prove", m.group(1).lower()), m.group(1)


def test_canonical_command_carries_config_and_topic():
    body = _shell_fence_body(_content())
    cmd = re.search(
        r"python -m forget_sweep sweep .*--config \"<resolved config path>\"", body
    )
    assert cmd, "canonical command missing or --config was softened"
    assert '--topic "<topic>"' in body
    assert "--alias" in body and "--proof-out" in body


def test_dangerous_flags_never_reach_a_runnable_snippet():
    body = _shell_fence_body(_content())
    assert "--allow-default-home" not in body
    assert "--allow-skip" not in body
    assert "--dry-run" not in body, "dry-run must stay conditional prose, not a fence"


def test_dangerous_flags_are_explicitly_forbidden_in_prose():
    content = _content()
    assert "--allow-default-home" in content and "--allow-skip" in content, (
        "the skill must name the two flags it refuses to pass"
    )
    assert re.search(r"[Nn]ever pass `--allow-default-home`", content)
    assert "never\npass `--allow-skip`" in content or "never pass `--allow-skip`" in content


def test_config_resolution_is_a_closed_list_with_refusal():
    content = _content()
    assert "$FORGET_SWEEP_CONFIG" in content
    assert "$HERMES_HOME/forget/sweep.json" in content
    assert "refuse" in content.lower()
    assert "no third way" in content.lower() or "closed list" in content.lower()
    # the incident is named so future editors know why the guard is load-bearing
    assert "2026-11-29" in content


def test_reply_must_carry_all_five_rows_and_snapshot_verdict():
    content = _content()
    for row in (
        "1.session-store",
        "2.lcm-x",
        "3.hindsight",
        "4.clips",
        "5.wiki-pages",
    ):
        assert row in content, f"reply contract lost store row {row}"
    assert "snapshot" in content.lower()
    assert "NOT CLEAN" in content
    assert "exit 2" in content and "exit 0" in content


def test_time_range_forget_is_out_of_scope_and_refused():
    content = _content()
    assert "time-range" in content.lower() or "time range" in content.lower()
    assert "refuse" in content.lower()


def test_unverified_is_never_upgraded_to_gone():
    content = _content()
    assert "unverified" in content
    assert "never upgrade it to" in content or "report it, never" in content
