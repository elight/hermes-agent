"""Workers defer tools.process_registry (import + checkpoint recovery) off the
pre-ready boot path (t_3d306600). The registered process_manage handler is the seam
that pays it back: first call in a worker process recovers once; gateways already
satisfied the one-shot at startup, and non-worker processes never recover from tool
use (that is the import-fence contract: only a runtime owner restores durable state).
"""
import json
import subprocess
import sys
import time

import pytest

from tools.registry import registry
from terminal_backends.process_registry import process_registry
from tools.process_manage_tool import _handle_process


def _registered_call(args):
    entry = registry.get_entry("process_manage")
    return entry.handler(args)


@pytest.fixture
def worker_registry(monkeypatch):
    calls = []

    def fake_recover():
        calls.append(1)
        process_registry._recover_ran = True  # mirrors the real method's one-shot
        return 0

    monkeypatch.setattr(process_registry, "recover_from_checkpoint", fake_recover)
    process_registry._recover_ran = False
    process_registry._jobs_outlive_host = False
    monkeypatch.setattr("agent.runtime_session_store._worker_process", True)
    return calls


def test_registration_wraps_the_handler_for_first_use_recovery():
    entry = registry.get_entry("process_manage")
    assert entry.handler is not _handle_process
    assert getattr(entry.handler, "__wrapped__", None) is _handle_process


def test_first_process_manage_call_in_a_worker_recovers_once(worker_registry):
    calls = worker_registry
    _registered_call({"action": "list"})
    assert calls == [1]
    _registered_call({"action": "list"})
    assert calls == [1]  # one-shot per process, not per call


def test_non_worker_process_never_recovers_from_tool_use(worker_registry):
    calls = worker_registry
    from agent import runtime_session_store
    runtime_session_store._worker_process = False
    try:
        _registered_call({"action": "list"})
    finally:
        runtime_session_store._worker_process = True
    assert calls == []


def test_startup_recovery_satisfies_the_one_shot(worker_registry):
    calls = worker_registry
    process_registry.recover_from_checkpoint()  # gateway startup leg
    assert calls == [1]
    _registered_call({"action": "list"})  # must not double-recover
    assert calls == [1]


@pytest.mark.platforms("linux", "macos")
def test_worker_checkpoint_write_adopts_live_no_log_entries_before_merging(tmp_path, monkeypatch):
    """A worker's first background registration must not delete a foreign live no-log
    entry (the gateway's own job) from processes.json: the read-merge-write keeps only
    handoffs with adoptable logs, so recovery has to precede the write (review round 1,
    finding 2 — on main the worker adopted at boot before any write)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from terminal_backends import process_registry as pr
    checkpoint = tmp_path / "processes.json"
    monkeypatch.setattr(pr, "_checkpoint_path", lambda: checkpoint)
    gateway_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL)
    try:
        entry = {"session_id": "proc_gateway", "command": "gateway-job",
                 "pid": gateway_proc.pid, "pid_scope": "host",
                 "host_start_time": pr.ProcessRegistry._safe_host_start_time(gateway_proc.pid),
                 "started_at": time.time()}  # no output_log: gateway jobs are not logged
        checkpoint.write_text(json.dumps([entry]))
        monkeypatch.setattr("agent.runtime_session_store._worker_process", True)
        worker = pr.ProcessRegistry()  # its table knows only its own (yet) spawn
        worker._write_checkpoint()  # the first background registration write
        ids = {e["session_id"] for e in json.loads(checkpoint.read_text())}
        assert "proc_gateway" in ids, ids
    finally:
        gateway_proc.kill()
        gateway_proc.wait(timeout=10)
