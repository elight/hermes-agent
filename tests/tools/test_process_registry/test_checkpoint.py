"""Checkpoint save/restore (split of t_1d91de9b)."""

import json
import logging
import os
import time
from unittest.mock import patch

from tests.tools.test_process_registry._helpers import _make_session

# =========================================================================
# Checkpoint
# =========================================================================

class TestCheckpoint:
    def test_recover_dead_pid(self, registry, tmp_path):
        checkpoint = tmp_path / "procs.json"
        checkpoint.write_text(json.dumps([{
            "session_id": "proc_dead",
            "command": "sleep 999",
            "pid": 999999999,  # almost certainly not running
            "task_id": "t1",
        }]))
        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint):
            recovered = registry.recover_from_checkpoint()
            assert recovered == 0

    # --- dead-wrapper scope reap goes through the SAME member authorization as
    # the kill path (t_52020f03, greptile #534 finding 5): recovery may not
    # blanket-stop a scope whose members it cannot prove.

    def _dead_wrapper_entry(self):
        return {
            "session_id": "proc_dead_scope",
            "command": "daemonize",
            "pid": 999999999,
            "pid_scope": "host",
            "host_start_time": 123.0,
            "systemd_unit": "hermes-worker-proc_dead_scope.scope",
        }

    def test_recover_dead_wrapper_retries_unreaped_systemd_scope(
        self, registry, tmp_path, monkeypatch
    ):
        """Authorization passes (scope confirmed empty) but the stop fails: the
        entry is retained exactly as before."""
        checkpoint = tmp_path / "procs.json"
        entry = self._dead_wrapper_entry()
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr(registry, "_host_pid_is_ours", lambda *_args: False)
        monkeypatch.setattr(registry, "_is_host_pid_alive", lambda *_args: False)
        monkeypatch.setattr(
            "tools.process_registry_cgroup._read_scope_members", lambda unit: ([], True))

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint), patch(
            "terminal_backends.process_registry_checkpoint._stop_systemd_unit", return_value=False
        ) as stop_unit:
            assert registry.recover_from_checkpoint() == 0

        stop_unit.assert_called_once_with(entry["systemd_unit"])
        assert json.loads(checkpoint.read_text()) == [entry]

    def test_recover_dead_wrapper_drops_reaped_systemd_scope(
        self, registry, tmp_path, monkeypatch
    ):
        """Authorized (confirmed empty) and stopped: entry dropped."""
        checkpoint = tmp_path / "procs.json"
        entry = self._dead_wrapper_entry()
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr(registry, "_host_pid_is_ours", lambda *_args: False)
        monkeypatch.setattr(registry, "_is_host_pid_alive", lambda *_args: False)
        monkeypatch.setattr(
            "tools.process_registry_cgroup._read_scope_members", lambda unit: ([], True))

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint), patch(
            "terminal_backends.process_registry_checkpoint._stop_systemd_unit", return_value=True
        ) as stop_unit:
            assert registry.recover_from_checkpoint() == 0

        stop_unit.assert_called_once_with(entry["systemd_unit"])
        assert json.loads(checkpoint.read_text()) == []

    def test_recover_dead_wrapper_refuses_stop_of_foreign_member_scope(
        self, registry, tmp_path, monkeypatch, caplog
    ):
        """The hole greptile #534-5 found: recovery used to call
        ``_stop_systemd_unit`` directly. A scope still holding members nobody can
        prove this session owns must NOT be stopped; the entry is retained and the
        scope reaper stays the janitor."""
        checkpoint = tmp_path / "procs.json"
        entry = self._dead_wrapper_entry()
        entry["started_at"] = time.time() - 3600
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr(registry, "_host_pid_is_ours", lambda *_args: False)
        monkeypatch.setattr(registry, "_is_host_pid_alive", lambda *_args: False)
        # A live member whose birth cannot be proven inside the session window
        # (the wrapper's death time was never recorded -> no ceiling). Patched on
        # the old shared seam so this test also proves RED on the pre-fix head.
        monkeypatch.setattr(
            "tools.process_registry_cgroup._read_scope_members", lambda unit: ([9001], True))
        monkeypatch.setattr("tools.process_registry_cgroup._pid_alive", lambda p: False)

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint), patch(
            "terminal_backends.process_registry_checkpoint._stop_systemd_unit"
        ) as stop_unit, caplog.at_level(logging.WARNING):
            assert registry.recover_from_checkpoint() == 0

        stop_unit.assert_not_called()  # the stranger inside the cgroup survives
        assert json.loads(checkpoint.read_text()) == [entry]  # retained for the next startup
        assert any(entry["systemd_unit"] in r.getMessage() for r in caplog.records), caplog.text

    def test_recover_dead_wrapper_refuses_stop_on_unreadable_membership(
        self, registry, tmp_path, monkeypatch
    ):
        """Finding 2's recovery twin: unknown membership is unprovable membership —
        recovery must not blanket-stop on the strength of a failed read."""
        checkpoint = tmp_path / "procs.json"
        entry = self._dead_wrapper_entry()
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr(registry, "_host_pid_is_ours", lambda *_args: False)
        monkeypatch.setattr(registry, "_is_host_pid_alive", lambda *_args: False)
        monkeypatch.setattr(
            "tools.process_registry_cgroup._read_scope_members", lambda unit: None)

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint), patch(
            "terminal_backends.process_registry_checkpoint._stop_systemd_unit"
        ) as stop_unit:
            assert registry.recover_from_checkpoint() == 0

        stop_unit.assert_not_called()
        assert json.loads(checkpoint.read_text()) == [entry]

    # --- checkpoint identity backfill must never adopt a stranger's fingerprint
    # (t_52020f03, greptile #534 finding 4).

    def test_recovered_entry_without_fingerprint_is_never_backfilled(
        self, registry, tmp_path, monkeypatch
    ):
        """A legacy checkpoint entry has no fingerprint and its PID is alive as a
        RECYCLED stranger. Recovery adopts it unverified; the next checkpoint write
        must NOT stamp the current holder's start time — that fingerprint would
        certify the stranger as ours and the next kill would signal it."""
        checkpoint = tmp_path / "procs.json"
        entry = {"session_id": "proc_nofp", "command": "sleep 999", "task_id": "t1",
                 "pid": 424242, "pid_scope": "host", "started_at": time.time() - 60}
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr(registry, "_is_host_pid_alive", lambda pid: True)
        monkeypatch.setattr(registry, "_safe_host_start_time", lambda pid: 555001)  # stranger's birth

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint):
            assert registry.recover_from_checkpoint() == 1
            adopted = registry.get("proc_nofp")
            assert adopted is not None and adopted.detached
            assert adopted.host_start_time is None  # adopted as unverified
            registry._write_checkpoint()
            written = json.loads(checkpoint.read_text())
            mine = [e for e in written if e["session_id"] == "proc_nofp"]
            assert mine and mine[0]["host_start_time"] is None
            # fate stays unverified across restarts: the stranger never matches
            assert registry._detached_host_fate(adopted.pid, adopted.host_start_time) == "unverified"

    def test_live_non_detached_session_still_gets_fingerprint_backfill(
        self, registry, tmp_path, monkeypatch
    ):
        """Other side: the backfill keeps working for the sessions it was written
        for — live spawns the registry itself holds, whose PID cannot have been
        recycled behind the Popen handle."""
        checkpoint = tmp_path / "procs.json"
        s = _make_session(sid="proc_legacy")
        s.pid, s.host_start_time = 424242, None
        monkeypatch.setattr(registry, "_safe_host_start_time", lambda pid: 777001)
        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint):
            registry._running[s.id] = s
            registry._write_checkpoint()
            data = json.loads(checkpoint.read_text())
            assert data[0]["host_start_time"] == 777001


    def test_recovery_skips_explicit_sandbox_backed_entries(self, registry, tmp_path):
        checkpoint = tmp_path / "procs.json"
        original = [{
            "session_id": "proc_remote",
            "command": "sleep 999",
            "pid": os.getpid(),
            "task_id": "t1",
            "pid_scope": "sandbox",
        }]
        checkpoint.write_text(json.dumps(original))

        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint):
            recovered = registry.recover_from_checkpoint()
            assert recovered == 0
            assert registry.get("proc_remote") is None

            data = json.loads(checkpoint.read_text())
            assert data == []

    def test_checkpoint_redacts_command_with_inline_secret(self, registry, tmp_path):
        """Issue #77484: the checkpoint file persists raw commands; inline
        credentials (e.g. ``curl -H 'Authorization: Bearer sk-...'``) must be
        redacted before write. Recovery only uses command for display/logging
        (the process is already running), so masking is lossless."""
        checkpoint = tmp_path / "procs.json"
        with patch("terminal_backends.process_registry._checkpoint_path", return_value=checkpoint):
            secret = "sk-secret1234567890"
            command = f"curl -H 'Authorization: Bearer {secret}' http://x"
            s = _make_session(sid="proc_secret", command=command)
            s.pid = 12345
            s.host_start_time = int(time.time())
            registry._running[s.id] = s
            registry._write_checkpoint()

            data = json.loads(checkpoint.read_text())
            assert data[0]["session_id"] == "proc_secret"
            assert secret not in data[0]["command"]
            assert data[0]["command"] != command
