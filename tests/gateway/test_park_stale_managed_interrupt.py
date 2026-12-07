"""A park racing a managed worker's settle must not crash the profile teardown.

Incident (hermes VM, Dec 5, gateway pid 86522): ``hermes -p code-monkey gateway stop`` wrote the
park marker, then ``_unserve_profile`` -> ``_retire_profile_authority`` -> ``stop_authority_work``
-> ``stop_authority_turns(in_process=True)`` crashed with
``TypeError: ManagedWorker.interrupt() takes 1 positional argument but 2 were given``. A managed
session adopts its *worker handle* (not an agent) in ``authority.adopted``; ``execute_managed``'s
finally pops the worker from ``_managed_workers`` before settlement clears the execution stamp and
the adopted entry, so the in-process loop handed the half-dead handle to ``request_hard_interrupt``
— which passes a message positionally to the zero-arg ``ManagedWorker.interrupt``. The TypeError
killed the control-socket ack AND every watcher retry (same call), so the parked profile stayed
served forever: the operator's "host drops it on its next rescan" confirmation was false.
"""
from types import SimpleNamespace

from gateway.run_runtime import stop_authority_turns
from gateway.session_managed_worker import ManagedWorker


class _Handle:
    """Uninitialised ManagedWorker instance: exactly what a settling managed session adopts."""

    @staticmethod
    def make():
        return ManagedWorker.__new__(ManagedWorker)


class _LiveWorker:
    """A live managed worker as the first loop sees it: stop arrives as a control frame."""

    def __init__(self):
        import threading

        self.closed = threading.Event()
        self.stop = threading.Event()
        self.stops = []
        self.stop_cause = None

    def control(self, frame):
        self.stops.append(frame)


class _ModernAgent:
    def __init__(self):
        self.calls = []

    def hard_interrupt(self, message=None, *, tool_reason=None):
        self.calls.append((message, tool_reason))


def _authority(*, sid, generation, adopted=None, workers=None, running=None):
    live = SimpleNamespace(
        event_stream=SimpleNamespace(
            execution={'execution_generation': generation} if generation is not None else {}
        ),
        route=f'route-{sid}',
    )
    return SimpleNamespace(
        sessions={sid: live},
        adopted=dict(adopted or {}),
        _managed_workers=dict(workers or {}),
        _managed_spawning={},
        pending_stops={},
        runner=SimpleNamespace(_running_agents=dict(running or {})),
    )


def test_retire_during_managed_settle_does_not_interrupt_the_worker_handle():
    """The stale window: popped from ``_managed_workers``, still stamped and adopted.

    The handle is closing (its Stop was the turn itself finishing); the teardown must ignore it,
    never re-signal it and never latch a stop against a generation that already settled.
    """
    handle = _Handle.make()
    authority = _authority(sid='s', generation=7, adopted={'s': (7, handle)})

    signalled = stop_authority_turns(authority, in_process=True, reason='gateway restart')

    assert signalled == 0, 'a settling managed handle is not owner work the stop can reach'
    assert authority.pending_stops == {}, 'a settled generation must not be latched against the next turn'


def test_reconcile_retry_after_a_raced_park_converges():
    """The watcher retried the un-serve every cycle and each retry re-raised the same TypeError;
    the same state must now be harmless repeatedly, so the retry reaches the real teardown."""
    handle = _Handle.make()
    authority = _authority(sid='s', generation=3, adopted={'s': (3, handle)})

    for _ in range(3):  # watcher cycles
        stop_authority_turns(authority, in_process=True, reason='gateway restart')


def test_live_managed_worker_still_receives_the_control_stop():
    """The guard must not swallow the ordinary managed Stop: a live worker is signalled exactly
    once, through its control frame, and the in-process loop skips its session."""
    worker = _LiveWorker()
    authority = _authority(sid='s', generation=9, adopted={'s': (9, worker)}, workers={'s': worker})

    signalled = stop_authority_turns(authority, in_process=True, reason='gateway restart')

    assert worker.stops == [{'type': 'stop'}]
    assert worker.stop_cause == 'gateway restart'
    assert signalled == 1


def test_executing_in_process_agent_still_receives_the_hard_interrupt():
    """The adopted-AGENT path (the reason line 369 exists) must keep working unchanged."""
    agent = _ModernAgent()
    authority = _authority(sid='s', generation=11, adopted={'s': (11, agent)})

    signalled = stop_authority_turns(authority, in_process=True, reason='gateway restart')

    assert agent.calls == [('Profile stopping', 'gateway shutdown')]
    assert signalled == 1
