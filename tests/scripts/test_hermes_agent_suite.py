"""Behaviour contracts for the per-run hermes-agent suite worktrees."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from scripts import hermes_agent_suite as suite


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Suite Test")
    _git(repo, "config", "user.email", "suite@example.invalid")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run_tests.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "fetch", "-q", "origin")
    return repo, remote, _git(repo, "rev-parse", "HEAD")


def _commit(repo: Path, name: str, content: str, *, push: bool = False) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"change {name}")
    head = _git(repo, "rev-parse", "HEAD")
    if push:
        _git(repo, "push", "-q", "origin", "HEAD:main")
        _git(repo, "fetch", "-q", "origin")
    return head


def _local_host(repo: Path, runs_dir: Path, uv_bin: str = "/bin/false") -> suite.HostSpec:
    return suite.HostSpec(
        name="local",
        base_dir=str(repo),
        runs_dir=str(runs_dir),
        uv_bin=uv_bin,
        user="test",
        home=str(repo.parent),
        path="/usr/local/bin:/usr/bin:/bin",
        systemd_scope="--user",
    )


def _lock_sha(worktree: Path) -> str:
    return hashlib.sha256((worktree / "uv.lock").read_bytes()).hexdigest()


def _fake_python(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)


def test_dirty_caller_is_refused_before_a_run(tmp_path):
    repo, _, head = _make_repo(tmp_path)
    (repo / "uncommitted.txt").write_text("not committed\n", encoding="utf-8")

    with pytest.raises(suite.SuiteError, match="uncommitted changes"):
        suite.validate_caller(repo, head)


def test_head_must_be_contained_by_an_origin_ref(tmp_path):
    repo, _, pushed_head = _make_repo(tmp_path)
    suite.validate_caller(repo, pushed_head)
    unpushed_head = _commit(repo, "local-only.txt", "not pushed\n")

    with pytest.raises(suite.SuiteError, match="not on origin"):
        suite.validate_caller(repo, unpushed_head)


def test_each_worktree_is_created_at_the_requested_head_and_removed(tmp_path):
    repo, _, head = _make_repo(tmp_path)
    host = _local_host(repo, tmp_path / "runs")
    worktree = Path(suite.create_worktree(host, head, "unit-one"))
    try:
        assert _git(worktree, "rev-parse", "HEAD") == head
        assert str(worktree) in _git(repo, "worktree", "list", "--porcelain")
    finally:
        result = suite.cleanup_worktree(host, str(worktree))
    assert result["removed"] is True
    assert not worktree.exists()
    assert str(worktree) not in _git(repo, "worktree", "list", "--porcelain")


def test_shared_venv_is_used_only_when_its_lock_marker_matches(tmp_path):
    repo, _, head = _make_repo(tmp_path)
    host = _local_host(repo, tmp_path / "runs")
    worktree = Path(suite.create_worktree(host, head, "shared-unit"))
    shared = repo / ".venv"
    _fake_python(shared / "bin" / "python")
    lock_sha = _lock_sha(worktree)
    (shared / ".hermes-suite-uv-lock.sha256").write_text(lock_sha + "\n", encoding="utf-8")
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] == str(shared)
        assert result["kind"] == "shared"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_same_lock_reuses_one_cache_venv_across_worktrees(tmp_path, monkeypatch):
    repo, _, _ = _make_repo(tmp_path)
    first_head = _commit(repo, "first.txt", "first\n", push=True)
    second_head = _commit(repo, "second.txt", "second\n", push=True)
    host = _local_host(repo, tmp_path / "runs")
    fake_uv = tmp_path / "fake-uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = venv ]; then\n"
        "  for target do :; done\n"
        "  mkdir -p \"$target/bin\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$target/bin/python\"\n"
        "  chmod +x \"$target/bin/python\"\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    host = _local_host(repo, tmp_path / "runs", str(fake_uv))
    monkeypatch.setenv("UV_LOG", str(tmp_path / "uv-calls.log"))
    first = Path(suite.create_worktree(host, first_head, "cache-one"))
    second = Path(suite.create_worktree(host, second_head, "cache-two"))
    try:
        lock_sha = _lock_sha(first)
        assert _lock_sha(second) == lock_sha
        one = suite.ensure_venv(host, str(first), lock_sha)
        two = suite.ensure_venv(host, str(second), lock_sha)
        assert one["venv"] == two["venv"]
        assert one["kind"] == "cache-built"
        assert two["kind"] == "cache-hit"
        calls = Path(os.environ["UV_LOG"]).read_text(encoding="utf-8").splitlines()
        assert sum(line.startswith("venv ") for line in calls) == 1
        assert sum(line.startswith("sync ") for line in calls) == 1
    finally:
        suite.cleanup_worktree(host, str(first))
        suite.cleanup_worktree(host, str(second))


def test_host_command_shapes_cover_gozer_and_vinzclortho():
    gozer = suite.gozer_host()
    vinz = suite.vinz_host()

    assert gozer.base_dir == "/home/claude/hermes-agent-suite"
    assert vinz.base_dir == "/root/hermes-agent-suite"
    assert gozer.systemd_scope == "--user"
    assert vinz.systemd_scope == "--system"
    assert "claude@100.80.113.114" in gozer.command("true")
    assert "hermes-ops@192.168.1.124" in vinz.command("true")
    assert "sudo -n /usr/sbin/pct exec 102" in vinz.command("true")[-1]


def test_changed_lock_builds_a_different_cache_venv(tmp_path, monkeypatch):
    repo, _, head = _make_repo(tmp_path)
    fake_uv = tmp_path / "fake-uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$UV_LOG\"\n"
        "if [ \"$1\" = venv ]; then\n"
        "  for target do :; done\n"
        "  mkdir -p \"$target/bin\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$target/bin/python\"\n"
        "  chmod +x \"$target/bin/python\"\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    host = _local_host(repo, tmp_path / "runs", str(fake_uv))
    monkeypatch.setenv("UV_LOG", str(tmp_path / "uv-calls.log"))
    first = Path(suite.create_worktree(host, head, "lock-one"))
    second = None
    try:
        first_info = suite.ensure_venv(host, str(first), _lock_sha(first))
        changed_head = _commit(repo, "uv.lock", "version = 2\n", push=True)
        second = Path(suite.create_worktree(host, changed_head, "lock-two"))
        second_info = suite.ensure_venv(host, str(second), _lock_sha(second))
        assert first_info["venv"] != second_info["venv"]
        calls = Path(os.environ["UV_LOG"]).read_text(encoding="utf-8").splitlines()
        assert sum(line.startswith("venv ") for line in calls) == 2
    finally:
        if second is not None:
            suite.cleanup_worktree(host, str(second))
        suite.cleanup_worktree(host, str(first))
