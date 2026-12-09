"""E2E for the gateway memory guard (card t_fd4b6abb).

Reproduces the outage shape for real, on a live systemd user manager + cgroup v2:
a runaway and a small leak dropped inside a capped transient scope (the stand-in
for the gateway cgroup), the whole cgroup measured, per-PID attribution naming the
runaway, and the guard escalating WARN -> SIGKILL so the runaway dies and the leak
survives. Marked platforms("linux"); skips cleanly where there is no user manager
or no cgroup v2 (dev containers, CI runners).

The whole-cgroup measurement is the point: the guard never inspects the gateway's
own RSS, so a process it knows nothing about is still found and named.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gateway.agent_cache_pressure import read_cgroup_pressure
from gateway.memory_guard import (
    ACTION_KILL,
    ACTION_WARN,
    MemoryGuard,
    act_on_decision,
    read_cgroup_procs,
    resolve_memory_guard_config,
    sample_cgroup_processes,
)

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_BOMB = '''
import os, sys, time
role, chunk_mb, step, max_mb, pidfile = sys.argv[1:6]
chunk = int(chunk_mb) * 1024 * 1024
step = float(step)
cap = int(max_mb) * 1024 * 1024
with open(pidfile, "w") as fh:
    fh.write(str(os.getpid()))
buf = bytearray()
total = 0
while total < cap:
    buf.extend(b"\\x00" * chunk)
    total += chunk
    time.sleep(step)
time.sleep(600)
'''


def _systemd_ready() -> bool:
    if shutil.which("systemd-run") is None or not os.environ.get("XDG_RUNTIME_DIR"):
        return False
    if (_CGROUP_ROOT / "cgroup.controllers").is_file() is False:
        return False
    try:
        rc = subprocess.run(["systemctl", "--user", "is-system-running"],
                            capture_output=True, text=True, timeout=10, check=False).returncode
    except (OSError, subprocess.SubprocessError):
        return False
    # "running" or "degraded" both mean the user manager answers.
    return rc in (0, 1)


pytestmark = [
    pytest.mark.platforms("linux"),
    # The guard genuinely spawns and contains its own scope; the killed PIDs are
    # reparented out of the test subtree, so real signal delivery is required.
    pytest.mark.live_system_guard_bypass,
    pytest.mark.skipif(not _systemd_ready(),
                       reason="needs a live systemd user manager + cgroup v2"),
]


class _Scope:
    """A capped transient scope holding a runaway + a leak; the stand-in for a
    gateway cgroup that has been filled by processes the registry never saw."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.unit = f"hg-guard-e2e-{os.getpid()}-{int(time.time() * 1000)}"
        self.proc: subprocess.Popen | None = None
        self.cgroup_dir: Path | None = None

    def start(self) -> None:
        big = self.tmp_path / "bomb_big.py"
        small = self.tmp_path / "bomb_small.py"
        for p in (big, small):
            p.write_text(_BOMB, encoding="utf-8")
        self.big_pid_file = self.tmp_path / "big.pid"
        self.small_pid_file = self.tmp_path / "small.pid"
        py = sys.executable
        # Runaway: 150 MB/s to a 2 GB cap. Leak: 1 MB/s to 40 MB. The rates are
        # ~150x apart, and because BOTH grow under the SAME memory.high throttle,
        # the big bomb flattens only at ~cap/high = 10x the time it took to
        # CROSS memory.high -- while the test's whole window after crossing is
        # ~3 s. On a loaded box the crossing just gets slower, and the runway
        # scales with it: the blame can never land on the leak for lack of a
        # living grower (an earlier parameter set raced exactly that flake).
        inner = (
            f"{py} {big} big 30 0.2 2000 {self.big_pid_file} & "
            f"{py} {small} small 1 1.0 40 {self.small_pid_file} & "
            "wait"
        )
        # MemorySwapMax=0 (learned in #176): without it a throttled bomb pins the
        # box in reclaim instead of being measurable/killable. MemoryMax stays far
        # above where the test kills, so the KERNEL never wins the kill race
        # against the guard.
        self.proc = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--unit=" + self.unit,
             "--collect", "-p", "MemoryMax=2600M", "-p", "MemoryHigh=200M",
             "-p", "MemorySwapMax=0", "bash", "-c", inner],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def resolve_cgroup(self) -> Path:
        deadline = time.time() + 15
        while time.time() < deadline:
            out = subprocess.run(
                ["systemctl", "--user", "show", "-p", "ControlGroup", "--value",
                 self.unit + ".scope"],
                capture_output=True, text=True, timeout=10, check=False).stdout.strip()
            if out:
                d = _CGROUP_ROOT / out.lstrip("/")
                if (d / "cgroup.procs").is_file():
                    return d
            time.sleep(0.2)
        raise AssertionError("transient scope cgroup never appeared")

    def wait_pids(self) -> tuple[int, int]:
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.big_pid_file.exists() and self.small_pid_file.exists():
                big = int(self.big_pid_file.read_text().strip())
                small = int(self.small_pid_file.read_text().strip())
                if big and small:
                    return big, small
            time.sleep(0.2)
        raise AssertionError("bomb pids never written")

    def cleanup(self) -> None:
        # Kill any surviving member so the scope collects and the box is clean.
        if self.cgroup_dir is not None:
            for pid in read_cgroup_procs(self.cgroup_dir):
                try:
                    os.kill(pid, 9)
                except (ProcessLookupError, PermissionError):
                    pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()


