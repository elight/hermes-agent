"""Unserving a profile stops and joins its running turns before ownership is released.

Cancelling the drain task alone leaves the turn's executor thread calling tools and writing
history after ``gateway.lock`` and the store handles are released. Retirement must Stop the
turn, wait for its thread (the admission settles), claim no successor, and report a turn that
outlives the deadline so the caller keeps the reservation."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway import run_runtime
from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_contract import SessionActor, SessionRef, Submission
from tests.fixtures.storage_seed import seed_session
from tests.waiting import async_wait_until
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes

ACTOR = SessionActor('human', 'owned', frozenset({'session:submit', 'session:control'}), 'cli')
REF = SessionRef('owned', 's')


class _Agent:
    """Blocks its executor thread until interrupted (or released), like a turn in a model call."""

    def __init__(self, honours_stop=True):
        self.honours_stop = honours_stop
        self.stopped = threading.Event()
        self.release = threading.Event()
        self.started = threading.Event()
        self.writes_after_return = []

    def hard_interrupt(self, message=None, *, tool_reason=None):
        if self.honours_stop:
            self.stopped.set()

    def run(self):
        self.started.set()
        while not (self.stopped.is_set() or self.release.is_set()):
            self.stopped.wait(.01)
        return {'final_response': '', 'interrupted': True, 'messages': []}


def _authority(tmp_path, agent):
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'test')
    epoch = db.runtime.begin_epoch(instance_id='owner')
    runner = SimpleNamespace(_draining=False, config=SimpleNamespace(multiplex_profiles=False),
                             _adapter_for_source=lambda source: None, _running_agents={})
    authority = SessionAuthority(runner, profile_id='owned', instance_id='owner', epoch=epoch,
                                 persistence=db)
    authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='human'), 'route')
    returned = threading.Event()

    async def execute(authority, ref, row):
        # The in-process turn: its agent is registered for the route and runs in an executor thread.
        runner._running_agents['route'] = agent
        try:
            result = await asyncio.get_running_loop().run_in_executor(None, agent.run)
        finally:
            runner._running_agents.pop('route', None)
        returned.set()
        authority.pending_results[row['admission_id']] = {'result': result, 'usage': {}}
        return ''
    return db, authority, execute, returned


@pytest.mark.asyncio
@pytest.mark.parametrize('honours_stop', [True, False])
async def test_unserve_stops_and_joins_the_running_turn_before_release(tmp_path, monkeypatch, honours_stop):
    from gateway import session_finite
    agent = _Agent(honours_stop=honours_stop)
    db, authority, execute, returned = _authority(tmp_path, agent)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(run_runtime, 'TURN_SETTLE_SECONDS', 1.0, raising=False)
    monkeypatch.setattr('gateway.session_cron.unbind_owner', lambda authority: None)
    try:
        with db:
            await authority.submit(ACTOR, Submission(request_id='running', ref=REF, payload={'text': 'a'}, intent='queue'))
            await authority.submit(ACTOR, Submission(request_id='follower', ref=REF, payload={'text': 'b'}, intent='queue'))
            await asyncio.wait_for(asyncio.to_thread(agent.started.wait, 5), 6)

            retired = await run_runtime._retire_profile_authority(authority)

            # Nothing of the old turn may run once retirement reports the profile releasable.
            if honours_stop:
                assert returned.is_set() and agent.stopped.is_set(), 'turn thread outlived retirement'
                assert retired is True
                rows = {r.request_id: r for r in db.admissions.list(session_id='s', pending_only=False)}
                assert rows['running'].status == 'terminal' and rows['running'].outcome == 'interrupted'
                assert rows['follower'].status == 'queued', rows  # no successor claimed after Stop
            else:
                # The thread is still in its call: the caller must keep gateway.lock and the store.
                assert retired is False and not returned.is_set()
    finally:
        agent.release.set()
        if agent.started.is_set():  # the released turn hands its result back before the store closes
            await async_wait_until(returned.is_set, timeout=10, what='turn returned')
        db.close()


class _RoomService:
    """Like the hosted runtime's stop: never interrupts the accepted member turn, and its room
    thread cannot finish until that turn has returned."""

    def __init__(self, returned):
        self.returned = returned

    def stop(self, *, timeout):
        return self.returned.wait(min(timeout, 1.5))


class _Proc:
    """The child-handle shape ``ManagedWorker`` holds. Its pipe-owning threads never start in
    this test, so the streams are never touched; ``control`` only latches and queues."""

    pid = 4242
    stdin = stdout = stderr = None
    returncode = None


def _managed_worker():
    from gateway.session_managed_worker import ManagedWorker
    return ManagedWorker(_Proc())


def test_managed_worker_interrupt_honours_the_hard_interrupt_arity():
    """Card t_960da3ad: ``request_hard_interrupt`` calls ``interrupt(message, tool_reason=...)``;
    ``ManagedWorker.interrupt`` took only ``self``, so un-serving a profile with an in-flight
    managed turn died with TypeError. It must reach the real interruption path (the Stop latch and
    its queued control frame), not swallow the request."""
    from agent.interrupt_compat import request_hard_interrupt
    worker = _managed_worker()
    assert request_hard_interrupt(worker, 'Profile stopping', tool_reason='gateway shutdown') is True
    assert worker.stop.is_set() and worker.stopped_at is not None
    assert worker.commands.get_nowait() == {'type': 'stop'}
    # The legacy message-less Stop (adopt_agent's pending stop, SessionAuthority.interrupt) still works.
    fresh = _managed_worker()
    assert request_hard_interrupt(fresh) is True
    assert fresh.stop.is_set()


def test_managed_worker_interrupt_never_breaks_teardown_on_a_lost_worker():
    """A worker already closed has nothing left to stop: ``interrupt`` routes the Stop, absorbs the
    refusal, and must not turn a child that died mid-retirement into a teardown exception."""
    from agent.interrupt_compat import request_hard_interrupt
    worker = _managed_worker()
    worker.closed.set()
    assert request_hard_interrupt(worker, 'Profile stopping', tool_reason='gateway shutdown') is True


@pytest.mark.asyncio
async def test_unserve_with_an_in_flight_managed_worker_confirms_unserved(tmp_path, monkeypatch):
    """The live crash (gateway.log 2026-12-05 19:52:34/19:55:53 UTC): ``execute_managed``'s finally
    pops the worker from ``_managed_workers`` while the drain task still settles, so the next
    ``join_authority_work`` pass finds the session's adopted agent being the ``ManagedWorker`` and
    hard-interrupts it — the arity TypeError made ``_retire_profile_authority`` raise instead of
    retiring, and the control socket answered an error instead of a confirmed unserved
    (``unserve_profile_runtime`` reports exactly this boolean)."""
    from gateway import session_finite
    db, authority, _, _ = _authority(tmp_path, None)  # the managed execute below replaces the in-process one
    worker = _managed_worker()
    returned = threading.Event()

    async def execute(authority, ref, row):
        # The real execute_managed shape: the worker is adopted for the turn, and the registry pop
        # (its finally) happens while THIS task — the one retirement joins — is still running.
        authority._managed_workers = {ref.session_id: worker}
        authority.adopt_agent(ref.session_id, row['generation'], worker)
        authority._managed_workers.pop(ref.session_id)
        await worker.stop.wait()  # the real turn settles on the Stop the child acknowledges
        returned.set()
        authority.pending_results[row['admission_id']] = {
            'result': {'final_response': '', 'interrupted': True, 'messages': []}, 'usage': {}}
        return ''

    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(run_runtime, 'TURN_SETTLE_SECONDS', 1.0, raising=False)
    monkeypatch.setattr('gateway.session_cron.unbind_owner', lambda authority: None)
    try:
        with db:
            await authority.submit(ACTOR, Submission(request_id='running', ref=REF, payload={'text': 'a'}, intent='queue'))
            # Deterministically enter the crashed state before retiring: adopted worker, already
            # popped from the registry, the session still executing this task.
            await async_wait_until(lambda: authority.adopted.get('s') is not None, timeout=6, what='worker adopted')

            retired = await run_runtime._retire_profile_authority(authority)

            assert retired is True, 'the unserve answer must be the confirmed release, not an error'
            assert worker.stop.is_set() and worker.stopped_at is not None, 'the worker turn was never interrupted'
            assert returned.is_set(), 'the turn outlived the confirmed unserved'
    finally:
        worker.stop.set()  # a turn left waiting on Stop (RED) returns before the store closes
        if authority.sessions['s'].task is not None:
            await asyncio.wait_for(asyncio.gather(authority.sessions['s'].task, return_exceptions=True), 10)
        db.close()


@pytest.mark.asyncio
async def test_retire_stops_the_turn_a_hosted_room_stop_waits_for(tmp_path, monkeypatch):
    from gateway import session_finite
    agent = _Agent()
    db, authority, execute, returned = _authority(tmp_path, agent)
    authority.hosted_room_service = _RoomService(returned)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(run_runtime, 'TURN_SETTLE_SECONDS', 1.0, raising=False)
    monkeypatch.setattr('gateway.session_cron.unbind_owner', lambda authority: None)
    try:
        with db:
            await authority.submit(ACTOR, Submission(request_id='running', ref=REF, payload={'text': 'a'}, intent='queue'))
            await asyncio.wait_for(asyncio.to_thread(agent.started.wait, 5), 6)

            retired = await run_runtime._retire_profile_authority(authority)

            assert agent.stopped.is_set(), 'the room stop failed before the turn was ever told to stop'
            assert retired is True and returned.is_set()
    finally:
        agent.release.set()
        if agent.started.is_set():  # the released turn hands its result back before the store closes
            await async_wait_until(returned.is_set, timeout=10, what='turn returned')
        db.close()
