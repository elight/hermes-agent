"""Managed-worker checkpoint recovery runs on first tool use, not at boot (t_3d306600).

A worker booted eagerly importing tools.process_registry (~0.89 s of the pre-ready
chain) solely to adopt the previous admission's background jobs; most workers never
call process_manage. The handler now performs the one-time recovery for worker
processes when the tool is first used. Gateways keep recovering at startup (the
startup call satisfies the one-shot), and non-worker processes (CLI, TUI) never gain
recovery from tool use — their job-ownership semantics stay untouched.
"""
import pytest

from tools.process_registry import _handle_process, process_registry


@pytest.fixture
def worker_registry(monkeypatch):
    """The process-global registry as a worker sees it at first tool use."""
    calls = []

    def fake_recover():
        calls.append(1)
        process_registry._recover_ran = True  # mirrors the real method's one-shot flag
        return 0

    monkeypatch.setattr(process_registry, 'recover_from_checkpoint', fake_recover)
    monkeypatch.setattr(process_registry, '_recover_ran', False)
    monkeypatch.setattr(process_registry, '_jobs_outlive_host', False)
    monkeypatch.setattr('agent.runtime_session_store._worker_process', True)
    return calls


def test_first_process_manage_call_in_a_worker_recovers_once(worker_registry):
    calls = worker_registry
    _handle_process({'action': 'list'})
    assert calls == [1], 'the first use must adopt the previous admission\'s jobs'
    _handle_process({'action': 'list'})
    assert calls == [1], 'recovery is one-shot per process'


def test_non_worker_process_never_recovers_from_tool_use(monkeypatch):
    calls = []
    monkeypatch.setattr(process_registry, 'recover_from_checkpoint',
                        lambda: calls.append(1) or 0)
    monkeypatch.setattr(process_registry, '_recover_ran', False)
    monkeypatch.setattr('agent.runtime_session_store._worker_process', False)
    _handle_process({'action': 'list'})
    assert calls == []


def test_startup_recovery_satisfies_the_one_shot(worker_registry):
    """A process that already ran recovery (gateway startup) must not run it again on
    first tool use: startup calls recover_from_checkpoint directly, which sets the flag."""
    calls = worker_registry
    process_registry.recover_from_checkpoint()
    assert calls == [1]
    _handle_process({'action': 'list'})
    assert calls == [1]