def _guard() -> MemoryGuard:
    cfg = resolve_memory_guard_config({"gateway": {"memory_guard": {
        "enabled": True, "sustain_secs": 5, "cooloff_secs": 5, "high_ratio": 1.0,
        "grow_margin_mb": 0, "kill_enabled": True, "page_enabled": False,
    }}})
    # The gateway is "us"; the bombs are reparented under the scope, not our
    # children, so they are legitimately unprotected.
    return MemoryGuard(cfg, gateway_pid=os.getpid())


def _over(dir_path: Path, timeout: float = 20.0):
    """Block until the whole cgroup is measurably over memory.high."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pressure = read_cgroup_pressure(dir_path)
        if pressure.over_high(1.0):
            return pressure
        time.sleep(0.2)
    raise AssertionError("cgroup never crossed memory.high (bombs too slow?)")


def test_guard_names_and_kills_the_runaway_in_a_capped_cgroup(tmp_path):
    scope = _Scope(tmp_path)
    try:
        scope.start()
        big_pid, small_pid = scope.wait_pids()
        scope.cgroup_dir = scope.resolve_cgroup()
        procs = set(read_cgroup_procs(scope.cgroup_dir))
        assert {big_pid, small_pid} <= procs, \
            f"runaway/leak not both in cgroup.procs: {sorted(procs)}"

        pressure = _over(scope.cgroup_dir)
        guard = _guard()

        # tick 0: baseline (breach just began)
        d0 = guard.evaluate(pressure, None,
                            sample_cgroup_processes(scope.cgroup_dir),
                            0.0, protected_pids=set())
        assert d0.action == "none"

        time.sleep(1.5)  # health: allow HX013 -- real growth of the live bombs between readings IS the behaviour under test
        d1 = guard.evaluate(read_cgroup_pressure(scope.cgroup_dir), None,
                            sample_cgroup_processes(scope.cgroup_dir),
                            10.0, protected_pids=set())
        assert d1.action == ACTION_WARN, d1.reason
        assert d1.offender is not None and d1.offender.pid == big_pid, \
            f"guard blamed {d1.offender}, expected the runaway {big_pid}"
        assert d1.growth_bytes > 0

        time.sleep(1.5)  # health: allow HX013 -- continued real growth past the warn rung IS the behaviour under test
        d2 = guard.evaluate(read_cgroup_pressure(scope.cgroup_dir), None,
                            sample_cgroup_processes(scope.cgroup_dir),
                            20.0, protected_pids=set())
        assert d2.action == ACTION_KILL, d2.reason
        assert d2.offender is not None and d2.offender.pid == big_pid

        act_on_decision(d2, now=20.0, guard=guard)

        # The runaway is really dead (zombie counts: see _is_dead_or_zombie).
        deadline = time.time() + 8
        while time.time() < deadline:
            if _is_dead_or_zombie(big_pid):
                break
            time.sleep(0.2)
        else:
            raise AssertionError(f"runaway pid {big_pid} survived the kill")

        # The small leak and the gateway were untouched.
        assert _alive(small_pid), "guard killed the small leak, not just the runaway"
    finally:
        scope.cleanup()


def test_the_whole_cgroup_is_what_is_measured(tmp_path):
    """The guard's breach signal is the cgroup total, independent of any single
    process -- it crosses memory.high on combined charge and reports the real
    current/high numbers."""
    scope = _Scope(tmp_path)
    try:
        scope.start()
        scope.big_pid_file.touch()  # placeholder; pids not needed here
        scope.small_pid_file.touch()
        scope.cgroup_dir = scope.resolve_cgroup()
        pressure = _over(scope.cgroup_dir)
        assert pressure.high is not None and pressure.current is not None
        assert pressure.current >= pressure.high
    finally:
        scope.cleanup()


def _proc_state(pid: int) -> str:
    """One-char process state from /proc; '' when the process is fully gone."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("State:"):
                return line.split()[1]
    except (OSError, IndexError):
        return ""
    return "?"


def _is_dead_or_zombie(pid: int) -> bool:
    """True when the pid is gone OR a zombie. A SIGKILLed member of the scope's
    `bash -c '... & ... & wait'` is reaped only when bash's wait() returns --
    with the sibling bomb still alive it stays a zombie, and os.kill(pid, 0)
    SUCCEEDS on zombies. Counting a zombie as dead is the honest kill verdict:
    the process is stopped, charged nothing, and holding no memory."""
    state = _proc_state(pid)
    return state in ("", "Z")


def _alive(pid: int) -> bool:
    return not _is_dead_or_zombie(pid)
