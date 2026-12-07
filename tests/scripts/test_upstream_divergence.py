# house: t_04714e3c — tests for the divergence ledger guard (they gate the gate)
"""Tests for the divergence ledger: parsing, drift, blast radius, pre-merge verdict.

The acceptance bar from card t_04714e3c: the seeded ledger parses over the real
divergence, the tree and ledger agree (drift clean), a PR over a ledger path without
the annotation is refused, and the pre-merge verdict says NO exactly when the merge
diff carries ledger paths. Git-dependent tests build tiny throwaway repos.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone, UTC
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from hermes_cli import pr_pipeline
from hermes_cli import update_upstream_gate as gate
from hermes_cli import upstream_divergence as ud


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args],
        cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return proc.stdout


@pytest.fixture()
def sandbox(tmp_path: Path) -> Path:
    """A committed repo whose HEAD has a ledger covering `guarded.py`."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / ".upstream").mkdir()
    (tmp_path / ".upstream" / "divergence.yaml").write_text(
        "version: 1\n"
        "entries:\n"
        "  - path: guarded.py\n"
        "    card: t_deadbeef\n"
        "    intent: the house fixed a bug upstream never had\n"
        "    area: probe\n"
        "    date: 2026-12-07\n",
        encoding="utf-8",
    )
    # Marker built at runtime: a literal `# house:` line in this source would be scanned
    # as a real marker by git grep and fail the drift check against the real ledger.
    (tmp_path / "guarded.py").write_text("#" + " house: t_deadbeef — bug fix lives here\nX = 1\n",
                                         encoding="utf-8")
    (tmp_path / "free.py").write_text("Y = 2\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _branch_off_head(repo: Path, name: str, edits: dict[str, str]) -> str:
    """A branch off HEAD carrying `edits` (path -> full new content)."""
    _git(repo, "checkout", "-qb", name)
    for rel, text in edits.items():
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"side changes on {name}")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")
    return sha


# ── the repo's own ledger: seeded, complete, drift-clean ────────────────────────

def test_repo_ledger_parses_and_is_seeded() -> None:
    entries = ud.load_ledger(REPO_ROOT)
    assert entries is not None and len(entries) >= 20, "ledger must cover the real divergence"
    for entry in entries:
        assert entry.path and entry.intent, entry
        assert entry.card.startswith("t_"), entry


def test_repo_ledger_and_markers_agree() -> None:
    entries = ud.load_ledger(REPO_ROOT)
    assert entries is not None
    markers = ud.scan_markers(REPO_ROOT)
    assert ud.drift_problems(entries, markers) == []


def test_repo_blast_radius_prints_intents_for_a_probe_edit() -> None:
    entries = ud.load_ledger(REPO_ROOT)
    assert entries is not None
    hits = ud.intersect(entries, ["hermes_cli/kanban_db_healer.py", "README.md"])
    assert "hermes_cli/kanban_db_healer.py" in hits
    assert "README.md" not in hits
    lines = "\n".join(ud.render_at_risk(hits))
    assert "house intent:" in lines  # the reviewer sees WHAT is at risk, not just paths


# ── parsing edge cases (fail closed on shape) ───────────────────────────────────

def test_parse_rejects_bad_shapes() -> None:
    with pytest.raises(ud.LedgerError, match="version"):
        ud.parse_ledger("version: 2\nentries:\n")
    with pytest.raises(ud.LedgerError, match="missing field"):
        ud.parse_ledger("version: 1\nentries:\n  - path: a.py\n    card: t_deadbeef\n")
    with pytest.raises(ud.LedgerError, match="card id"):
        ud.parse_ledger('version: 1\nentries:\n  - path: a.py\n    card: "nope"\n'
                        "    intent: x\n")
    with pytest.raises(ud.LedgerError, match="duplicate"):
        dup = ("version: 1\nentries:\n  - path: a.py\n    card: t_deadbeef\n    intent: x\n"
               "  - path: a.py\n    card: t_deadbeef\n    intent: y\n")
        ud.parse_ledger(dup)


def test_directory_entries_cover_children() -> None:
    entry = ud.Entry(path="docs/pipeline-prompts/", card="t_deadbeef", intent="x")
    assert entry.covers("docs/pipeline-prompts/decider.md")
    assert not entry.covers("docs/other.md")


def test_drift_flags_both_directions() -> None:
    entry = ud.Entry(path="a.py", card="t_deadbeef", intent="keep")  # marker missing
    other = ud.Entry(path="b.py", card="t_cafebabe", intent="keep")  # marker sits in a.py
    markers = {("a.py", "t_cafebabe"): [3]}  # marker without any ledger entry
    problems = ud.drift_problems([entry, other], markers)
    assert len(problems) == 3
    assert any("no `house: t_deadbeef`" in p for p in problems)
    assert any("no ledger entry" in p for p in problems)


