"""The changed-test combiner: honest filters, a hard cap, and a lane budget
that exemptions cannot mask.

`scripts/ci/changed_tests_select.py` closes the fast gate's blind spot for
added/changed test files (the committed lane is a fixed list). These guards
cover the ways that mechanism could rot into passing vacuously: a filter
that admits non-tests or deleted files, a cap that silently truncates
instead of falling back, a missing-base repo that loses the note, and —
the load-bearing one — a lane overspend hidden behind the changed-test
budget exemption. The git plumbing itself is exercised against a real
throwaway repo, because a wrong git invocation here fails as an empty
list, which no unit of pure logic can see.
"""
import json
import os
import subprocess
from pathlib import Path

from scripts.ci import changed_tests_select as cts


def _exists(*paths: str):
    present = set(paths)
    return lambda p: p in present


def test_only_runnable_repo_relative_test_files_are_admitted():
    paths = [
        "tests/a_test.py",
        "tests/sub/b_test.py",
        "scripts/not_in_tests.py",
        "tests/data.json",
        "/var/tmp/evil_test.py",
        "C:\\Users\\runner\\evil_test.py",
        "../outside/tests/slip_test.py",
        "tests/gone_test.py",
        "",
        "   ",
    ]
    admitted = cts.select_changed(paths, _exists("tests/a_test.py",
                                                 "tests/sub/b_test.py",
                                                 "tests/gone_test.py"))
    # gone_test.py exists here: deletions are dropped by the exists() check
    # inside changed_test_paths wiring, which a test below proves end-to-end.
    assert admitted == ["tests/a_test.py", "tests/gone_test.py", "tests/sub/b_test.py"]


def test_selection_is_sorted_and_deduplicated():
    admitted = cts.select_changed(["tests/z_test.py", "tests/a_test.py", "tests/z_test.py"],
                                  _exists("tests/z_test.py", "tests/a_test.py"))
    assert admitted == ["tests/a_test.py", "tests/z_test.py"]


def test_lane_overlap_is_not_beyond_and_cap_counts_only_additions():
    lane = [f"tests/in_lane{i:02d}_test.py" for i in range(3)]
    changed = sorted(lane + [f"tests/new{i:02d}_test.py" for i in range(20)])
    taken, beyond, note = cts.pick_additions(lane, changed, max_changed=20)
    assert beyond == 20 and note is None and len(taken) == 20
    # One addition more: fall back to lane-only, note present, nothing taken
    # — silently truncating to 20 would pretend coverage that was not run.
    taken2, beyond2, note2 = cts.pick_additions(lane, changed + ["tests/new20_test.py"],
                                                max_changed=20)
    assert taken2 == [] and beyond2 == 21
    assert note2 and "exceed the cap of 20" in note2
    # A PR whose every changed test is already in the lane adds nothing.
    taken3, beyond3, note3 = cts.pick_additions(lane, list(lane), max_changed=20)
    assert (taken3, beyond3, note3) == ([], 0, None)


# --------------------------------------------------------------------------
# main() end-to-end over a real throwaway git repo: the plumbing guard.
# --------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    subprocess.run(["git", "-c", "user.name=guard", "-c", "user.email=guard@t",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
                    *args], cwd=repo, check=True, stdout=subprocess.DEVNULL, env=env)


def _repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Repo on `main` (no origin): one lane test, one doomed test, fixtures."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts" / "ci").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "tests" / "one_test.py").write_text("", encoding="utf-8")
    # Distinct content is load-bearing, not decoration. With two EMPTY
    # files git rename-detection pairs the deletion with the added
    # new_test.py as R100, so `git diff --name-only` never lists
    # gone_test.py at all and the deletion assertion below passes
    # vacuously — with or without the exists() filter. Keep this content
    # unlike new_test.py's, and the plumbing test keeps its tripwire.
    (repo / "tests" / "gone_test.py").write_text("# doomed distinct content\nx = 1\n",
                                                 encoding="utf-8")
    lane = repo / "scripts" / "ci" / "lane.txt"
    lane.write_text("tests/one_test.py\n", encoding="utf-8")
    (repo / "scripts" / "ci" / "snap.json").write_text(
        json.dumps({"tests/one_test.py": 1.0}), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, lane, repo / "scripts" / "ci" / "snap.json"


def _run(repo: Path, lane: Path, snap: Path, out: Path, *extra: str) -> tuple[int, str]:
    """Run main() and return (rc, stdout) — stdout is captured here, so tests
    must not readouterr() (redirect_stdout starves the pytest capture)."""
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cts.main(["--repo", str(repo), "--lane", str(lane), "--snapshot", str(snap),
                       "--base-ref", "main", "--out", str(out), *extra])
    return rc, buf.getvalue()


def test_changed_tests_reach_the_combined_list_and_deletions_do_not(tmp_path):
    repo, lane, snap = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    # Must stay byte-unlike gone_test.py: see the rename-detection note in
    # _repo(). Equal content would R100-pair them and hide the deletion.
    (repo / "tests" / "new_test.py").write_text("# brand new file entirely\ny = 2\n",
                                                encoding="utf-8")
    (repo / "tests" / "notes.md").write_text("", encoding="utf-8")
    (repo / "tests" / "one_test.py").write_text("# touched, already in lane\n",
                                                encoding="utf-8")
    _git(repo, "rm", "-q", "tests/gone_test.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feature")
    out = tmp_path / "combined.txt"
    rc, printed = _run(repo, lane, snap, out)
    assert rc == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    # added file runs; lane file appears exactly once (deduped); the deleted
    # file is gone; the non-test change is not test material.
    assert lines == ["tests/new_test.py", "tests/one_test.py"]
    assert "lane (lane.txt): 1 files, 1.0 worker-s" in printed
    assert "changed tests vs main: 2 changed, 1 beyond the lane" in printed
    assert "  +add  tests/new_test.py" in printed


def test_missing_base_degrades_to_lane_only_with_a_warning(tmp_path):
    repo, lane, snap = _repo(tmp_path)
    out = tmp_path / "combined.txt"
    rc, printed = _run(repo, lane, snap, out, "--base-ref", "no/such-remote-main")
    assert rc == 0
    assert out.read_text(encoding="utf-8") == "tests/one_test.py\n"
    assert "WARNING" in printed


def test_lane_overspend_is_refused_not_masked(tmp_path):
    repo, lane, snap = _repo(tmp_path)
    # 600 s is over fast_lane_select's 520 s allowance: the exemption exists
    # for additions, never for the lane itself.
    snap.write_text(json.dumps({"tests/one_test.py": 600.0}), encoding="utf-8")
    out = tmp_path / "combined.txt"
    rc, printed = _run(repo, lane, snap, out)
    assert rc == 1
    assert "real lane overspend" in printed
    assert not out.exists()


def test_lane_entry_without_a_snapshot_entry_is_refused(tmp_path):
    repo, lane, snap = _repo(tmp_path)
    snap.write_text("{}", encoding="utf-8")
    rc, printed = _run(repo, lane, snap, tmp_path / "combined.txt")
    assert rc == 1
    assert "without a recorded duration" in printed
