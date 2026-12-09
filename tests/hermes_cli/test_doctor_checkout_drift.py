"""Doctor's live-checkout drift report (R3, card t_5f8a6102).

Report-only posture (same shape as ``_check_channel_record_hygiene``): doctor
names the drift — behind/ahead vs the upstream tracking ref, nested ``.git``
repositories inside the worktree, and large untracked entries — and never
deletes, fetches, or mutates anything. The key is the CLASS (nested repo,
size), never a specific directory name: measured live drift changed instances
within days while the class persisted.

The fixture builds throwaway git repos under tmp_path with a local bare
``origin``; nothing here touches the live checkout.
"""

import subprocess

import pytest

from hermes_cli import doctor_config
from hermes_cli.doctor_config import _check_checkout_drift, _checkout_drift_lines


def _git(cwd, *args):
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8-sig",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    """A checkout branch ``main`` tracking a local bare origin, clean and even."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    work = tmp_path / "checkout"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "Test")
    (work / "f.txt").write_text("base\n")
    (work / ".gitignore").write_text("ignored/\n")
    (tmp_path / "checkout" / "ignored").mkdir()
    (tmp_path / "checkout" / "ignored" / "big.bin").write_bytes(b"x" * 5000)
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-u", "origin", "main")
    return work


def _push_upstream_commit(checkout, tmp_path):
    """Land one commit on origin/main via a second clone (checkout stays behind)."""
    pusher = tmp_path / "pusher"
    _git(tmp_path, "clone", str(tmp_path / "origin.git"), str(pusher))
    # Hermetic to host git identity: the pusher clone must not read ~/.gitconfig.
    _git(pusher, "config", "user.email", "t@example.invalid")
    _git(pusher, "config", "user.name", "Test")
    (pusher / "g.txt").write_text("upstream\n")
    _git(pusher, "add", ".")
    _git(pusher, "commit", "-m", "upstream work")
    _git(pusher, "push", "origin", "main")


def test_not_a_git_repo_is_silent(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _checkout_drift_lines(plain) == []


def test_clean_and_even_reports_nothing(checkout):
    assert _checkout_drift_lines(checkout) == []


def test_behind_upstream_is_reported(checkout, tmp_path):
    _push_upstream_commit(checkout, tmp_path)
    # Doctor does not fetch: behind/ahead is measured against the LAST FETCHED
    # remote-tracking ref, so the test advances that ref the way any fetch would.
    _git(checkout, "fetch", "origin")
    lines = _checkout_drift_lines(checkout)
    assert any("1 commit(s) behind origin/main" in line for line in lines), lines


def test_ahead_of_upstream_is_reported(checkout):
    (checkout / "local.txt").write_text("unpublished\n")
    _git(checkout, "add", "local.txt")
    _git(checkout, "commit", "-m", "local only")
    lines = _checkout_drift_lines(checkout)
    assert any("1 commit(s) ahead of origin/main" in line for line in lines), lines


def test_detached_head_skips_ahead_behind(tmp_path, checkout):
    sha = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "--detach", sha)
    lines = _checkout_drift_lines(checkout)
    assert not any("commit(s)" in line for line in lines), lines


def test_no_upstream_tracking_ref_is_reported(tmp_path):
    lone = tmp_path / "lone"
    lone.mkdir()
    _git(lone, "init", "-b", "main")
    _git(lone, "config", "user.email", "t@example.invalid")
    _git(lone, "config", "user.name", "Test")
    (lone / "a.txt").write_text("x\n")
    _git(lone, "add", ".")
    _git(lone, "commit", "-m", "c")
    lines = _checkout_drift_lines(lone)
    assert any("tracks no upstream" in line for line in lines), lines


def test_nested_repo_is_reported_by_class_not_name(checkout):
    nested = checkout / "vt-cceda7b89db9"
    (nested / ".git").mkdir(parents=True)
    (nested / "README.md").write_text("stray clone\n")
    lines = _checkout_drift_lines(checkout)
    assert any(
        "nested git repository" in line and "vt-cceda7b89db9" in line for line in lines
    ), lines


