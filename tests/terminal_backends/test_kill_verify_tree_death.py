"""Post-kill tree-death verification (#115490).

A kill that leaves survivors must NOT write a killed receipt or prune the
session: the live tree would become unmanageable (missing from the
background list while still holding resources).
"""

import sys
import time
from contextlib import suppress
from unittest.mock import MagicMock, patch

import pytest

from terminal_backends.process_registry import ProcessRegistry, ProcessSession


def _live_session(sid="proc_killverify1", pid=424242, start=777001):
    s = ProcessSession(
        id=sid, command="sleep 999", task_id="t1", started_at=time.time(),
        pid=pid, pid_scope="host", host_start_time=start,
    )
    proc = MagicMock()
    proc.pid = pid
    s.process = proc
    return s


def _paused_registry_calls():
    """Neutralize tree-kill + checkpoint side effects; return the mocks."""
    t = patch.object(ProcessRegistry, "_terminate_host_pid", return_value=None).start()
    c = patch.object(ProcessRegistry, "_write_checkpoint", return_value=None).start()
    s = patch("terminal_backends.process_registry.save_completed_result").start()
    return t, c, s


def test_kill_with_surviving_root_keeps_session_running():
    """Root ignores the kill -> no killed receipt, session stays running."""
    reg = ProcessRegistry()
    s = _live_session()
    s.process.poll.return_value = None  # Popen child still alive
    reg._running[s.id] = s
    try:
        _, _, save = _paused_registry_calls()
        with patch.object(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda pid: True)), \
             patch.object(ProcessRegistry, "_safe_host_start_time", staticmethod(lambda pid: 777001)), \
             patch("psutil.Process", side_effect=Exception("gone")):
            result = reg.kill_process(s.id)
    finally:
        patch.stopall()
    assert result["status"] != "killed", result
    assert result.get("process_running") is True
    assert result.get("survivors") == [424242], result
    assert s.exited is False
    assert s.completion_reason != "killed"
    assert s.id in reg._running
    assert s.id not in reg._finished
    save.assert_not_called()


def test_kill_with_surviving_descendant_keeps_session_running():
    """Live root with a live owned descendant -> session stays running."""
    reg = ProcessRegistry()
    s = _live_session(sid="proc_killverify2")
    s.process.poll.return_value = None  # root still alive
    reg._running[s.id] = s
    kid = MagicMock()
    kid.pid = 424243
    kid.is_running.return_value = True
    kid.status.return_value = "running"
    parent = MagicMock()
    parent.children.return_value = [kid]
    try:
        _, _, save = _paused_registry_calls()
        with patch.object(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda pid: True)), \
             patch.object(ProcessRegistry, "_safe_host_start_time", staticmethod(lambda pid: 777001)), \
             patch("psutil.Process", return_value=parent):
            result = reg.kill_process(s.id)
    finally:
        patch.stopall()
    assert result["status"] != "killed", result
    assert set(result.get("survivors", [])) == {424242, 424243}, result
    assert s.exited is False
    assert s.id in reg._running
    assert s.id not in reg._finished
    save.assert_not_called()


def test_kill_with_dead_tree_still_reports_killed():
    """Full tree death preserves the existing killed contract."""
    reg = ProcessRegistry()
    s = _live_session(sid="proc_killverify3")
    s.process.poll.return_value = -15
    reg._running[s.id] = s
    try:
        _, _, _save = _paused_registry_calls()
        with patch.object(ProcessRegistry, "_host_pid_is_ours", return_value=False), \
             patch("psutil.Process", side_effect=Exception("gone")):
            result = reg.kill_process(s.id)
    finally:
        patch.stopall()
    assert result["status"] == "killed", result
    assert s.exited is True
    assert s.completion_reason == "killed"
    assert s.id not in reg._running
    assert s.id in reg._finished


def _recovered_detached_session(sid="proc_killverify_detached", pid=424242, start=777001):
    """A recovered session: no Popen handle, host-visible PID with a recorded
    fingerprint — the shape `_probe_survivors` reads via ``_detached_host_fate``."""
    return ProcessSession(
        id=sid, command="sleep 999", task_id="t1", started_at=time.time(), detached=True,
        pid=pid, pid_scope="host", host_start_time=start,
    )


def test_probe_counts_live_unverified_root_as_survivor_without_walking():
    """Greptile #534 finding 3: a root whose identity became unprovable (probe
    unreadable) is still ALIVE — fail-closed verification must count it, so the
    kill can never write a killed receipt over a living process. Descendants are
    not walked: after recycling, they would be a stranger's children."""
    reg = ProcessRegistry()
    s = _recovered_detached_session(sid="proc_pv_unverified")
    with patch.object(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda pid: True)), \
         patch.object(ProcessRegistry, "_safe_host_start_time", staticmethod(lambda pid: None)), \
         patch.object(ProcessRegistry, "_live_descendants",
                      side_effect=AssertionError("must not walk an unverified root")):
        assert reg._probe_survivors(s) == [424242]


