"""A worker run must never leave a zombie behind for the rest of its (hours-long) life.

Filed from hermes-vm 2026-12-01: a `Zs` `python3` sat parented by a live
`hermes_cli.kanban_worker_client` for 66+ minutes. `kill -9` cannot clear a zombie — only
the parent's `wait()` or the parent's exit can — and the dispatcher's own sweep
(`reap_worker_zombies`) reaps the children *of the dispatcher process*, never the children
of the worker process. The worker spawns children through the same paths every client can
(e.g. `ensure_gateway_runtime` -> `spawn_unmanaged_gateway`: a detached, `--idle-exit`
daemon that is *designed* to end itself long after the client that started it returned),
so the worker must reap them itself.
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import gateway_client, kanban_worker_client

pytestmark = pytest.mark.skipif(
    not hasattr(signal, "SIGCHLD"), reason="POSIX child reaping; no SIGCHLD on Windows")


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


def _wait_until_zombie(pid: int, budget: float = 10.0) -> bool:
    """True once the kernel shows the pid as a zombie (exited, never waited on)."""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        state = _proc_state(pid)
        if state is None or "Z" in state:
            return state is None or "Z" in state
        time.sleep(0.01)
    return "Z" in (_proc_state(pid) or "")


@contextmanager
def _restored_sigchld():
    """The reaper is process-global; hand the test process's handler back when done."""
    old = signal.getsignal(signal.SIGCHLD)
    try:
        yield
    finally:
        signal.signal(signal.SIGCHLD, old)


def test_install_sweeps_a_child_that_died_before_it_was_installed():
    # A child that exits while SIGCHLD is SIG_DFL has its signal discarded: installing the
    # handler is not enough, the install itself must reap what is already dead.
    with _restored_sigchld():
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            assert _wait_until_zombie(proc.pid)
            kanban_worker_client._install_child_reaper()
            assert _wait_until_gone(proc.pid), f"pid {proc.pid} left as {_proc_state(proc.pid)}"
        finally:
            proc.poll()  # never blocks: the pid is either reaped (ECHILD) or a zombie until here


def test_install_keeps_reaping_later_children_and_drains_a_burst():
    # Five children exit while the handler is being installed; one SIGCHLD may coalesce
    # several exits, so the handler must loop waitpid(WNOHANG) until none is left.
    with _restored_sigchld():
        early = [subprocess.Popen([sys.executable, "-c", "pass"]) for _ in range(5)]
        for proc in early:
            assert _wait_until_zombie(proc.pid)
        kanban_worker_client._install_child_reaper()
        late = [subprocess.Popen([sys.executable, "-c", "pass"]) for _ in range(3)]
        try:
            for proc in early + late:
                assert _wait_until_gone(proc.pid), f"pid {proc.pid} left as {_proc_state(proc.pid)}"
        finally:
            for proc in early + late:
                proc.poll()


def _owner():
    @asynccontextmanager
    async def connect():
        class _Client:
            events = asyncio.Queue()

            async def rpc(self, method, **params):
                seen_rpc.append(method)
                return {"session_id": "s1",
                        "receipt": {"status": "terminal", "admission_id": "a1"}}

        yield _Client()

    return connect


_mid_run_children: list = []
seen_rpc: list = []


def _spawn_abandoned_child_then_close(*_args):
    """`worker_result` stand-in that first leaves a child abandoned, the incident's shape:
    something spawns a helper mid-run and never waits on it. It must not survive as a
    zombie for the rest of the run."""
    _mid_run_children.append(subprocess.Popen([sys.executable, "-c", "pass"]))
    return {"exit_code": 0, "last_output": "card closed"}


@pytest.mark.asyncio
async def test_run_installs_the_reaper_before_it_dials_the_owner(monkeypatch, tmp_path):
    # The gateway dial is where a client can spawn (ensure_gateway_runtime may start an
    # unmanaged daemon), so the reaper must already be installed when the first connect runs.
    seen_handler = {}

    @asynccontextmanager
    async def connect():
        seen_handler["sigchld"] = signal.getsignal(signal.SIGCHLD)
        yield _Client_()

    class _Client_:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            return {"session_id": "s1", "receipt": {"status": "terminal", "admission_id": "a1"}}

    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "worker_result",
                        lambda *_: {"exit_code": 0, "last_output": "card closed"})
    with _restored_sigchld():
        assert await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db")) == 0
    assert seen_handler["sigchld"] not in (signal.SIG_DFL, signal.SIG_IGN)


@pytest.mark.asyncio
async def test_child_abandoned_during_the_run_leaves_no_zombie(monkeypatch, tmp_path):
    global _mid_run_children
    _mid_run_children = []
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner())
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "worker_result", _spawn_abandoned_child_then_close)
    with _restored_sigchld():
        rc = await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db"))
        assert rc == 0
        child = _mid_run_children[0]
        # The reaper fires when the child exits, whatever else the run is doing; give the
        # kernel a moment, then demand the pid table entry is gone. Without a reaper it is
        # a zombie until this very process exits (the incident: 66 minutes and counting).
        assert _wait_until_gone(child.pid), f"pid {child.pid} left as {_proc_state(child.pid)}"
        child.poll()
