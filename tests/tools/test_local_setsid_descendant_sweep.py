"""Regression tests for #85125 Phase 4b (terminal flavor of the #71148 class).

LocalEnvironment._kill_process kills the process GROUP (SIGTERM -> wait ->
SIGKILL).  A descendant that called ``setsid`` escapes the group and survives
the group-kill — the local sibling of issue #84967.  The fix snapshots the
descendant set via psutil BEFORE the first signal (children reparent to init
after the parent dies, so a later parent walk finds nothing — same rationale
as agent/deadline.py kill_process_tree) and sweeps any snapshotted survivor
outside the (now-dead) group with SIGKILL afterwards.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.platforms("linux")

from tools.environments.local import LocalEnvironment


@pytest.fixture(autouse=True)
def _isolate_hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir(exist_ok=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_pid_exit(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


@pytest.mark.live_system_guard_bypass
def test_timeout_kill_reaps_setsid_grandchild(tmp_path):
    """A grandchild that setsid's out of the group must not survive the
    timeout kill path."""
    pytest.importorskip("psutil")

    pid_file = tmp_path / "grandchild.pid"
    script = textwrap.dedent(
        """
        import os, sys, time
        pid = os.fork()
        if pid == 0:
            os.setsid()  # escape the command's process group/session
            with open(sys.argv[1], "w") as f:
                f.write(str(os.getpid()))
            time.sleep(30)
            os._exit(0)
        time.sleep(30)
        """
    ).strip()

    env = LocalEnvironment(cwd=str(tmp_path))
    try:
        import sys as _sys

        cmd = f"{_sys.executable} -c {_sh_quote(script)} {_sh_quote(str(pid_file))}"
        result = env.execute(cmd, timeout=3)

        # The command must have hit the timeout/kill path.
        assert "timed out" in result.get("output", "").lower() or result.get(
            "returncode"
        ) not in (0,), f"expected timeout, got: {result!r}"

        # The grandchild wrote its pid before the kill.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.05)
        assert pid_file.exists(), "grandchild never wrote its pid file"
        grandchild_pid = int(pid_file.read_text().strip())

        assert _wait_for_pid_exit(grandchild_pid), (
            f"setsid grandchild {grandchild_pid} SURVIVED the timeout "
            f"group-kill — the #84967/#71148 orphan class (terminal flavor). "
            f"_kill_process must sweep snapshotted descendants outside the "
            f"group after the group-kill."
        )
    finally:
        # Belt and braces: never leak the sleeper into the test host.
        try:
            if pid_file.exists():
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
        except (OSError, ValueError):
            pass
        try:
            env.cleanup()
        except Exception:
            pass


def _sh_quote(s: str) -> str:
    import shlex

    return shlex.quote(s)


def test_kill_process_survives_psutil_snapshot_failure(monkeypatch):
    """A broken psutil snapshot must never break the kill path — the
    group-kill escalation still runs to completion."""
    psutil = pytest.importorskip("psutil")

    env = object.__new__(LocalEnvironment)
    proc = SimpleNamespace(
        pid=12345,
        _hermes_pgid=67890,
        poll=lambda: 0,
        wait=lambda timeout=None: 0,
        kill=lambda: None,
    )
    killpg_calls = []

    def fake_getpgid(_pid):
        return 67890

    def fake_killpg(pgid, sig):
        killpg_calls.append((pgid, sig))
        if sig == 0:
            raise ProcessLookupError  # group is gone after the first signal

    def boom(*_a, **_k):
        raise RuntimeError("psutil exploded")

    monkeypatch.setattr(os, "getpgid", fake_getpgid)
    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(psutil, "Process", boom)

    env._kill_process(proc)  # must not raise

    # SIGTERM was delivered to the group and the alive-probe ran: the
    # escalation path completed despite the snapshot failure.
    assert killpg_calls[0] == (67890, signal.SIGTERM)
    assert (67890, 0) in killpg_calls


def test_kill_process_never_killpgs_the_callers_own_group(monkeypatch):
    """A spawner that skipped ``setsid`` leaves the child in OUR process group (the Darwin
    gateway's posix_spawn shim, #107029): ``killpg`` there would SIGKILL the gateway itself.
    Teardown must go by PID and never signal the group."""
    pytest.importorskip("psutil")

    env = object.__new__(LocalEnvironment)
    killed = []
    proc = SimpleNamespace(
        pid=12345,
        poll=lambda: 0,
        wait=lambda timeout=None: 0,
        kill=lambda: killed.append(12345),
    )
    killpg_calls = []

    monkeypatch.setattr(os, "getpgid", lambda _pid: 67890)
    monkeypatch.setattr(os, "getpgrp", lambda: 67890)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))

    env._kill_process(proc)

    assert killpg_calls == []
    assert killed == [12345]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group semantics")
class TestReapUntrackedGroupGuard:
    """ProcessRegistry._reap_untracked terminates through _terminate_host_pid,
    which revalidates the kernel start time captured at spawn before signalling.
    pgid == pid only proves group leadership, not identity: a reaped child can
    be recycled onto an unrelated process that leads its own group, and the old
    raw killpg arm would have tree-killed the stranger."""

    def test_termination_delegates_with_recorded_identity(self, monkeypatch):
        """The shared terminate path receives the pid AND the start time
        recorded at spawn; no group primitive is consulted or signalled."""
        from unittest.mock import MagicMock

        from tools.process_registry import ProcessRegistry

        reg = ProcessRegistry()
        proc = MagicMock()
        proc.pid = 999
        session = SimpleNamespace(systemd_unit="", _owned_pgid=None, host_start_time=4242)
        calls, forbidden = [], []
        monkeypatch.setattr(
            ProcessRegistry, "_terminate_host_pid",
            classmethod(
                lambda cls, pid, expected_start=None: calls.append((pid, expected_start))))
        monkeypatch.setattr(os, "getpgid", lambda pid: forbidden.append(("getpgid", pid)))
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: forbidden.append(("killpg", pgid)))

        reg._reap_untracked(session, proc)

        assert calls == [(999, 4242)]
        assert forbidden == []

    def test_group_leader_child_is_reaped(self, monkeypatch):
        """Control: a real start_new_session child whose recorded start time
        still matches is terminated."""
        from tools.process_registry import ProcessRegistry

        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 0.5))
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True)
        try:
            real_start = ProcessRegistry._safe_host_start_time(proc.pid)
            assert real_start is not None, "no /proc start time on this platform?"
            session = SimpleNamespace(systemd_unit="", _owned_pgid=None, host_start_time=real_start)

            ProcessRegistry()._reap_untracked(session, proc)

            assert proc.poll() is not None, "matching-identity child must be reaped"
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def test_same_pid_new_start_time_group_leader_survives(self, monkeypatch):
        """Regression: a group leader whose recorded start time does not match
        (the recycled-PID shape: same numeric pid, different process) must NOT
        be signalled, even though getpgid(pid) == pid authorized the old arm."""
        from tools.process_registry import ProcessRegistry

        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 0.5))
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True)
        try:
            real_start = ProcessRegistry._safe_host_start_time(proc.pid)
            assert real_start is not None, "no /proc start time on this platform?"
            assert os.getpgid(proc.pid) == proc.pid  # leads its group: old arm fired here
            session = SimpleNamespace(systemd_unit="", _owned_pgid=None, host_start_time=real_start + 1)
            # A stub Popen keeps the wait tail from parking 5s on the still-live child.
            stub = SimpleNamespace(pid=proc.pid, wait=lambda timeout=None: None)

            ProcessRegistry()._reap_untracked(session, stub)

            assert not _wait_for_pid_exit(proc.pid, timeout=0.5)
            assert proc.poll() is None
        finally:
            proc.kill()
            proc.wait()


# --- The killer reaps its own child on every path (t_d1a55f7e) ---------------
#
# _kill_process_group_posix refuses to SIGNAL a group whose leader identity
# cannot be confirmed (#43044) — correct — but the bail-outs also skipped
# waiting on its OWN direct child.  A command that exited just before its kill
# was left ``Z (zombie)`` until the parent process died; observed piling up
# under hermes-gateway.service, the :9119 dashboard and card-worker brokers on
# the hermes host.  Reaping is NOT signalling: waitpid on a PID we created can
# never touch a recycled stranger, so the PID-reuse guard must never gate the
# reap.


def _proc_state(pid: int):
    """``'Z (zombie)'`` / ``'R (running)'`` / ... — None once /proc says the pid
    is gone (reaped)."""
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8-sig") as fh:
            for line in fh:
                if line.startswith("State"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return "?"


def _spawn_fast_exited_command():
    """Spawn the way LocalEnvironment's owned spawn does (own session, recorded
    PGID + start-time baseline) and wait until the command has EXITED: from that
    moment it is a zombie until its parent waits on it."""
    from gateway.status import get_process_start_time

    proc = subprocess.Popen(
        [sys.executable, "-c", "import os; os._exit(0)"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc._hermes_pgid = proc._hermes_owned_pgid = proc.pid
    proc._hermes_pgid_start = get_process_start_time(proc.pid)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _proc_state(proc.pid) != "Z (zombie)":
        time.sleep(0.02)
    assert _proc_state(proc.pid) == "Z (zombie)", (
        f"child never became a zombie (state={_proc_state(proc.pid)!r}) — premise broken")
    return proc


def _assert_reaped_within(proc, seconds: float = 1.0) -> str | None:
    deadline = time.monotonic() + seconds
    state = _proc_state(proc.pid)
    while state is not None and time.monotonic() < deadline:
        time.sleep(0.05)
        state = _proc_state(proc.pid)
    return state


@pytest.mark.skipif(os.name != "posix", reason="POSIX waitpid//proc semantics")
def test_guard_refusal_still_reaps_own_exited_child():
    """The leak (repro case B): the #43044 guard refuses to signal because the
    recorded start-time baseline no longer matches the leader's reading, and the
    early-return abandoned our own already-exited child — /proc/<pid>/status
    kept reporting ``Z (zombie)`` until the parent died."""
    proc = _spawn_fast_exited_command()
    try:
        # The exact condition the guard refuses on: the baseline no longer
        # matches (recycled/unknown leader identity).
        proc._hermes_pgid_start -= 5000
        object.__new__(LocalEnvironment)._kill_process(proc)
        state = _assert_reaped_within(proc)
        assert state is None, (
            f"child {proc.pid} LEFT A ZOMBIE by the guard-refused kill path "
            f"(state={state!r}) — the bail-outs must reap their own child")
        assert proc.returncode is not None, "the reap must set Popen.returncode"
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX waitpid//proc semantics")
def test_kill_by_pid_route_still_reaps_own_exited_child(monkeypatch):
    """Belt for the ``_kill_known_pids`` routes (child sharing OUR process
    group — the Darwin posix_spawn shim, #107029; and the macOS zombie-group
    EPERM, #116855): the killer tears down by PID and must still reap its own
    exited child on the way out."""
    proc = _spawn_fast_exited_command()
    killpg_calls = []
    monkeypatch.setattr(os, "getpgid", lambda _pid: proc.pid)
    monkeypatch.setattr(os, "getpgrp", lambda: proc.pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
    try:
        object.__new__(LocalEnvironment)._kill_process(proc)
        assert killpg_calls == [], "the own-group route must never killpg"
        state = _assert_reaped_within(proc)
        assert state is None, (
            f"child {proc.pid} LEFT A ZOMBIE by the by-PID kill route "
            f"(state={state!r}) — the killer's tail must reap its own child")
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
