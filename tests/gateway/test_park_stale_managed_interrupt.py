"""A park racing a managed worker's settle must not crash the profile teardown.

Incident (hermes VM, Dec 5, gateway pid 86522): ``hermes -p code-monkey gateway stop`` wrote the
park marker, then ``_unserve_profile`` -> ``_retire_profile_authority`` -> ``stop_authority_work``
-> ``stop_authority_turns(in_process=True)`` crashed with
``TypeError: ManagedWorker.interrupt() takes 1 positional argument but 2 were given``. A managed
session adopts its *worker handle* (not an agent) in ``authority.adopted``; ``execute_managed``'s
finally pops the worker from ``_managed_workers`` before settlement clears the execution stamp and
the adopted entry, so the in-process loop handed the half-dead handle to ``request_hard_interrupt``
— which passed a message positionally to the then zero-arg ``ManagedWorker.interrupt``. The
TypeError killed the control-socket ack AND every watcher retry (same call), so the parked profile
stayed served forever: the operator's "host drops it on its next rescan" confirmation was false.

#165 fixed the ABI: ``ManagedWorker.interrupt(message=None, *, tool_reason=None)`` latches the
Stop through ``control({'type': 'stop'})`` and absorbs ``AuthorityRefusal`` (backpressure has
already latched; a closed worker has nothing left to stop). The contract therefore is: a settling
managed handle IS turn work the teardown must signal, not skip. The forward fix (t_879893b0)
deletes the blanket ``isinstance(agent, ManagedWorker): continue`` skip PR #151 merged, which had
neutered that latch and stalled the drain (unserved never confirmed).
"""
from types import SimpleNamespace

from gateway.run_runtime import stop_authority_turns
from gateway.session_managed_worker import ManagedWorker


class _Proc:
    """The child-handle shape ``ManagedWorker`` holds. Its pipe-owning threads never start in
    this test, so the streams are never touched; ``control`` only latches and queues."""

    pid = 4242
    stdin = stdout = stderr = None
    returncode = None


def _settling_handle():
    """Exactly what a settling managed session adopts: a real worker already popped from
    ``_managed_workers`` while its turn task is still settling (the #165 fixture shape)."""
    return ManagedWorker(_Proc())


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


def test_retire_during_managed_settle_signals_the_worker_handle():
    """The stale window: popped from ``_managed_workers``, still stamped and adopted.

    The #165 contract: the teardown reaches the settling handle with the Stop — the handle
    latches it (``stop`` set, ``stopped_at`` stamped, the control frame queued) and nothing
    raises. Skipping it here is what stalled the drain and left the profile served.
    """
    handle = _settling_handle()
    authority = _authority(sid='s', generation=7, adopted={'s': (7, handle)})

    signalled = stop_authority_turns(authority, in_process=True, reason='gateway restart')

    assert signalled == 1, 'the settling managed handle is turn work the Stop must reach'
    assert handle.stop.is_set() and handle.stopped_at is not None, 'the settling turn was never stopped'
    assert handle.commands.get_nowait() == {'type': 'stop'}
    assert authority.pending_stops == {}, 'the live handle was signalled directly; no latch owed to a future adopt'


def test_reconcile_retry_after_a_raced_park_converges():
    """The watcher retried the un-serve every cycle and each retry re-raised the same TypeError;
    under the #165 contract repeated retires just re-signal the handle — the Stop stays latched,
    nothing raises, so the retry reaches the real teardown."""
    handle = _settling_handle()
    authority = _authority(sid='s', generation=3, adopted={'s': (3, handle)})

    for _ in range(3):  # watcher cycles
        assert stop_authority_turns(authority, in_process=True, reason='gateway restart') == 1

    assert handle.stop.is_set() and handle.stopped_at is not None, 'the Stop did not stay latched across retires'
    frames = []
    while not handle.commands.empty():
        frames.append(handle.commands.get_nowait())
    assert frames == [{'type': 'stop'}] * 3, 'every retry cycle re-signalled the settling handle'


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
    """The adopted-AGENT path must keep working unchanged."""
    agent = _ModernAgent()
    authority = _authority(sid='s', generation=11, adopted={'s': (11, agent)})

    signalled = stop_authority_turns(authority, in_process=True, reason='gateway restart')

    assert agent.calls == [('Profile stopping', 'gateway shutdown')]
    assert signalled == 1
