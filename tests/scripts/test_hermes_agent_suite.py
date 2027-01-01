"""Behaviour contracts for the per-run hermes-agent suite worktrees."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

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


def _move_origin_branches(repo: Path, head: str, prefix: str, count: int = 20) -> None:
    for index in range(count):
        _git(repo, "commit", "--allow-empty", "-q", "-m", f"{prefix}-{index}")
        branch = f"{prefix}-{index}"
        _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        _git(repo, "update-ref", f"refs/remotes/origin/{branch}", head)
    _git(repo, "reset", "--hard", "-q", head)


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


def _fake_python(path: Path, *, import_rc: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        "case \"${2:-}\" in\n"
        f"  *hermes_cli*) exit {import_rc} ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _fake_uv(path: Path, *, check_rc: int = 0) -> None:
    path.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"${UV_LOG:-/dev/null}\"\n"
        "if [ \"$1\" = sync ]; then\n"
        "  case \" $* \" in\n"
        f"    *\" --check \"*) exit {check_rc} ;;\n"
        "  esac\n"
        "fi\n"
        "if [ \"$1\" = venv ]; then\n"
        "  for target do :; done\n"
        "  mkdir -p \"$target/bin\"\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$target/bin/python\"\n"
        "  printf '#!%s/bin/python\\nexit 0\\n' \"$target\" > \"$target/bin/pytest\"\n"
        "  chmod +x \"$target/bin/python\" \"$target/bin/pytest\"\n"
        "fi\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _fake_console(path: Path, *, rc: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexit {rc}\n", encoding="utf-8")
    path.chmod(0o755)


def _shared_venv_case(
    tmp_path: Path, *, check_rc: int = 0, import_rc: int = 0, console_rc: int = 0, marked: bool = True,
):
    repo, _, head = _make_repo(tmp_path)
    fake_uv = tmp_path / "fake-uv"
    _fake_uv(fake_uv, check_rc=check_rc)
    host = _local_host(repo, tmp_path / "runs", str(fake_uv))
    worktree = Path(suite.create_worktree(host, head, "shared-validation"))
    shared = repo / ".venv"
    _fake_python(shared / "bin" / "python", import_rc=import_rc)
    _fake_console(shared / "bin" / "pytest", rc=console_rc)
    lock_sha = _lock_sha(worktree)
    if marked:
        (shared / suite.LOCK_MARKER).write_text(lock_sha + "\n", encoding="utf-8")
    return repo, host, worktree, shared, lock_sha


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


def test_commit_contained_only_by_another_remote_is_refused(tmp_path):
    repo, _, _ = _make_repo(tmp_path)
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "-q", "--bare", str(upstream)], check=True)
    _git(repo, "remote", "add", "upstream", str(upstream))
    upstream_head = _commit(repo, "upstream-only.txt", "upstream only\n")
    _git(repo, "push", "-q", "upstream", "HEAD:main")
    _git(repo, "fetch", "-q", "upstream")

    with pytest.raises(suite.SuiteError, match="not on origin"):
        suite.validate_caller(repo, upstream_head)


def test_fetch_retries_a_ref_lock_collision(tmp_path, monkeypatch):
    repo, _, head = _make_repo(tmp_path)
    real_git = suite._git
    fetch_calls = 0

    def flaky_git(repo: Path, *args: str):
        nonlocal fetch_calls
        if args == ("fetch", "origin"):
            fetch_calls += 1
            if fetch_calls == 1:
                return subprocess.CompletedProcess(
                    ["git", *args], 1, "cannot lock ref 'refs/remotes/origin/main'",
                )
        return real_git(repo, *args)

    monkeypatch.setattr(suite, "_git", flaky_git)
    monkeypatch.setattr(suite.time, "sleep", lambda _: None)
    suite.validate_caller(repo, head)
    assert fetch_calls == 2


def test_execute_streams_output_without_buffering(monkeypatch):
    class FakeProcess:
        def __init__(self):
            self.stdout = iter(["first line\n", "second line\n"])
            self.returncode = 0

        def communicate(self, timeout):
            raise AssertionError("execute buffered the whole process")

        def wait(self):
            return 0

    monkeypatch.setattr(suite.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    host = _local_host(Path("/tmp"), Path("/tmp/runs"))
    log = io.StringIO()
    assert host.execute("true", log) == 0
    assert log.getvalue() == "first line\nsecond line\n"


def test_termination_handler_exits_with_signal_status():
    with pytest.raises(SystemExit) as error:
        suite._termination_exit(signal.SIGTERM, None)
    assert error.value.code == 128 + signal.SIGTERM


def test_cleanup_stops_unit_before_removing_worktree():
    scripts = []

    def capture(script: str):
        scripts.append(script)
        return 0, "stop_rc=0\nremove_rc=0\nprune_rc=0\nremoved=1\n"

    host = SimpleNamespace(base_dir="/tmp", systemd_scope="--user", capture=capture)
    result = suite.cleanup_worktree(host, "/tmp/run", unit="unit-one")
    script = scripts[0]
    assert result["removed"] is True
    assert script.index("systemctl --user stop unit-one") < script.index("git worktree remove")
    assert "local-cleanup.meta" not in script


def test_remote_exit_trap_removes_worktree_without_local_cleanup(tmp_path, monkeypatch):
    repo, _, head = _make_repo(tmp_path)
    host = _local_host(repo, tmp_path / "runs")
    unit = "remote-trap-" + str(os.getpid())
    worktree = Path(suite.create_worktree(host, head, unit))
    (worktree / "scripts" / "run_tests.sh").chmod(0o755)
    remote_log, remote_rc, remote_script = suite.remote_paths(unit)

    def execute_without_systemd(self, remote, log=None):
        parts = shlex.split(remote)
        script = parts[parts.index("/bin/bash") + 1]
        completed = subprocess.run(
            ["bash", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, check=False,
        )
        if log is not None:
            log.write(completed.stdout)
        return completed.returncode

    monkeypatch.setattr(suite.HostSpec, "execute", execute_without_systemd)
    try:
        rc = suite.run_suite(
            host, str(worktree), str(repo / ".venv"), head, unit, 1, "100%", "1G", [], [],
        )
        assert rc == 0
        assert not worktree.exists()
        assert str(worktree) not in _git(repo, "worktree", "list", "--porcelain")
        assert "remote_cleanup" in Path(remote_log).read_text(encoding="utf-8")
    finally:
        suite.cleanup_worktree(host, str(worktree))
        for path in (remote_log, remote_rc, remote_script):
            Path(path).unlink(missing_ok=True)


def test_main_turns_fetch_timeout_into_refusal(tmp_path, monkeypatch, capsys):
    repo, _, _ = _make_repo(tmp_path)
    monkeypatch.setenv("HERMES_SUITE_REPO", str(repo))

    def timeout(repo: Path, head: str):
        raise subprocess.TimeoutExpired(["git", "fetch", "origin"], 120)

    monkeypatch.setattr(suite, "validate_caller", timeout)
    assert suite.main() == 2
    captured = capsys.readouterr()
    assert "hermes-agent-suite:" in captured.err
    assert "Traceback" not in captured.err


def test_cancelled_run_records_its_signal_exit_code(tmp_path, monkeypatch):
    repo, _, _ = _make_repo(tmp_path)
    ledger = tmp_path / "runs.jsonl"
    monkeypatch.setenv("HERMES_SUITE_REPO", str(repo))
    monkeypatch.setenv("HERMES_SUITE_HOST", "gozer")
    monkeypatch.setenv("HERMES_SUITE_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("HERMES_SUITE_LEDGER", str(ledger))
    monkeypatch.setattr(suite, "validate_caller", lambda *args: None)
    monkeypatch.setattr(suite, "host_readback", lambda host: "test")
    monkeypatch.setattr(suite, "create_worktree", lambda *args: None)
    monkeypatch.setattr(suite, "lock_sha256", lambda *args: "0" * 64)
    monkeypatch.setattr(
        suite, "ensure_venv", lambda *args: {
            "venv": "/tmp/venv", "kind": "cache-hit", "lock_sha256": "0" * 64, "uv_bin": "/bin/false",
        },
    )

    def cancel(*args, **kwargs):
        raise SystemExit(143)

    monkeypatch.setattr(suite, "run_suite", cancel)
    monkeypatch.setattr(suite, "cleanup_worktree", lambda *args, **kwargs: {"removed": True})
    monkeypatch.setattr(suite, "fetch_remote_log", lambda *args: False)
    with pytest.raises(SystemExit) as error:
        suite.main()
    assert error.value.code == 143
    record = json.loads(ledger.read_text(encoding="utf-8"))
    assert record["exit_code"] == 143
    assert record["worktree_removed"] is True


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


def test_concurrent_worktree_creation_survives_origin_ref_updates(tmp_path):
    repo, _, head = _make_repo(tmp_path)
    host = _local_host(repo, tmp_path / "runs")
    failures = []

    for trial in range(10):
        _move_origin_branches(repo, head, f"race-{trial}-", count=3)
        barrier = threading.Barrier(2)

        def create(index: int):
            barrier.wait()
            try:
                return suite.create_worktree(host, head, f"race-unit-{trial}-{index}")
            except suite.SuiteError as error:
                return error

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(create, range(2)))
            failures.extend(
                f"trial {trial}: {result}" for result in results
                if isinstance(result, suite.SuiteError)
            )
        finally:
            for index in range(2):
                suite.cleanup_worktree(host, str(tmp_path / "runs" / f"race-unit-{trial}-{index}"))

    assert not failures, f"{len(failures)} concurrent creations failed: {failures}"


def test_shared_venv_is_used_only_when_its_lock_marker_matches(tmp_path):
    _, host, worktree, shared, lock_sha = _shared_venv_case(tmp_path)
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] == str(shared)
        assert result["kind"] == "shared"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_shared_venv_with_dead_console_script_builds_a_cache_venv(tmp_path):
    _, host, worktree, shared, lock_sha = _shared_venv_case(tmp_path, console_rc=127)
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] != str(shared)
        assert result["kind"] == "cache-built"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_shared_venv_with_outdated_environment_builds_a_cache_venv(tmp_path):
    _, host, worktree, shared, lock_sha = _shared_venv_case(tmp_path, check_rc=1)
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] != str(shared)
        assert result["kind"] == "cache-built"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_shared_venv_with_project_import_outside_worktree_builds_a_cache_venv(tmp_path):
    _, host, worktree, shared, lock_sha = _shared_venv_case(tmp_path, import_rc=1)
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] != str(shared)
        assert result["kind"] == "cache-built"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_unmarked_shared_venv_with_dead_console_script_is_not_adopted(tmp_path):
    _, host, worktree, shared, lock_sha = _shared_venv_case(
        tmp_path, console_rc=127, marked=False,
    )
    try:
        result = suite.ensure_venv(host, str(worktree), lock_sha)
        assert result["venv"] != str(shared)
        assert result["kind"] == "cache-built"
        assert not (shared / suite.LOCK_MARKER).exists()
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_shared_venv_with_a_mismatched_lock_builds_a_cache_venv(tmp_path, monkeypatch):
    repo, _, head = _make_repo(tmp_path)
    fake_uv = tmp_path / "fake-uv"
    _fake_uv(fake_uv)
    host = _local_host(repo, tmp_path / "runs", str(fake_uv))
    monkeypatch.setenv("UV_LOG", str(tmp_path / "uv-calls.log"))
    worktree = Path(suite.create_worktree(host, head, "mismatched-shared"))
    shared = repo / ".venv"
    _fake_python(shared / "bin" / "python")
    (shared / ".hermes-suite-uv-lock.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
    try:
        result = suite.ensure_venv(host, str(worktree), _lock_sha(worktree))
        assert result["venv"] != str(shared)
        assert result["kind"] == "cache-built"
    finally:
        suite.cleanup_worktree(host, str(worktree))


def test_cache_built_environment_has_a_working_console_script(tmp_path, monkeypatch):
    repo, _, head = _make_repo(tmp_path)
    fake_uv = tmp_path / "fake-uv"
    _fake_uv(fake_uv)
    host = _local_host(repo, tmp_path / "runs", str(fake_uv))
    monkeypatch.setenv("UV_LOG", str(tmp_path / "uv-calls.log"))
    worktree = Path(suite.create_worktree(host, head, "console-script"))
    try:
        result = suite.ensure_venv(host, str(worktree), _lock_sha(worktree))
        console_script = Path(result["venv"]) / "bin" / "pytest"
        completed = subprocess.run(
            [str(console_script), "--version"], capture_output=True, text=True, check=False,
        )
        assert completed.returncode == 0, completed.stderr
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
