"""Custody reaping: an abandoned child must not zombie for the run's life, and a reaper
may only collect children this process owns.

Filed from hermes-vm 2026-12-01: a `Zs` `python3` sat parented by a live
`hermes_cli.kanban_worker_client` for 66+ minutes. `kill -9` cannot clear a zombie — only
the parent's `wait()` can — and the dispatcher's own sweep (`reap_worker_zombies`) reaps
the children of the dispatcher process, never of the worker. The client spawns children
through the paths every client shares (`ensure_gateway_runtime` -> `spawn_unmanaged_gateway`:
a detached, `--idle-exit` daemon designed to end itself long after the client returned),
so an abandoned child needs custody and someone to poll it.

The ownership rule (PR #76 round-1 review, measured 978/1000 wrong returncodes against a
process-wide `waitpid(-1)` drain): `subprocess.run`'s `Popen.wait` maps a stolen child
(`ECHILD`) to `returncode 0`, so a reaper that drains the whole child table turns a failed
`systemctl`/`launchctl` probe into a silent success. These tests guard both halves: an
adopted child leaves no zombie and keeps its true status, and no other child's returncode
ever lies.
"""

import asyncio
from contextlib import asynccontextmanager
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import gateway_client, kanban_worker_client
from tests.waiting import wait_until

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX child reaping; no child table on Windows")