def test_nested_worktree_gitdir_pointer_file_is_reported(checkout):
    # A git WORKTREE's .git is a `gitdir:` pointer FILE, not a directory —
    # the exact shape of the nested worktrees under the live checkout. It
    # must fire the nested-repo line even far below the size threshold.
    nested = checkout / "vt-worktree"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: /x/.git/worktrees/vt-worktree\n")
    (nested / "small.txt").write_text("a few bytes\n")
    lines = _checkout_drift_lines(checkout)  # default 100 MB threshold
    assert any(
        "nested git repository" in line and "vt-worktree" in line for line in lines
    ), lines
    assert not any("large untracked entry" in line for line in lines), lines


def test_deeply_nested_repo_inside_untracked_dir_is_reported(checkout):
    deep = checkout / "scratch" / "experiments" / "probe"
    (deep / ".git").mkdir(parents=True)
    lines = _checkout_drift_lines(checkout)
    assert any("nested git repository" in line and "probe" in line for line in lines), (
        lines
    )


def test_large_untracked_entries_reported_at_threshold(checkout):
    (checkout / "dump.bin").write_bytes(b"z" * 4096)
    big_dir = checkout / "model-cache"
    big_dir.mkdir()
    (big_dir / "w.bin").write_bytes(b"z" * 4096)
    lines = _checkout_drift_lines(checkout, size_threshold_mb=0.002)  # ~2 KB
    names = " | ".join(lines)
    assert "dump.bin" in names
    assert "model-cache" in names


def test_small_and_ignored_entries_stay_quiet(checkout):
    assert _checkout_drift_lines(checkout, size_threshold_mb=0.002) == []
    # The fixture's ignored/big.bin is 5 KB — only ignored entries stay silent.
    assert _checkout_drift_lines(checkout, size_threshold_mb=0.001) == []


def test_nested_repo_also_flagged_large_reports_both(checkout):
    nested = checkout / "vt-fat"
    (nested / ".git").mkdir(parents=True)
    (nested / "data.bin").write_bytes(b"z" * 4096)
    lines = _checkout_drift_lines(checkout, size_threshold_mb=0.002)
    assert any("nested git repository" in line for line in lines)
    assert any("large untracked entry" in line and "vt-fat" in line for line in lines)


def test_symlinked_dirs_are_not_walked(checkout):
    outside = checkout.parent / "outside-target"
    outside.mkdir()
    (outside / ".git").mkdir()
    (checkout / "link").symlink_to(outside, target_is_directory=True)
    assert _checkout_drift_lines(checkout) == []


def test_wrapper_reports_manual_issues_and_warns(checkout, monkeypatch, capsys):
    monkeypatch.setattr(doctor_config, "_checkout_drift_probe", lambda: checkout)
    finding = _check_checkout_drift(False)
    assert finding.issues == []
    assert finding.fixed == 0
    out = capsys.readouterr().out
    assert "tracks no upstream" not in out  # even with origin, nothing else fires
    assert finding.manual_issues == []


def test_wrapper_routes_drift_into_manual_issues(checkout, monkeypatch, capsys):
    (checkout / "vt-x").mkdir()
    (checkout / "vt-x" / ".git").mkdir()
    monkeypatch.setattr(doctor_config, "_checkout_drift_probe", lambda: checkout)
    finding = _check_checkout_drift(False)
    assert any("nested git repository" in issue for issue in finding.manual_issues)
    assert any("nested git repository" in out for out in [capsys.readouterr().out])


def test_wrapper_unreadable_scan_degrades_to_a_warning(tmp_path, monkeypatch, capsys):
    def raising_lines(checkout, **kwargs):
        raise OSError("git vanished")

    monkeypatch.setattr(doctor_config, "_checkout_drift_probe", lambda: tmp_path)
    monkeypatch.setattr(doctor_config, "_checkout_drift_lines", raising_lines)
    finding = _check_checkout_drift(False)
    out = capsys.readouterr().out
    assert "Checkout drift scan unreadable" in out
    assert finding.manual_issues == []


def test_registered_in_doctor_checks():
    from hermes_cli.doctor import DOCTOR_CHECKS

    assert _check_checkout_drift in [check for _title, check in DOCTOR_CHECKS]