# ── PR escape hatches ────────────────────────────────────────────────────────────

def test_pr_allows_label_annotation_or_sync_branch() -> None:
    assert ud.pr_allows({"labels": [{"name": ud.ANNOTATION}], "body": "", "head": {"ref": "x"}})
    assert ud.pr_allows({"labels": [], "body": "Annotation: upstream-touched", "head": {"ref": "x"}})
    assert ud.pr_allows({"labels": [], "body": "", "head": {"ref": "upstream-sync/2026-12-07"}})
    assert not ud.pr_allows({"labels": [], "body": "nothing here", "head": {"ref": "feature"}})


# ── pre-merge verdict on a real (throwaway) graph ────────────────────────────────

def test_premerge_blocks_ledger_overlap_allows_otherwise(sandbox: Path) -> None:
    dirty = _branch_off_head(sandbox, "side-dirty", {"guarded.py": "X = 2  # upstream rewrite\n"})
    ok, hits, note = ud.premerge_verdict(sandbox, dirty)
    assert not ok and note == "" and "guarded.py" in hits

    clean = _branch_off_head(sandbox, "side-clean", {"free.py": "Y = 3\n"})
    ok, hits, note = ud.premerge_verdict(sandbox, clean)
    assert ok and not hits and note == ""


def test_premerge_inactive_without_ledger_and_fails_closed_on_garbage(tmp_path: Path) -> None:
    ok, _, note = ud.premerge_verdict(tmp_path, "anything")
    assert ok and "inactive" in note

    sandbox_ledger = tmp_path / ".upstream"
    sandbox_ledger.mkdir()
    (sandbox_ledger / "divergence.yaml").write_text("version: 9\n", encoding="utf-8")
    ok, _, note = ud.premerge_verdict(tmp_path, "anything")
    assert not ok and "unreadable" in note


def test_premerge_fails_closed_when_git_cannot_answer(sandbox: Path) -> None:
    ok, _, note = ud.premerge_verdict(sandbox, "no/such/ref")
    assert not ok and "cannot measure" in note


# ── the updater-side gate: reason + sync branch + PR, never a silent merge ───────

class _FakeRun:
    def __init__(self, results: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.results = results or {}

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        key = " ".join(str(a) for a in argv)
        rc = next((code for pat, code in self.results.items() if pat in key), 0)
        return subprocess.CompletedProcess(argv, rc, stdout="https://pr/1\n", stderr="nope\n")


def _blocked_setup(repo: Path) -> str:
    return _branch_off_head(repo, "side-dirty", {"guarded.py": "X = 2  # upstream rewrite\n"})


def test_gate_blocks_and_opens_sync_branch_and_pr(sandbox: Path, monkeypatch,
                                                  capsys) -> None:
    target = _blocked_setup(sandbox)
    monkeypatch.setattr(pr_pipeline, "resolve_repo", lambda **_kw: "elight/hermes-agent")
    run = _FakeRun()
    reason = gate.gate_upstream_move(["git"], sandbox, target, runner=run,
                                     now=datetime(2026, 12, 7, tzinfo=UTC))
    assert reason and "guarded.py" not in reason  # reason counts paths, names print out
    out = capsys.readouterr().out
    assert "guarded.py" in out and "house intent:" in out
    joined = [" ".join(c) for c in run.calls]
    assert any("push" in c and "upstream-sync/2026-12-07" in c for c in joined)
    assert any(c.startswith("gh pr create") and "--repo elight/hermes-agent" in c
               for c in joined)
    assert "## Rollback" in joined[-1]  # sync PRs carry the standing rollback plan too


def test_gate_allows_zero_ledger_merge(sandbox: Path, capsys) -> None:
    clean = _branch_off_head(sandbox, "side-clean", {"free.py": "Y = 3\n"})
    run = _FakeRun()
    reason = gate.gate_upstream_move(["git"], sandbox, clean, runner=run)
    assert reason is None
    assert run.calls == []  # allowed: no push, no gh, no side effects
    assert "zero ledger paths" in capsys.readouterr().out


def test_gate_blocks_when_push_machinery_fails(sandbox: Path) -> None:
    target = _blocked_setup(sandbox)
    run = _FakeRun({"push": 128})
    reason = gate.gate_upstream_move(["git"], sandbox, target, runner=run)
    assert reason  # the merge stays refused even when the PR leg is broken
    assert not any(" ".join(c).startswith("gh pr create") for c in run.calls)
    assert len(run.calls) == 2  # both branch attempts tried, then manual instructions
