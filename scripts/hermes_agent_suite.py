#!/usr/bin/env python3
"""Run each hermes-agent suite in a detached, per-run git worktree.

The caller must be clean and its HEAD must be contained by an origin ref.  The
remote base clones are never checked out or copied over: they supply git and a
shared Python environment, while every test run gets its own worktree.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import signal
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

GOZER_HOST = "claude@100.80.113.114"
VINZ_HOST = "hermes-ops@192.168.1.124"
GOZER_DIR = "/home/claude/hermes-agent-suite"
VINZ_DIR = "/root/hermes-agent-suite"
GOZER_UV = "/home/claude/.local/bin/uv"
VINZ_UV = "/usr/local/bin/uv"
SSH_OPTIONS = (
    "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
)
LOCK_MARKER = ".hermes-suite-uv-lock.sha256"
REMOTE_TMP = "/tmp"  # no-tmp: ok — remote wrappers use the host tmpdir; logs are copied to durable storage


class SuiteError(RuntimeError):
    """A refusal or remote operation failure with an operator-readable message."""


def _termination_exit(signum: int, _frame: object) -> None:
    """Raise SystemExit so the run's finally block stops and removes its worktree."""
    raise SystemExit(128 + signum)


@dataclass(frozen=True)
class HostSpec:
    """Connection and execution details for one suite host."""

    name: str
    base_dir: str
    runs_dir: str
    uv_bin: str
    user: str
    home: str
    path: str
    systemd_scope: str
    ssh: tuple[str, ...] = ()
    destination: str = ""
    root_prefix: tuple[str, ...] = ()

    def command(self, script: str) -> list[str]:
        if not self.ssh:
            return ["bash", "-c", script]
        remote = "bash -c " + shlex.quote(script)
        if self.root_prefix:
            remote = shlex.join(self.root_prefix) + " -- " + remote
        return [*self.ssh, self.destination, remote]

    def capture(self, script: str) -> tuple[int, str]:
        result = subprocess.run(
            self.command(script), text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, check=False, timeout=3600,
        )
        return result.returncode, result.stdout

    def execute(self, script: str, log: TextIO | None = None) -> int:
        process = subprocess.Popen(
            self.command(script), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if log is not None:
                    log.write(line)
                    log.flush()
                print(line, end="", flush=True)
            return process.wait()  # health: allow HX006 -- full suites have no default cap; cleanup stops the unit
        except BaseException:
            if process.poll() is None:
                process.kill()
                process.wait()
            raise


def gozer_host() -> HostSpec:
    return HostSpec(
        name="gozer",
        base_dir=os.environ.get("HERMES_SUITE_GOZER_DIR", GOZER_DIR),
        runs_dir=os.environ.get(
            "HERMES_SUITE_GOZER_RUNS_DIR",
            os.environ.get("HERMES_SUITE_RUNS_DIR", GOZER_DIR + "/runs"),
        ),
        uv_bin=os.environ.get("HERMES_SUITE_GOZER_UV", GOZER_UV),
        user="claude",
        home="/home/claude",
        path="/home/claude/.local/bin:/usr/local/bin:/usr/bin:/bin",
        systemd_scope="--user",
        ssh=("ssh", "-i", os.environ.get("HERMES_SUITE_GOZER_KEY", "/home/claude/.ssh/id_vinzclortho"), *SSH_OPTIONS),
        destination=os.environ.get("HERMES_SUITE_GOZER_HOST", GOZER_HOST),
    )


def vinz_host() -> HostSpec:
    ct = os.environ.get("HERMES_SUITE_CT", "102")
    return HostSpec(
        name="vinzclortho",
        base_dir=os.environ.get("HERMES_SUITE_VINZ_DIR", VINZ_DIR),
        runs_dir=os.environ.get(
            "HERMES_SUITE_VINZ_RUNS_DIR",
            os.environ.get("HERMES_SUITE_RUNS_DIR", VINZ_DIR + "/runs"),
        ),
        uv_bin=os.environ.get("HERMES_SUITE_VINZ_UV", VINZ_UV),
        user="root",
        home="/root",
        path="/usr/local/bin:/usr/bin:/bin",
        systemd_scope="--system",
        ssh=("ssh", "-i", os.environ.get("HERMES_SUITE_VINZ_KEY", "/home/claude/.ssh/id_hermes"), *SSH_OPTIONS),
        destination=os.environ.get("HERMES_SUITE_VINZ_HOST", VINZ_HOST),
        root_prefix=("sudo", "-n", "/usr/sbin/pct", "exec", ct),
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, check=False, timeout=120,
    )


def _git_output(repo: Path, *args: str) -> str:
    result = _git(repo, *args)
    if result.returncode:
        raise SuiteError(f"git {' '.join(args)} failed: {result.stdout.strip()}")
    return result.stdout.strip()


def _fetch_origin(repo: Path) -> subprocess.CompletedProcess[str]:
    """Fetch while other suite users of this common git dir are excluded."""
    import fcntl

    common = Path(_git_output(repo, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = repo / common
    lock_path = common / "hermes-agent-suite.fetch.lock"
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            attempt = 0
            while True:
                result = _git(repo, "fetch", "origin")
                locked = "cannot lock ref" in result.stdout or "unable to update local ref" in result.stdout
                if result.returncode == 0 or not locked or attempt == 4:
                    return result
                attempt += 1
                time.sleep(0.2 * attempt)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def validate_caller(repo: Path, head: str) -> None:
    """Refuse a dirty caller or a commit that no origin ref contains."""
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    if status.returncode:
        raise SuiteError(f"cannot inspect caller worktree: {status.stdout.strip()}")
    if status.stdout.strip():
        raise SuiteError(f"refusing uncommitted changes in {repo}: {status.stdout.strip()}")
    actual = _git_output(repo, "rev-parse", "HEAD")
    if actual != head:
        raise SuiteError(f"caller HEAD changed during validation: {actual} != {head}")
    fetched = _fetch_origin(repo)
    if fetched.returncode:
        raise SuiteError(f"cannot fetch origin: {fetched.stdout.strip()}")
    contained = _git(repo, "for-each-ref", "--contains", head, "refs/remotes/origin")
    if contained.returncode or not contained.stdout.strip():
        raise SuiteError(f"HEAD {head} is not on origin; commit and push the caller branch first")


def worktree_path(host: HostSpec, unit: str) -> str:
    return host.runs_dir.rstrip("/") + "/" + unit


def create_worktree(host: HostSpec, head: str, unit: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise SuiteError(f"invalid head sha: {head}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", unit):
        raise SuiteError(f"invalid unit name: {unit}")
    destination = worktree_path(host, unit)
    script = f"""
set -euo pipefail
cd {shlex.quote(host.base_dir)}
common_dir="$(git rev-parse --git-common-dir)"
case "$common_dir" in
  /*) git_common="$common_dir" ;;
  *) git_common="$PWD/$common_dir" ;;
esac
exec 8>"$git_common/hermes-agent-suite.fetch.lock"
flock 8
fetch_attempt=0
while true; do
  fetch_attempt=$((fetch_attempt + 1))
  if fetch_output="$(git fetch origin 2>&1)"; then
    echo "$fetch_output"
    break
  else
    fetch_rc=$?
    echo "$fetch_output"
    case "$fetch_output" in
      *"cannot lock ref"*)
        if [ "$fetch_attempt" -ge 5 ]; then
          exit "$fetch_rc"
        fi
        sleep 1
        ;;
      *) exit "$fetch_rc" ;;
    esac
  fi
done
mkdir -p {shlex.quote(host.runs_dir)}
git worktree prune
git worktree add --detach {shlex.quote(destination)} {shlex.quote(head)}
actual="$(git -C {shlex.quote(destination)} rev-parse HEAD)"
if [ "$actual" != {shlex.quote(head)} ]; then
  printf 'worktree head mismatch: %s != %s\\n' "$actual" {shlex.quote(head)} >&2
  exit 1
fi
"""
    rc, output = host.capture(script)
    if rc:
        raise SuiteError(f"could not create {destination}: {output.strip()}")
    return destination


def lock_sha256(host: HostSpec, worktree: str) -> str:
    rc, output = host.capture(f"sha256sum {shlex.quote(worktree + '/uv.lock')}")
    if rc:
        raise SuiteError(f"could not hash the run uv.lock: {output.strip()}")
    digest = output.split()[0] if output.split() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SuiteError(f"invalid uv.lock digest: {output.strip()}")
    return digest


def _prefixed(output: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith("SUITE_") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


def ensure_venv(host: HostSpec, worktree: str, lock_sha: str) -> dict[str, str]:
    """Select the shared environment or build/reuse a lock-keyed cache environment."""
    if not re.fullmatch(r"[0-9a-f]{64}", lock_sha):
        raise SuiteError(f"invalid lock digest: {lock_sha}")
    base = shlex.quote(host.base_dir)
    worktree_q = shlex.quote(worktree)
    uv = shlex.quote(host.uv_bin)
    lock = shlex.quote(lock_sha)
    script = f"""
set -euo pipefail
base_dir={base}
worktree={worktree_q}
uv={uv}
lock_sha={lock}
shared="$base_dir/.venv"
cache="$base_dir/.venvs"
shared_marker="$shared/{LOCK_MARKER}"
shared_python="$shared/bin/python"
shared_venv_valid() {{
  [ -x "$shared_python" ] || return 1
  (
    cd "$worktree" || exit 1
    VIRTUAL_ENV="$shared" PATH="$shared/bin:$PATH" "$uv" sync --frozen --check --group dev --group test --extra acp --no-install-project --active >/dev/null 2>&1 || exit 1
    "$shared/bin/pytest" --version >/dev/null 2>&1 || exit 1
    "$shared_python" -c 'import pathlib, pytest, acp, hermes_cli; root = pathlib.Path.cwd().resolve(); module = pathlib.Path(hermes_cli.__file__).resolve(); raise SystemExit(0 if module.is_relative_to(root) else 1)' >/dev/null 2>&1
  )
}}
shared_lock=
if [ -f "$shared_marker" ]; then
  shared_lock="$(cat "$shared_marker")"
fi
if [ "$shared_lock" = "$lock_sha" ] && shared_venv_valid; then
  printf 'SUITE_VENV=%s\\nSUITE_VENV_KIND=shared\\nSUITE_LOCK_SHA256=%s\\nSUITE_UV_BIN=%s\\n' "$shared" "$lock_sha" "$uv"
  exit 0
fi
if [ -z "$shared_lock" ] && [ -x "$shared_python" ]; then
  if git -C "$base_dir" diff --quiet && git -C "$base_dir" diff --cached --quiet; then
    base_lock="$(sha256sum "$base_dir/uv.lock" | awk '{{print $1}}')"
    if [ "$base_lock" = "$lock_sha" ] && shared_venv_valid; then
      printf '%s\\n' "$lock_sha" > "$shared_marker"
      printf 'SUITE_VENV=%s\\nSUITE_VENV_KIND=shared\\nSUITE_LOCK_SHA256=%s\\nSUITE_UV_BIN=%s\\n' "$shared" "$lock_sha" "$uv"
      exit 0
    fi
  fi
fi
mkdir -p "$cache/.locks"
exec 9>"$cache/.locks/$lock_sha.lock"
flock 9
final="$cache/$lock_sha"
if [ -x "$final/bin/python" ] && [ -f "$final/{LOCK_MARKER}" ] && [ "$(cat "$final/{LOCK_MARKER}")" = "$lock_sha" ] && "$final/bin/python" -c 'import pytest, acp' >/dev/null 2>&1; then
  kind=cache-hit
else
  rm -rf "$final"
  if ! (
    cd "${{TMPDIR:-/tmp}}"
    "$uv" venv "$final"
  ); then
    rm -rf "$final"
    exit 1
  fi
  if ! (
    cd "$worktree"
    VIRTUAL_ENV="$final" PATH="$final/bin:$PATH" "$uv" sync --frozen --group dev --group test --extra acp --no-install-project --active
  ); then
    rm -rf "$final"
    exit 1
  fi
  printf '%s\\n' "$lock_sha" > "$final/{LOCK_MARKER}"
  kind=cache-built
fi
printf 'SUITE_VENV=%s\\nSUITE_VENV_KIND=%s\\nSUITE_LOCK_SHA256=%s\\nSUITE_UV_BIN=%s\\n' "$final" "$kind" "$lock_sha" "$uv"
"""
    rc, output = host.capture(script)
    values = _prefixed(output)
    required = {"SUITE_VENV", "SUITE_VENV_KIND", "SUITE_LOCK_SHA256", "SUITE_UV_BIN"}
    if rc or not required.issubset(values):
        raise SuiteError(f"could not prepare the run Python environment (rc={rc}): {output.strip()}")
    return {
        "venv": values["SUITE_VENV"],
        "kind": values["SUITE_VENV_KIND"],
        "lock_sha256": values["SUITE_LOCK_SHA256"],
        "uv_bin": values["SUITE_UV_BIN"],
    }


def cleanup_worktree(host: HostSpec, worktree: str, unit: str | None = None) -> dict[str, int | bool | str]:
    """Stop the run unit, then remove its worktree and prune the registration."""
    stop = ""
    if unit is not None:
        stop = f"""
systemctl {host.systemd_scope} stop {shlex.quote(unit)}
stop_rc=$?
"""
    script = f"""
set +e
cd {shlex.quote(host.base_dir)} || exit 1
stop_rc=0
{stop}
remove_rc=0
prune_rc=0
if [ -e {shlex.quote(worktree)} ]; then
  git worktree remove --force {shlex.quote(worktree)}
  remove_rc=$?
fi
git worktree prune
prune_rc=$?
if [ -e {shlex.quote(worktree)} ]; then removed=0; else removed=1; fi
printf 'stop_rc=%s\\nremove_rc=%s\\nprune_rc=%s\\nremoved=%s\\n' "$stop_rc" "$remove_rc" "$prune_rc" "$removed"
"""
    rc, output = host.capture(script)
    values = _prefixed(
        output.replace("stop_rc=", "SUITE_STOP_RC=")
        .replace("remove_rc=", "SUITE_REMOVE_RC=")
        .replace("prune_rc=", "SUITE_PRUNE_RC=")
        .replace("removed=", "SUITE_REMOVED=")
    )
    if rc or "SUITE_REMOVED" not in values:
        return {"removed": False, "stop_rc": rc, "remove_rc": rc, "prune_rc": rc, "error": output.strip()}
    return {
        "removed": values["SUITE_REMOVED"] == "1",
        "stop_rc": int(values.get("SUITE_STOP_RC", rc)),
        "remove_rc": int(values.get("SUITE_REMOVE_RC", rc)),
        "prune_rc": int(values.get("SUITE_PRUNE_RC", rc)),
    }


def remote_paths(unit: str) -> tuple[str, str, str]:
    return (
        f"{REMOTE_TMP}/hermes-suite-{unit}.log",
        f"{REMOTE_TMP}/hermes-suite-{unit}.rc",
        f"{REMOTE_TMP}/hermes-suite-{unit}.sh",
    )


def run_suite(
    host: HostSpec, worktree: str, venv: str, head: str, unit: str, workers: int,
    quota: str, memory: str, arguments: list[str], extra_env: list[str],
    log: TextIO | None = None,
) -> int:
    """Run the canonical runner under the host's explicit resource limits."""
    remote_log, remote_rc, remote_script = remote_paths(unit)
    header = f"host={host.name} head={head} unit={unit} worktree={worktree} venv={venv}"
    rc, output = host.capture(f"printf '%s\\n' {shlex.quote(header)} > {shlex.quote(remote_log)}")
    if rc:
        raise SuiteError(f"could not write the remote log header: {output.strip()}")
    service_script = f"""set +e
cleanup() {{
  saved=$?
  trap - EXIT
  cd {shlex.quote(host.base_dir)} || exit "$saved"
  remove_rc=0
  prune_rc=0
  if [ -e {shlex.quote(worktree)} ]; then
    git worktree remove --force {shlex.quote(worktree)} >/dev/null 2>&1
    remove_rc=$?
  fi
  git worktree prune >/dev/null 2>&1
  prune_rc=$?
  if [ -e {shlex.quote(worktree)} ]; then removed=0; else removed=1; fi
  printf 'remote_cleanup remove_rc=%s prune_rc=%s removed=%s\\n' "$remove_rc" "$prune_rc" "$removed" >> {shlex.quote(remote_log)}
  exit "$saved"
}}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
cd {shlex.quote(worktree)} || exit 2
{shlex.join([worktree + '/scripts/run_tests.sh', *arguments])} 2>&1 | tee -a {shlex.quote(remote_log)}
rc=${{PIPESTATUS[0]}}
printf '%s\\n' "$rc" > {shlex.quote(remote_rc)}
exit "$rc"
"""
    encoded = base64.b64encode(service_script.encode()).decode()
    write_script = f"printf '%s' {shlex.quote(encoded)} | base64 -d > {shlex.quote(remote_script)}"
    rc, output = host.capture(write_script)
    if rc:
        raise SuiteError(f"could not stage the remote wrapper: {output.strip()}")
    command = [
        "systemd-run", host.systemd_scope, "--unit=" + unit,
        "--property=MemoryMax=" + memory, "--property=CPUQuota=" + quota,
        "--same-dir", "--wait", "--pipe", "/usr/bin/env",
        "HOME=" + host.home, "PATH=" + host.path, "USER=" + host.user,
        "LOGNAME=" + host.user, "SHELL=/bin/bash",
        "HERMES_PYTHON=" + venv + "/bin/python", "HERMES_TEST_WORKERS=" + str(workers),
        *extra_env, "/bin/bash", remote_script,
    ]
    remote = "cd " + shlex.quote(worktree) + " && " + shlex.join(command)
    service_rc = host.execute(remote, log)
    marker_rc, marker_output = host.capture(f"cat {shlex.quote(remote_rc)}")
    if marker_rc:
        print(f"hermes-agent-suite: remote completion marker missing: {remote_rc}", file=sys.stderr)
        return 2
    try:
        runner_rc = int(marker_output.strip())
    except ValueError:
        print(f"hermes-agent-suite: invalid remote completion marker: {marker_output.strip()!r}", file=sys.stderr)
        return 2
    return service_rc if service_rc else runner_rc


def gozer_capacity(host: HostSpec) -> tuple[bool, str, str]:
    script = (
        "printf '%s %s %s %s\\n' \"$(nproc)\" "
        "\"$(free -m | awk '/^Mem:/ {print $7}')\" "
        "\"$(df -m --output=avail / | tail -1 | tr -d ' ')\" "
        "\"$(cut -d' ' -f1 /proc/loadavg)\""
    )
    rc, output = host.capture(script)
    if rc:
        return False, f"gozer-unreachable rc={rc}: {output.strip()}", output
    fields = output.strip().split()
    if len(fields) != 4:
        return False, f"gozer-capacity-parse: {output.strip()}", output
    cpus, memory_mb, disk_mb = int(fields[0]), int(fields[1]), int(fields[2])
    load = float(fields[3])
    required_cpus = int(os.environ.get("HERMES_SUITE_MIN_CPUS", "8"))
    minimum_memory = int(os.environ.get("HERMES_SUITE_MIN_FREE_MB", "32768"))
    minimum_disk = int(os.environ.get("HERMES_SUITE_MIN_DISK_MB", "20480"))
    maximum_load = float(os.environ.get("HERMES_SUITE_MAX_LOAD", "24"))
    okay = cpus >= required_cpus and memory_mb >= minimum_memory and disk_mb >= minimum_disk and load <= maximum_load
    reason = (
        f"gozer capacity cpus={cpus} required>={required_cpus}; "
        f"mem_avail_mb={memory_mb} required>={minimum_memory}; "
        f"disk_avail_mb={disk_mb} required>={minimum_disk}; load1={load} maximum<={maximum_load}"
    )
    return okay, ("none" if okay else reason), output


def host_readback(host: HostSpec) -> str:
    rc, output = host.capture("hostname; nproc; free -h; df -h /; uptime")
    return output if rc == 0 else f"readback failed rc={rc}: {output}"


def requested_workers(arguments: list[str], default: int) -> int:
    workers = default
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ("-j", "--jobs") and index + 1 < len(arguments):
            workers = int(arguments[index + 1])
            index += 2
            continue
        if argument.startswith("--jobs="):
            workers = int(argument.split("=", 1)[1])
        elif re.fullmatch(r"-j\d+", argument):
            workers = int(argument[2:])
        index += 1
    if workers < 1:
        raise ValueError("worker count must be positive")
    return workers


def write_ledger(path: Path, record: dict) -> None:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def fetch_remote_log(host: HostSpec, remote_log: str, destination: Path) -> bool:
    rc, output = host.capture(f"cat {shlex.quote(remote_log)}")
    if rc:
        return False
    destination.write_text(output, encoding="utf-8")
    return True


def main() -> int:
    arguments = sys.argv[1:]
    try:
        repo = Path(os.environ.get("HERMES_SUITE_REPO") or _git_output(
            Path.cwd(), "rev-parse", "--show-toplevel"
        )).resolve()
        head = _git_output(repo, "rev-parse", "HEAD")
        validate_caller(repo, head)
    except (OSError, SuiteError, subprocess.SubprocessError) as error:
        print(f"hermes-agent-suite: {error}", file=sys.stderr)
        return 2

    host_mode = os.environ.get("HERMES_SUITE_HOST", "auto")
    fallback_reason = "none"
    capacity_readback = ""
    if host_mode == "vinzclortho":
        host = vinz_host()
        fallback_reason = "explicit-host-request"
    elif host_mode == "gozer":
        host = gozer_host()
    elif host_mode == "auto":
        forced = os.environ.get("HERMES_SUITE_FORCE_FALLBACK")
        if forced:
            host = vinz_host()
            fallback_reason = "forced-fallback-test:" + forced
        else:
            okay, fallback_reason, capacity_readback = gozer_capacity(gozer_host())
            host = gozer_host() if okay else vinz_host()
    else:
        print(f"hermes-agent-suite: invalid HERMES_SUITE_HOST={host_mode}", file=sys.stderr)
        return 2

    try:
        workers = requested_workers(arguments, int(os.environ.get(
            "HERMES_TEST_WORKERS", "4" if host.name == "gozer" else "2"
        )))
    except ValueError as error:
        print(f"hermes-agent-suite: {error}", file=sys.stderr)
        return 2
    quota = os.environ.get("HERMES_SUITE_CPU_QUOTA", "400%" if host.name == "gozer" else "200%")
    memory = os.environ.get("HERMES_SUITE_MEMORY_MAX", "16G" if host.name == "gozer" else "6G")
    unit = "hermes-suite-" + dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + str(os.getpid()) + "-" + uuid.uuid4().hex[:6]
    log_dir = Path(os.environ.get("HERMES_SUITE_LOG_DIR", str(Path.home() / ".hermes" / "test-suite-logs")))
    ledger_path = Path(os.environ.get("HERMES_SUITE_LEDGER", str(Path.home() / ".hermes" / "test-suite-runs.jsonl")))
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / (unit + ".log")
    started = dt.datetime.now(dt.UTC)
    start_monotonic = time.monotonic()
    worktree = worktree_path(host, unit)
    venv_info: dict[str, str] = {}
    cleanup: dict[str, int | bool | str] = {}
    rc = 2
    with log_path.open("w", encoding="utf-8") as log:
        log.write(f"host={host.name} fallback_reason={fallback_reason} head={head} unit={unit}\n")
        if capacity_readback:
            log.write("gozer capacity readback: " + capacity_readback.strip() + "\n")
        log.write("host readback:\n" + host_readback(host).rstrip() + "\n")
        log.flush()
        try:
            create_worktree(host, head, unit)
            lock_sha = lock_sha256(host, worktree)
            venv_info = ensure_venv(host, worktree, lock_sha)
            log.write(
                f"worktree={worktree} head_sha={head} lock_sha256={lock_sha} "
                f"venv={venv_info['venv']} venv_kind={venv_info['kind']}\n"
            )
            log.flush()
            extra_env = []
            for name in (
                "HERMES_TEST_FILE_RETRIES", "HERMES_TEST_FILE_TIMEOUT", "HERMES_TEST_SCRATCH_ROOT",
                "HERMES_TEST_SCRATCH_POLICY", "HERMES_TEST_SCRATCH_MIN_FREE_MB",
            ):
                if os.environ.get(name):
                    extra_env.append(name + "=" + os.environ[name])
            rc = run_suite(
                host, worktree, venv_info["venv"], head, unit, workers, quota, memory,
                arguments, extra_env, log=log,
            )
        except SystemExit as error:
            rc = error.code if isinstance(error.code, int) else 2
            raise
        except (OSError, SuiteError, subprocess.SubprocessError, ValueError) as error:
            print(f"hermes-agent-suite: {error}", file=sys.stderr)
            log.write(f"wrapper error: {error}\n")
            rc = 2
        finally:
            cleanup = cleanup_worktree(host, worktree, unit=unit)
            log.write(f"cleanup={cleanup}\n")
            if not cleanup.get("removed") and rc == 0:
                rc = 2
            remote_log, _, _ = remote_paths(unit)
            remote_copy = log_dir / (unit + ".remote.log")
            if fetch_remote_log(host, remote_log, remote_copy):
                log.write(f"remote_log_copy={remote_copy}\n")
            finished = dt.datetime.now(dt.UTC)
            record = {
                "host": host.name,
                "fallback_reason": fallback_reason,
                "result": "pass" if rc == 0 else "fail",
                "exit_code": rc,
                "wall_seconds": round(time.monotonic() - start_monotonic, 3),
                "started_utc": started.isoformat(),
                "finished_utc": finished.isoformat(),
                "head_sha": head,
                "workers": workers,
                "cpu_quota": quota,
                "memory_max": memory,
                "unit": unit,
                "log_path": str(log_path),
                "remote_log_path": remote_log,
                "remote_log_copy": str(remote_copy) if remote_copy.exists() else None,
                "arguments": arguments,
                "worktree_path": worktree,
                "worktree_removed": cleanup.get("removed"),
                "venv_path": venv_info.get("venv"),
                "venv_kind": venv_info.get("kind"),
                "lock_sha256": venv_info.get("lock_sha256"),
                "uv_bin": venv_info.get("uv_bin"),
            }
            write_ledger(ledger_path, record)
            print(f"SUITE_LEDGER={ledger_path}")
            print(f"SUITE_RESULT host={host.name} fallback_reason={fallback_reason} result={record['result']} wall_seconds={record['wall_seconds']}")
    return rc


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _termination_exit)
    signal.signal(signal.SIGINT, _termination_exit)
    raise SystemExit(main())
