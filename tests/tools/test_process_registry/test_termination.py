"""Kill/terminate paths, kill-guard, PID-reuse guard, SIGKILL escalation (split of t_1d91de9b)."""

import os
import signal
import subprocess
import sys
import pytest
from unittest.mock import MagicMock, patch

from terminal_backends.process_registry import ProcessRegistry
from tests.tools.test_process_registry._helpers import _make_session, _wait_until

def _spawn_python_sleep(seconds: float) -> subprocess.Popen:
    """Spawn a portable short-lived Python sleep process."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
    )


def test_kill_started_since_preserves_preexisting_and_foreign_processes(registry):
    old = _make_session(sid="proc_old", task_id="session-a")
    finished = _make_session(
        sid="proc_finished", task_id="session-a", exited=True, exit_code=0
    )
    registry._running[old.id] = old
    registry._finished[finished.id] = finished
    baseline = registry.snapshot_running_ids("session-a")

    new = _make_session(sid="proc_new", task_id="session-a")
    foreign = _make_session(sid="proc_foreign", task_id="session-b")
    registry._running[new.id] = new
    registry._running[foreign.id] = foreign

    calls = []

    def fake_kill(session_id, **kwargs):
        calls.append((session_id, kwargs))
        return {"status": "killed"}

    registry.kill_process = fake_kill

    assert baseline == frozenset({"proc_old"})
    assert registry.kill_started_since(
        "session-a", baseline, source="gateway_turn_timeout"
    ) == 1
    assert calls == [
        (
            "proc_new",
            {
                "source": "gateway_turn_timeout",
                "consume_output": True,
            },
        )
    ]




# =========================================================================
# Kill process
# =========================================================================

class TestKillProcess:
    def test_kill_already_exited(self, registry):
        s = _make_session(exited=True, exit_code=0)
        registry._finished[s.id] = s
        result = registry.kill_process(s.id)
        assert result["status"] == "already_exited"


    def test_kill_detached_session_uses_host_pid(self, registry):
        s = _make_session(sid="proc_detached", command="sleep 999")
        s.pid = 424242
        s.detached = True
        s.host_start_time = 555  # t_f9d1e6b0: a kill needs a recorded fingerprint to proceed
        registry._running[s.id] = s

        terminate_calls = []
        # Post-#115490 kill_process verifies tree death after signalling: the
        # fake terminate must actually kill, or the live fake reads as a
        # survivor and the kill correctly reports incomplete.
        kill_state = {"alive": True}

        class FakeProcess:
            def __init__(self, pid):
                self.pid = pid
            def children(self, recursive=False):
                return []
            def terminate(self):
                terminate_calls.append(("terminate", self.pid))
                kill_state["alive"] = False

        import psutil as _psutil

        try:
            # Post-#21561: liveness probe routes through
            # ``ProcessRegistry._is_host_pid_alive`` (→
            # ``gateway.status._pid_exists``), and the actual kill on POSIX
            # routes through ``psutil.Process(pid).terminate()``. Neither
            # touches ``os.kill`` directly. Mock both seams.  Disable the
            # SIGKILL-escalation step (grace=0) so it doesn't call
            # ``psutil.wait_procs`` on the FakeProcess.
            with patch("gateway.status._pid_exists", side_effect=lambda pid: kill_state["alive"]), \
                 patch.object(ProcessRegistry, "_safe_host_start_time",
                              staticmethod(lambda pid: 555)), \
                 patch.object(ProcessRegistry, "_daemon_term_grace_seconds",
                              staticmethod(lambda: 0.0)), \
                 patch.object(_psutil, "Process", side_effect=lambda pid: FakeProcess(pid)):
                result = registry.kill_process(s.id)

            assert result["status"] == "killed"
            assert ("terminate", 424242) in terminate_calls
        finally:
            registry._running.pop(s.id, None)

    def test_kill_receipt_rewritten_when_reader_finalises_first(self, registry):
        """A kill racing the reader thread must not persist as a plain exit.

        The signal path blocks for the SIGKILL grace window, during which the
        reader thread can observe the exit and finalise the session first. The
        durable receipt from that first save says ``exited``; the kill result
        returned to the caller says ``killed``. The second save must rewrite
        the receipt so the persisted record matches what the caller was told.
        """
        s = _make_session(sid="proc_kill_race", command="sleep 999")
        s.pid = 424243
        s.detached = True
        s.host_start_time = 555  # identifiable recovered process (t_f9d1e6b0 contract)
        registry._running[s.id] = s

        def reader_wins_during_signal(pid, start=None):
            # The reader thread observes the SIGTERMed exit while the signal
            # path is still inside its grace window and finalises first.
            registry._finish_exited(s, 0)

        saved = []

        def record_save(session):
            saved.append(
                (session.completion_reason, session.termination_source, session.exit_code)
            )

        try:
            host_guard = patch.object(
                ProcessRegistry, "_host_pid_is_ours", return_value=True
            )
            alive = patch.object(ProcessRegistry, "_is_host_pid_alive",
                                 staticmethod(lambda pid: True))
            probe = patch.object(ProcessRegistry, "_safe_host_start_time",
                                 staticmethod(lambda pid: 555))
            term_patch = patch.object(
                ProcessRegistry,
                "_terminate_host_pid",
                side_effect=reader_wins_during_signal,
            )
            saver = patch(
                "terminal_backends.process_registry.save_completed_result", side_effect=record_save
            )
            with host_guard, alive, probe, term_patch, saver:
                result = registry.kill_process(s.id)

            assert result["status"] == "killed"
            assert result["completion_reason"] == "killed"
            assert result["termination_source"] == "process.kill"
            # First save: the reader won the race and persisted a plain exit.
            assert saved[0] == ("exited", "", 0)
            # Second save: the receipt rewritten with the kill outcome.
            assert saved[-1] == ("killed", "process.kill", -15)
        finally:
            registry._running.pop(s.id, None)
            registry._finished.pop(s.id, None)


# ---------------------------------------------------------------------------
# _terminate_host_pid — cross-platform process-tree termination
# ---------------------------------------------------------------------------


class TestTerminateHostPidWindows:
    """Windows branch uses ``taskkill /T /F`` — the documented MS tree-kill
    primitive. We can't use psutil's ``children(recursive=True)`` /
    ``.terminate()`` path on Windows because (1) Windows doesn't maintain
    a Unix-style process tree so the walk is unreliable, and (2)
    ``Process.terminate()`` on Windows is ``TerminateProcess()`` for the
    target handle only, not the tree.
    """

    @pytest.mark.platforms("windows")
    def test_windows_invokes_taskkill_with_tree_and_force_flags(self, monkeypatch):
        """The Windows branch must shell out to ``taskkill /PID N /T /F``.

        Windows-only: ``taskkill.exe`` is the thing under test and only exists
        here — with a faked ``_IS_WINDOWS`` the argv was asserted against a
        binary that could never have run.
        """
        from terminal_backends import process_registry as pr

        captured = {}

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return MagicMock(returncode=0, stderr="", stdout="")

        monkeypatch.setattr(pr.subprocess, "run", fake_run)
        # t_f9d1e6b0: identity must be provable before anything is signalled.
        monkeypatch.setattr(pr.ProcessRegistry, "_host_pid_is_ours",
                            classmethod(lambda cls, pid, expected_start: True))

        pr.ProcessRegistry._terminate_host_pid(12345, expected_start=555)

        assert captured["args"][0] == "taskkill"
        assert "/PID" in captured["args"]
        assert "12345" in captured["args"]
        assert "/T" in captured["args"], "Tree flag required to reach descendants"
        assert "/F" in captured["args"], "Force flag required for headless Chromium"

class TestTerminateHostPidPosix:
    """POSIX branch gives a managed parent its shutdown window first."""

    def test_posix_terminates_parent_before_snapshot_descendants(self, monkeypatch):
        from terminal_backends import process_registry as pr
        import psutil

        terminate_order = []

        class _FakeChild:
            def __init__(self, pid):
                self.pid = pid

            def terminate(self):
                terminate_order.append(self.pid)

        class _FakeParent:
            def __init__(self, pid):
                self.pid = pid

            def children(self, recursive=False):
                assert recursive is True
                return [_FakeChild(101), _FakeChild(102), _FakeChild(103)]

            def terminate(self):
                terminate_order.append(self.pid)

        monkeypatch.setattr(psutil, "Process", _FakeParent)
        # A zero grace keeps this ordering probe deterministic while retaining
        # the configured no-SIGKILL behavior.
        monkeypatch.setattr(pr.ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 0.0))
        # t_f9d1e6b0: a kill without a provable fingerprint is refused; supply
        # the identity probes the fake parent cannot provide.
        monkeypatch.setattr(pr.ProcessRegistry, "_is_host_pid_alive",
                            staticmethod(lambda pid: True))
        monkeypatch.setattr(pr.ProcessRegistry, "_safe_host_start_time",
                            staticmethod(lambda pid: 555))

        pr.ProcessRegistry._terminate_host_pid(12345, expected_start=555)

        assert terminate_order == [12345, 101, 102, 103], (
            "Parent must receive SIGTERM before any snapshot descendant"
        )

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal ordering; Windows uses taskkill")
    @pytest.mark.live_system_guard_bypass
    def test_posix_self_reaping_supervisor_child_is_never_signalled_by_registry(self, monkeypatch, tmp_path):
        """A parent that tears down its own children on SIGTERM keeps that job.

        #111598: Chromium/Electron reap their zygotes during an async SIGTERM
        shutdown; SIGTERMing the descendants first left the browser without a
        zygote and it crash-dumped (SIGTRAP). Invariant: the registry signals the
        parent first and a child the parent reaps inside the grace window is
        never signalled by the registry, so the parent exits 0.
        """
        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 2.0))
        log = tmp_path / "order.log"
        child_sh = tmp_path / "child.sh"
        parent_sh = tmp_path / "parent.sh"
        # Child logs a registry-delivered TERM; the parent kills it with KILL
        # (logs nothing) and reaps it, then exits 0 — like a browser reaping its zygote.
        child_sh.write_text(
            "#!/usr/bin/env bash\n"
            f"trap 'echo child-TERM >> {log}; exit 0' TERM\n"
            f"echo up >> {log}\nwhile :; do sleep 0.1; done\n")
        parent_sh.write_text(
            "#!/usr/bin/env bash\n"
            f"bash {child_sh} & kid=$!\n"
            f"trap 'echo parent-TERM >> {log}; kill -KILL $kid; wait $kid; exit 0' TERM\n"
            "while :; do sleep 0.1; done\n")
        parent = subprocess.Popen(["bash", str(parent_sh)], stdin=subprocess.DEVNULL)
        try:
            assert _wait_until(lambda: log.exists() and "up" in log.read_text(), timeout=5.0)
            ProcessRegistry._terminate_host_pid(
                parent.pid, expected_start=ProcessRegistry._safe_host_start_time(parent.pid))
            assert _wait_until(lambda: parent.poll() is not None, timeout=5.0)
            lines = log.read_text().split()
            assert parent.returncode == 0, f"supervisor must exit cleanly, got {parent.returncode}"
            assert "parent-TERM" in lines and "child-TERM" not in lines, (
                f"registry must SIGTERM only the parent, which reaps its own child: {lines}")
        finally:
            if parent.poll() is None:
                parent.kill()
            parent.wait()

    def test_posix_oserror_falls_back_to_os_kill(self, monkeypatch):
        from terminal_backends import process_registry as pr
        import psutil

        def boom(pid):
            raise PermissionError("can't read /proc")

        kill_calls = []

        def fake_kill(pid, sig):
            kill_calls.append((pid, sig))

        monkeypatch.setattr(psutil, "Process", boom)
        monkeypatch.setattr(pr.os, "kill", fake_kill)
        # t_f9d1e6b0: identity probes for the fake pid (psutil is intentionally broken here).
        monkeypatch.setattr(pr.ProcessRegistry, "_is_host_pid_alive",
                            staticmethod(lambda pid: True))
        monkeypatch.setattr(pr.ProcessRegistry, "_safe_host_start_time",
                            staticmethod(lambda pid: 555))

        pr.ProcessRegistry._terminate_host_pid(12345, expected_start=555)

        assert kill_calls == [(12345, signal.SIGTERM)]


# =========================================================================
# PID-reuse guard — a recycled PID/PGID must never be signalled.
#
# Regression: once a background-session process exits and is reaped, the kernel
# can recycle its PID onto an unrelated process (observed in the wild landing on
# a desktop browser's session leader, whose whole tree we then SIGTERMed —
# Firefox dying at irregular intervals).  Identity is re-validated via the
# kernel start time captured at spawn before any signal is sent.
# =========================================================================

class TestPidReuseGuard:
    def test_terminate_refuses_when_start_time_mismatches(self, registry):
        """A live PID whose start time changed (recycled) is NOT killed."""
        proc = _spawn_python_sleep(30)
        try:
            real_start = ProcessRegistry._safe_host_start_time(proc.pid)
            assert real_start is not None, "no /proc start time on this platform?"
            # Simulate recycling: the recorded baseline no longer matches.
            registry._terminate_host_pid(proc.pid, expected_start=real_start + 1)
            # The process must still be alive — the guard refused to signal it.
            assert not _wait_until(lambda: proc.poll() is not None, timeout=0.3)
            assert proc.poll() is None
        finally:
            proc.kill()
            proc.wait()


    def test_refresh_detached_marks_recycled_pid_exited(self, registry):
        """A detached session whose PID got recycled is moved to finished."""
        wrong_start = (ProcessRegistry._safe_host_start_time(os.getpid()) or 0) + 999
        s = _make_session(sid="proc_detached")
        s.pid = os.getpid()          # alive, but...
        s.pid_scope = "host"
        s.detached = True
        s.host_start_time = wrong_start  # ...identity no longer matches
        registry._running[s.id] = s
        refreshed = registry._refresh_detached_session(s)
        assert refreshed.exited is True
        assert s.id in registry._finished


@pytest.mark.skipif(sys.platform == "win32",
                    reason="POSIX SIGTERM→SIGKILL escalation; Windows uses taskkill /F")
class TestSigkillEscalation:
    """Bounded SIGTERM→SIGKILL escalation in _terminate_host_pid.

    A daemon that ignores/stalls on SIGTERM must be force-killed after the
    configured grace window so it can't leak indefinitely — while well-behaved
    processes still exit cleanly on SIGTERM and the recycled-PID guard is never
    bypassed.
    """

    # A process that traps SIGTERM (ignores it): only SIGKILL stops it.
    # It prints "ready" AFTER installing the handler so the parent never
    # signals it during the startup window (before SIG_IGN is in place).
    _TRAP = (
        "import signal, sys, time;"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        "sys.stdout.write('ready\\n'); sys.stdout.flush();"
        "[time.sleep(0.2) for _ in iter(int, 1)]"
    )

    def _spawn_trap(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", self._TRAP],
            stdout=subprocess.PIPE, text=True,
        )
        # Wait until the handler is installed before returning.
        line = proc.stdout.readline()
        assert line.strip() == "ready", "trap process failed to start"
        return proc

    def test_sigterm_ignoring_daemon_is_sigkilled(self, monkeypatch):
        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 0.3))
        proc = self._spawn_trap()
        try:
            ProcessRegistry._terminate_host_pid(
                proc.pid, expected_start=ProcessRegistry._safe_host_start_time(proc.pid))
            assert _wait_until(lambda: proc.poll() is not None, timeout=4.0), \
                "SIGTERM-ignoring daemon should be SIGKILLed after grace"
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def test_escalation_does_not_bypass_recycled_pid_guard(self, monkeypatch):
        """A start-time mismatch must still spare the PID — no SIGTERM, no SIGKILL."""
        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 0.3))
        proc = self._spawn_trap()
        try:
            real_start = ProcessRegistry._safe_host_start_time(proc.pid)
            ProcessRegistry._terminate_host_pid(
                proc.pid, expected_start=(real_start or 0) + 1)
            assert not _wait_until(lambda: proc.poll() is not None, timeout=0.3)
            assert proc.poll() is None
        finally:
            proc.kill()
            proc.wait()

    def test_grace_reader_floors_at_zero(self, monkeypatch):
        """A negative configured grace is clamped to 0 (no escalation)."""
        import hermes_cli.config as cfg_mod
        monkeypatch.setattr(cfg_mod, "read_raw_config",
                            lambda: {"terminal": {"daemon_term_grace_seconds": -5}})
        assert ProcessRegistry._daemon_term_grace_seconds() == 0.0

    @pytest.mark.live_system_guard_bypass
    def test_entire_tree_is_sigkilled_not_just_parent(self, monkeypatch):
        """A SIGTERM-ignoring parent + children are ALL force-killed.

        Regression: an earlier implementation trusted psutil.wait_procs's
        gone/alive partition, which mis-partitioned across a parent/child tree
        and left survivors un-killed (flaky — sometimes the parent lived,
        sometimes a child). The escalation now re-probes every target directly.
        """
        import psutil
        # 2.0s grace (not 1.0): with three interpreters mid-startup on a
        # loaded runner, a 1s SIGTERM->partition window races child spawn and
        # is how a child PID escaped the live-system guard in CI.
        monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds",
                            staticmethod(lambda: 2.0))
        # Parent spawns 2 children; all trap SIGTERM. Parent prints child pids
        # after the handler is installed.
        parent_src = (
            "import signal, subprocess, sys, time;"
            "child='import signal,time\\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
            "[time.sleep(0.2) for _ in iter(int,1)]';"
            "kids=[subprocess.Popen([sys.executable,'-c',child]) for _ in range(2)];"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "sys.stdout.write(' '.join(str(k.pid) for k in kids)+'\\n'); sys.stdout.flush();"
            "[time.sleep(0.2) for _ in iter(int,1)]"
        )
        parent = subprocess.Popen([sys.executable, "-c", parent_src],
                                  stdout=subprocess.PIPE, text=True)
        # Bound the readline: if the parent wedges before printing, fail THIS
        # test with a clear message instead of letting the per-file timeout
        # SIGKILL the whole pytest process (opaque rc=124 in CI).
        import select as _select
        ready, _, _ = _select.select([parent.stdout], [], [], 20.0)
        assert ready, "parent process failed to print child pids within 20s"
        child_pids = [int(x) for x in parent.stdout.readline().split()]
        all_pids = [parent.pid] + child_pids
        try:
            ProcessRegistry._terminate_host_pid(
                parent.pid, expected_start=ProcessRegistry._safe_host_start_time(parent.pid))

            def _pid_dead(p: int) -> bool:
                # A pid is "dead" for our purposes if it no longer exists OR
                # exists only as an unreaped zombie (already terminated, just
                # not reaped by its reparented parent yet). psutil can also
                # raise mid-probe if the pid vanishes between the existence
                # check and the status read — treat any such race as dead.
                try:
                    if not psutil.pid_exists(p):
                        return True
                    return not ProcessRegistry._proc_alive(psutil.Process(p))
                except Exception:
                    return True

            def _all_dead():
                return all(_pid_dead(p) for p in all_pids)

            # _terminate_host_pid SIGKILLs synchronously before returning, so
            # the kill signals are already delivered here. The only remaining
            # wait is the kernel tearing down 3 processes and the reparented
            # children transitioning to zombie — which can lag on a loaded CI
            # runner. Give a generous budget (matches the wait() test's 10s)
            # so this asserts the escalation BEHAVIOR, not the runner's
            # scheduling latency. The assertion itself never weakens: every
            # tree member must end up dead/zombie.
            assert _wait_until(_all_dead, timeout=15.0, interval=0.02), (
                "entire SIGTERM-ignoring tree (parent + children) must be SIGKILLed"
            )
        finally:
            for p in all_pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            parent.wait()
