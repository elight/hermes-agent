"""Workers defer tools.process_registry (import + checkpoint recovery) off the
pre-ready boot path (t_3d306600). The registered process_manage handler is the seam
that pays it back: first call in a worker process recovers once; gateways already
satisfied the one-shot at startup, and non-worker processes never recover from tool
use (that is the import-fence contract: only a runtime owner restores durable state).
"""
import pytest

from tools.registry import registry
from tools.process_registry import _handle_process, process_registry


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