def test_probe_still_counts_nothing_for_a_gone_root():
    """Finding 3, other side: a positively dead root stays a non-survivor — the
    killed contract is untouched for genuinely dead processes."""
    reg = ProcessRegistry()
    s = _recovered_detached_session(sid="proc_pv_gone")
    with patch.object(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda pid: False)):
        assert reg._probe_survivors(s) == []


def test_kill_never_writes_killed_receipt_when_the_probe_turns_unverified():
    """The full hole: the get() and signal-time probes prove the PID ours, the kill
    leaves it running, and the post-kill probes can no longer read the start time
    (fate flips to unverified). The old verification saw no survivors and booked
    ``killed`` over a live process; now the kill reports incomplete and the session
    stays supervised (t_52020f03, greptile #534 finding 3)."""
    reg = ProcessRegistry()
    s = _recovered_detached_session(sid="proc_killverify_unverified_e2e")
    reg._running[s.id] = s
    reads = []

    def _start_then_unreadable(pid):
        reads.append(pid)
        # read 1: get()'s detached refresh; read 2: _signal_kill's fate (kill goes
        # out). Every post-kill probe reads unverified from then on.
        return 777001 if len(reads) <= 2 else None

    try:
        _t, _c, save = _paused_registry_calls()  # _terminate_host_pid is a no-op there
        with patch.object(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda pid: True)), \
             patch.object(ProcessRegistry, "_safe_host_start_time", staticmethod(_start_then_unreadable)):
            result = reg.kill_process(s.id)
    finally:
        patch.stopall()
    assert result["status"] == "error", result
    assert "Kill incomplete" in result["error"]
    assert result.get("survivors") == [424242], result
    assert result.get("process_running") is True
    assert s.exited is False
    assert s.completion_reason != "killed"
    assert s.id in reg._running
    assert s.id not in reg._finished
    save.assert_not_called()


@pytest.mark.platforms("posix")  # POSIX signal escalation; Windows uses taskkill
@pytest.mark.live_system_guard_bypass  # SIGKILL may target a snapshotted child after it is reparented
def test_escalated_kill_of_sigterm_ignoring_child_reports_killed(tmp_path, monkeypatch):
    """The #115490 scenario itself: a child that ignores SIGTERM is SIGKILLed after the grace
    window, and the verification must give the kernel a moment to reap it — poll() right
    after kill() still says alive, which turned every escalated kill into 'Kill incomplete'."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds", staticmethod(lambda: 0.2))
    monkeypatch.setattr(ProcessRegistry, "_write_checkpoint", lambda self: None)
    reg = ProcessRegistry()
    s = reg.spawn_local("trap '' TERM; sleep 30", cwd=str(tmp_path))
    try:
        time.sleep(0.3)  # let bash install the trap
        result = reg.kill_process(s.id)
    finally:
        with suppress(Exception):
            s.process.kill()
            s.process.wait(timeout=2)
    assert result["status"] == "killed", result
    assert s.completion_reason == "killed"
    assert s.id in reg._finished


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal escalation; Windows uses taskkill")
@pytest.mark.live_system_guard_bypass  # the late children are SIGKILLed after their shell dies
def test_kill_reaps_children_spawned_during_the_grace_window(tmp_path, monkeypatch):
    """The interactive ``bash -lic`` wrapper ignores SIGTERM and keeps running its script
    through the grace window. Children it starts after the kill began must die with it,
    not be reparented to init when the shell is finally SIGKILLed."""
    import psutil

    def _alive(pid):
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ProcessRegistry, "_daemon_term_grace_seconds", staticmethod(lambda: 1.5))
    monkeypatch.setattr(ProcessRegistry, "_write_checkpoint", lambda self: None)
    started, pid_file = tmp_path / "started", tmp_path / "late_pids"
    reg = ProcessRegistry()
    s = reg.spawn_local(
        f"touch {started}; sleep 0.5; for i in 1 2 3; do sleep 30 & echo $! >> {pid_file}; done; wait",
        cwd=str(tmp_path),
    )
    late = []
    try:
        deadline = time.monotonic() + 15  # login-shell startup can be slow under load
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        # Kill once the script runs but before the late children exist.
        result = reg.kill_process(s.id)
        late = [int(p) for p in pid_file.read_text(encoding="utf-8").split()] if pid_file.exists() else []
        settle = time.monotonic() + 5  # SIGKILL lands asynchronously on a loaded box
        while (survivors := [p for p in late if _alive(p)]) and time.monotonic() < settle:
            time.sleep(0.05)
    finally:
        for p in late:
            with suppress(Exception):
                psutil.Process(p).kill()
    assert len(late) == 3, "the shell never spawned its late children"
    assert survivors == [], f"late children orphaned by the kill: {survivors}"
    assert result["status"] == "killed", result