def _proc_state(pid: int):
    """The kernel's state letters for a live pid; None once the pid is gone from the table."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return None
    # comm can contain spaces and parens; the state field follows the last ')'.
    return stat.rsplit(")", 1)[1].split()[0]


def _wait_until_gone(pid: int, budget: float = 5.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if _proc_state(pid) is None:
            return True
        time.sleep(0.01)
    return _proc_state(pid) is None


def _first_terminal_state(pid: int, budget: float = 10.0):
    """The first state the table shows once the child is terminal: 'Z' if nobody collected
    it, None if it was collected before we could see it."""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        state = _proc_state(pid)
        if state is None or "Z" in state:
            return state
        time.sleep(0.005)
    return _proc_state(pid)


# The review's measurement shape: 978/1000 codes read wrong at the waitpid(-1) head.
THEFT_ROUNDS = 1000


def _run_code_probe(rounds: int) -> int:
    """`subprocess.run` from a worker thread while the event loop spins busy — the gateway
    service-discovery shape (`sh -c exit 113` is macOS's launchctl absent-service code) the
    review measured. Returns the count of runs whose exit code lied."""

    async def main():
        stop = asyncio.Event()

        async def spin():
            while not stop.is_set():
                await asyncio.sleep(0)

        def work():
            bad = 0
            for _ in range(rounds):
                done = subprocess.run(["sh", "-c", "exit 113"], stdin=subprocess.DEVNULL,
                                      capture_output=True, check=False)
                bad += done.returncode != 113
            return bad

        task = asyncio.create_task(spin())
        try:
            return await asyncio.to_thread(work)
        finally:
            stop.set()
            await task

    return asyncio.run(main())


def test_reaper_never_steals_returncodes_from_subprocess_run():
    # RED at the waitpid(-1) head (6444377db7): there the install swaps SIGCHLD for a
    # process-wide drain that collects these sh children before subprocess.run's own
    # wait() gets them; CPython maps that ECHILD to returncode 0, and ~978/1000 codes
    # here read wrong (0/1000 with no install). A reaper may only collect children nobody
    # else owns — with custody polling, an un-adopted child is never touched at all.
    old_handler = signal.getsignal(signal.SIGCHLD)
    try:
        kanban_worker_client._install_child_reaper()
        assert _run_code_probe(THEFT_ROUNDS) == 0
    finally:
        signal.signal(signal.SIGCHLD, old_handler)


def test_children_never_adopted_are_left_alone():
    # The same defect from the kernel's side: an exited child nobody adopted must STAY a
    # zombie until its owner waits on it. RED at the waitpid(-1) head, where the SIGCHLD
    # drain (installed before the spawn) collects it unseen and this reads state None —
    # that is the exact theft shape `subprocess.run` would hit as a lying returncode.
    from hermes_cli import child_reaper

    old_handler = signal.getsignal(signal.SIGCHLD)
    old_interval = child_reaper.POLL_INTERVAL_S
    try:
        child_reaper.POLL_INTERVAL_S = 0.02  # several custody cycles inside the waits below
        kanban_worker_client._install_child_reaper()
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            state = _first_terminal_state(child.pid)
            assert state is not None and "Z" in state, (
                f"unowned pid {child.pid} was collected by the reaper (state {state})")
            # Absence-over-time is the behaviour under test: watch through ~10 custody
            # cycles (POLL_INTERVAL_S=0.02) and require the reap NEVER happens. Wait for
            # the theft and read the timeout as the pass — condition, not clock (HX013):
            # any early collect returns from wait_until and fails the raises block.
            def _collected() -> bool:
                now = _proc_state(child.pid)
                return now is None or "Z" not in now

            with pytest.raises(AssertionError, match="timed out"):
                wait_until(_collected, timeout=0.2, interval=0.02,
                           what="custody poller to collect the un-adopted child")
        finally:
            child_reaper.POLL_INTERVAL_S = old_interval
            child.wait(timeout=10)
    finally:
        signal.signal(signal.SIGCHLD, old_handler)


def test_adopted_child_is_reaped_and_keeps_its_true_status(monkeypatch):
    # The defect itself: an abandoned child must not sit Z for the run's hours (the incident
    # was 66+ minutes), AND its status must stay true — custody collects through the Popen
    # object, so the reader sees the daemon's own code, never a discarded status or the
    # ECHILD lie of 0.
    from hermes_cli import child_reaper

    monkeypatch.setattr(child_reaper, "POLL_INTERVAL_S", 0.05)
    child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])
    child_reaper.adopt(child)
    try:
        assert _wait_until_gone(child.pid), f"pid {child.pid} left as {_proc_state(child.pid)}"
        deadline = time.monotonic() + 5.0
        while child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)  # the table entry clears between waitpid and the cached status
        assert child.returncode == 7
    finally:
        child.poll()


def test_adopt_ignores_anything_that_is_not_our_own_child():
    # Test doubles and foreign handles must never enter custody: custody takes only
    # waitable child handles (an int pid plus a poll() that collects exactly it), and a
    # stub with just a pid number is refused — the ownership rule, registry side.
    from hermes_cli import child_reaper

    before = dict(child_reaper._adopted)
    child_reaper.adopt(SimpleNamespace(pid=123))
    assert child_reaper._adopted == before


@pytest.mark.platforms("linux")
def test_spawn_site_hands_its_daemon_to_the_reaper(monkeypatch, tmp_path):
    # The daemon spawn is THE abandonment site: ensure polls the child for readiness and
    # then drops it, so the spawn itself must take custody — no caller-side bookkeeping can
    # cover every path that returns without waiting.
    import hermes_dir_acl

    from hermes_cli import child_reaper, gateway_runtime_start as start

    monkeypatch.setattr(hermes_dir_acl, "process_is_elevated", lambda: False)
    monkeypatch.setattr(child_reaper, "POLL_INTERVAL_S", 0.05)
    child = subprocess.Popen([sys.executable, "-c", "pass"])  # the daemon, stood in for
    monkeypatch.setattr(start.subprocess, "Popen", lambda *args, **kwargs: child)
    try:
        assert start.spawn_unmanaged_gateway(tmp_path, deadline=time.monotonic() + 5) is child
        # Same race-free order as the abandoned-child test: poller-cached status first,
        # then the kernel's table (the pid clears between waitpid and the cached write).
        assert wait_until(lambda: child.returncode is not None, timeout=5.0,
                          what="custody poller to cache the exit status")
        assert child.returncode == 0
        assert _wait_until_gone(child.pid), f"pid {child.pid} left as {_proc_state(child.pid)}"
    finally:
        child.poll()


class _OwnerClient:
    events = asyncio.Queue()

    async def rpc(self, method, **params):
        return {"session_id": "s1", "receipt": {"status": "terminal", "admission_id": "a1"}}


@asynccontextmanager
async def _owner():
    yield _OwnerClient()


@pytest.mark.asyncio
async def test_run_starts_custody_before_it_dials_the_owner(monkeypatch, tmp_path):
    # Connecting is where a client can spawn (ensure_gateway_runtime may start a daemon),
    # so the custody poller must be live before the first RPC — and custody is polling,
    # never a process-wide signal: SIGCHLD must stay exactly as inherited.
    from hermes_cli import child_reaper

    seen = {}

    # Earlier tests in this process legitimately started the poller; un-latch it so the
    # check below can only pass by THIS run() starting it before its first dial.
    monkeypatch.setattr(child_reaper, "_poller_pid", None)

    @asynccontextmanager
    async def connect():
        seen["poller_pid"] = child_reaper._poller_pid
        seen["sigchld"] = signal.getsignal(signal.SIGCHLD)
        yield _OwnerClient()

    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "worker_result",
                        lambda *_: {"exit_code": 0, "last_output": "card closed"})
    assert await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db")) == 0
    assert seen["poller_pid"] == os.getpid()
    assert seen["sigchld"] in (signal.SIG_DFL, signal.SIG_IGN)


@pytest.mark.asyncio
async def test_child_abandoned_during_the_run_leaves_no_zombie(monkeypatch, tmp_path):
    # The incident's shape end to end: mid-run, something spawns a child through the
    # adopted-daemon path and never waits on it. It must not survive as a zombie for the
    # rest of the run (which lives for hours).
    from hermes_cli import child_reaper

    monkeypatch.setattr(child_reaper, "POLL_INTERVAL_S", 0.05)
    abandoned = []

    def worker_result(*_args):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child_reaper.adopt(child)
        abandoned.append(child)
        return {"exit_code": 0, "last_output": "card closed"}

    monkeypatch.setattr(gateway_client, "connect_gateway", lambda: _owner())
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "worker_result", worker_result)
    rc = await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db"))
    assert rc == 0
    # Read the poller's cached status BEFORE the kernel's table: the poller's own waitpid
    # clears the pid a breath before it assigns returncode on the shared object, so
    # gone-then-read can sample returncode None mid-write (measured flake 1 of 13 clean
    # file runs on a loaded box). The cached write happens after the reap, so status-then-
    # gone asserts the same two facts in a race-free order.
    assert wait_until(lambda: abandoned[0].returncode is not None, timeout=5.0,
                      what="custody poller to cache the exit status")
    assert abandoned[0].returncode == 0
    assert _wait_until_gone(abandoned[0].pid), f"pid {abandoned[0].pid} left as {_proc_state(abandoned[0].pid)}"
