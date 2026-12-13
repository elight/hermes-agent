"""Gates for the review-launch log seam (kanban card t_80a878f7).

The card's done-when: the launcher logs
``review_launch ... prompt=<file>@<git sha>`` so every verdict traces to the
exact prompt text that produced it. This module is the seam; the fan-out
launcher (child card t_1f2a243c) calls it when it starts a reviewer seat.

Two guarantees these tests pin:
1. A prompt file's provenance is its git history: ``prompt_version_ref``
   returns the full commit sha that last touched the file, and REFUSES an
   untracked file (an unlogged, unauditable prompt must stop the launch).
2. ``format_launch_line`` renders path AND sha into one parseable line, and
   every prompt file referenced by ``docs/reviewer-roles.yaml`` resolves to a
   real 40-hex sha in this repository.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAPPING = ROOT / "docs" / "reviewer-roles.yaml"


def _load_seam():
    path = ROOT / "hermes_cli" / "review_launch_log.py"
    assert path.is_file(), "launcher seam module missing"
    spec = importlib.util.spec_from_file_location("review_launch_log", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SEAM = _load_seam()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture()
def tiny_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "docs").mkdir()
    (repo / "docs" / "p.md").write_text("v1 prompt\n", encoding="utf-8")
    _git(repo, "add", "docs/p.md")
    _git(repo, "commit", "-qm", "prompt v1")
    return repo


def test_prompt_version_ref_is_the_commit_that_last_touched_the_file(tiny_repo: Path) -> None:
    first = SEAM.prompt_version_ref(tiny_repo, "docs/p.md")
    assert re.fullmatch(r"[0-9a-f]{40}", first)
    assert first == _git(tiny_repo, "rev-parse", "HEAD")

    # A second commit touching only this file moves the ref.
    (tiny_repo / "docs" / "p.md").write_text("v2 prompt\n", encoding="utf-8")
    _git(tiny_repo, "add", "docs/p.md")
    _git(tiny_repo, "commit", "-qm", "prompt v2")
    second = SEAM.prompt_version_ref(tiny_repo, "docs/p.md")
    assert re.fullmatch(r"[0-9a-f]{40}", second) and second != first


def test_prompt_version_ref_refuses_untracked(tmp_path: Path) -> None:
    # Untracked file inside a real repo: git succeeds with empty history.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "x.md").write_text("untracked\n", encoding="utf-8")
    with pytest.raises(LookupError):
        SEAM.prompt_version_ref(repo, "x.md")
    # A path that is not a git repository at all: same refusal, not a crash.
    with pytest.raises(LookupError):
        SEAM.prompt_version_ref(tmp_path, "x.md")


def test_launch_line_carries_prompt_path_and_sha() -> None:
    line = SEAM.format_launch_line(
        task="t_deadbeef", role="correctness", profile="correctness",
        attempt=1, pid=4242,
        prompt_relpath="docs/pipeline-prompts/reviewer-correctness.md",
        prompt_sha="a" * 40, ts=1700000000,
    )
    assert line.startswith("review_launch ")
    assert "prompt=docs/pipeline-prompts/reviewer-correctness.md@" + "a" * 40 in line
    assert line.endswith(" ts=1700000000")  # MF5 anchor: the window opens at this stamp
    parsed = SEAM.parse_launch_line(line)
    assert parsed is not None
    assert parsed["task"] == "t_deadbeef"
    assert parsed["role"] == "correctness"
    assert parsed["profile"] == "correctness"
    assert parsed["attempt"] == "1"
    assert parsed["pid"] == "4242"
    assert parsed["prompt"] == "docs/pipeline-prompts/reviewer-correctness.md"
    assert parsed["sha"] == "a" * 40
    assert parsed["ts"] == "1700000000"
    assert SEAM.parse_launch_line("some other log line") is None
    # ts is mandatory grammar (t_1f2a243c MF5): the pre-ts shape must not parse.
    assert SEAM.parse_launch_line(line.rsplit(" ts=", 1)[0]) is None
    for bad_ts in (0, -5):
        try:
            SEAM.format_launch_line(
                task="t", role="r", profile="p", attempt=1, pid=1,
                prompt_relpath="docs/p.md", prompt_sha="a" * 40, ts=bad_ts,
            )
        except ValueError:
            pass
        else:
            raise AssertionError(f"ts={bad_ts} must be refused")


def test_every_referenced_prompt_resolves_in_this_repo() -> None:
    """End-to-end traceability: every YAML-referenced prompt has a git sha."""
    from ruamel.yaml import YAML

    mapping = YAML(typ="safe", pure=True).load(MAPPING.read_text(encoding="utf-8"))
    for role, row in mapping["roles"].items():
        rel = str(row["prompt_file"])
        sha = SEAM.prompt_version_ref(ROOT, rel)
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"{role}: {rel} has no committed sha"
