"""The gateway's client-retry contract at cron submit (kanban t_6798e77f).

``gateway/session_controls.py`` documents ``storage_unavailable`` as the refusal reason
clients retry ("a retrying client must not flood the log" — the gateway rate-limits its
own log for exactly that client). Dec 6 post-reboot, the scheduler's catch-up stampede
hit state.db write contention: ``cron.submit`` refused the Daily Messenger fire with
``storage_unavailable``, ``recover`` proved the fire was never admitted, and cron booked
the occurrence failed in 22 s with zero API calls — no client honoured the contract.

These tests pin the fix: a storage refusal on a *proven* non-admission re-submits after
a bounded in-run backoff, and an exhausted backoff hands the fire to the cross-run
ladder (``cron/unreachable_retry.py`` via ``job['_model_unreachable']``) instead of
consuming the occurrence.
"""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest


class _StoragePeer:
    """Fake gateway connection: refuses ``cron.submit`` with ``submit_refusals`` storage
    errors (None = forever), answers ``cron.recover`` with ``recover_status``, and
    terminals any admitted receipt."""

    def __init__(self, submit_refusals, recover_status='missing'):
        self.submit_refusals = submit_refusals
        self.recover_status = recover_status
        self.calls = []

    async def rpc(self, method, **params):
        from hermes_cli.gateway_client import GatewayRPCError
        self.calls.append((method, params))
        if method == 'cron.submit':
            refused = (self.submit_refusals is None
                       or sum(1 for m, _ in self.calls if m == 'cron.submit') <= self.submit_refusals)
            if refused:
                raise GatewayRPCError('storage_unavailable', 5001, {'reason': 'storage_unavailable'})
            return {'session_id': 'sess-1', 'admission_id': 'adm-1'}
        if method == 'cron.recover':
            if self.recover_status == 'missing':
                return {'status': 'missing', 'result': None}
            return {'status': self.recover_status, 'session_id': 'sess-1', 'admission_id': 'adm-1'}
        if method == 'cron.status':
            return {'status': 'terminal', 'result': [True, 'out', 'the answer', None],
                    'job_flags': {}}
        raise AssertionError(f'unexpected rpc {method}')  # pragma: no cover


def _drive(monkeypatch, peer, job=None, execution_id='fire', slept=None):
    """Run one canonical fire against the fake peer, with the backoff wait recorded
    instead of slept. Returns (result_tuple, slept_delays, job)."""
    from cron import scheduler_authority
    from cron.scheduler_authority import run_canonical_job
    from hermes_cli import gateway_client

    slept = [] if slept is None else slept

    async def record_sleep(delay):
        slept.append(delay)

    @asynccontextmanager
    async def connected():
        yield peer

    monkeypatch.setattr(scheduler_authority, '_retry_sleep', record_sleep)
    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    job = {'id': 'job'} if job is None else job
    return run_canonical_job(job, execution_id=execution_id), slept, job


def _submits(peer):
    return sum(1 for m, _ in peer.calls if m == 'cron.submit')


def _journal(execution_id='fire'):
    from cron.scheduler_authority import journal_path
    return json.loads(journal_path('job', execution_id).read_text(encoding='utf-8-sig'))


def test_storage_refusal_at_submit_resubmits_and_completes(monkeypatch):
    """Two refusals, then the third submit is admitted: the fire delivers, nothing is
    booked failed, and the backoff walked the first two rungs."""
    result, slept, job = _drive(monkeypatch, _StoragePeer(submit_refusals=2))
    success, _output, answer, error = result
    assert success is True and answer == 'the answer' and error is None
    assert slept == [15, 30]  # rungs 1-2 of SUBMIT_RETRY_DELAYS_SECONDS
    assert '_model_unreachable' not in job


def test_storage_backoff_ladder_fits_the_module_constant(monkeypatch):
    """Same fire, refused past every rung: submit runs 1 + len(delays) times with the
    full ladder slept, the failure books with the unchanged bounded error text, and the
    job carries the flag that arms the cross-run 5/15/30-minute re-run."""
    from cron.scheduler_authority import SUBMIT_RETRY_DELAYS_SECONDS
    peer = _StoragePeer(submit_refusals=None)
    result, slept, job = _drive(monkeypatch, peer)
    success, _output, _answer, error = result
    assert success is False
    assert error == 'GatewayRPCError: storage_unavailable'
    assert slept == list(SUBMIT_RETRY_DELAYS_SECONDS)
    assert _submits(peer) == len(SUBMIT_RETRY_DELAYS_SECONDS) + 1
    assert job.get('_model_unreachable') is True
    # The durable journal hands the same flagged job to receipt recovery.
    record = _journal()
    assert record['refusal'][3] == 'GatewayRPCError: storage_unavailable'
    assert record['job']['_model_unreachable'] is True


def test_nonretryable_refusal_books_once_without_backoff(monkeypatch):
    """``permission_denied`` is not the documented retryable code: one submit, no sleep,
    no ladder flag — the failure books exactly as before this change."""
    from hermes_cli.gateway_client import GatewayRPCError

    class _Denied(_StoragePeer):
        async def rpc(self, method, **params):
            self.calls.append((method, params))
            if method == 'cron.submit':
                raise GatewayRPCError('permission_denied')
            return await super().rpc(method, **params)

    peer = _Denied(submit_refusals=None)
    result, slept, job = _drive(monkeypatch, peer)
    assert result[0] is False and result[3] == 'GatewayRPCError: permission_denied'
    assert slept == [] and _submits(peer) == 1
    assert '_model_unreachable' not in job


def test_transport_failure_never_retries_stays_unknown(monkeypatch):
    """A transport disconnect is not a received refusal and its admission is unverifiable:
    it must still raise ``CronExecutionUnknown`` (pause, never re-fire) — the retry loop
    may not swallow ambiguous failures."""
    from cron.scheduler_authority import CronExecutionUnknown
    from hermes_cli import gateway_client

    class _Flaky(_StoragePeer):
        async def rpc(self, method, **params):
            self.calls.append((method, params))
            if method == 'cron.submit':
                raise gateway_client.GatewayClientError('Gateway disconnected')
            return await super().rpc(method, **params)

    peer = _Flaky(submit_refusals=None)
    slept = []
    with pytest.raises(CronExecutionUnknown):
        _drive(monkeypatch, peer, slept=slept)
    assert slept == []
    assert _submits(peer) == 1


def test_refusal_admitted_before_answer_lost_observes_instead_of_retrying(monkeypatch):
    """``recover`` answering ``queued`` proves admission: the fire is observed through
    the recovered receipt — no backoff, no re-submit, even though the refusal class is
    the retryable storage one."""
    peer = _StoragePeer(submit_refusals=None, recover_status='queued')
    result, slept, job = _drive(monkeypatch, peer)
    assert result[0] is True and result[2] == 'the answer'
    assert slept == [] and _submits(peer) == 1
    assert '_model_unreachable' not in job


def test_kill_switch_skips_in_run_backoff_but_hands_off_the_ladder(monkeypatch):
    """``cron.retry_storage_refusal: false``: one submit, no wait — but the proven
    non-admission still flags the fire, because the cross-run lane has its own
    ``cron.retry_unreachable`` switch."""
    from hermes_cli import config as hermes_config

    monkeypatch.setattr(hermes_config, 'load_config', lambda *a, **k: {'cron': {'retry_storage_refusal': False}})
    peer = _StoragePeer(submit_refusals=None)
    result, slept, job = _drive(monkeypatch, peer)
    assert result[0] is False
    assert slept == [] and _submits(peer) == 1
    assert job.get('_model_unreachable') is True


def test_classification_covers_every_storage_shape_and_nothing_else():
    """The retryable class is the gateway's storage family only: the wire code, an
    in-process ``WriterMutexTimeout`` / store failure / store refusal — and NOT the
    ``runtime_draining``-style refusals (retrying into a drain races the shutdown
    fence, and the unknown/pause lane already covers drain interruption)."""
    import sqlite3

    from cron.scheduler_authority import retryable_storage_refusal
    from hermes_cli.gateway_client import GatewayRPCError
    from persistence.core.errors import (AuthorityRefusal, PermanentStoreError, StoreReplaced,
                                         StoreUnavailable, TransientStoreError)
    from persistence.sqlite._state.write import WriterMutexTimeout

    assert retryable_storage_refusal(GatewayRPCError('storage_unavailable', 5001, {'reason': 'storage_unavailable'}))
    assert retryable_storage_refusal(WriterMutexTimeout('database is locked'))
    assert isinstance(WriterMutexTimeout('x'), sqlite3.Error)  # the wire mapping's own basis
    assert retryable_storage_refusal(AuthorityRefusal('storage_unavailable'))
    assert retryable_storage_refusal(TransientStoreError('t'))
    assert retryable_storage_refusal(PermanentStoreError('p'))
    assert retryable_storage_refusal(StoreUnavailable('u'))
    assert retryable_storage_refusal(StoreReplaced('r'))
    assert not retryable_storage_refusal(GatewayRPCError('runtime_draining'))
    assert not retryable_storage_refusal(GatewayRPCError('session_busy'))
    assert not retryable_storage_refusal(AuthorityRefusal('runtime_draining'))
    assert not retryable_storage_refusal(ValueError('boom'))


def test_retry_switch_defaults_on_and_tracks_its_own_key():
    from cron.scheduler_authority import storage_retry_enabled

    assert storage_retry_enabled({}) is True
    assert storage_retry_enabled({'cron': {}}) is True
    assert storage_retry_enabled({'cron': {'retry_storage_refusal': True}}) is True
    assert storage_retry_enabled({'cron': {'retry_unreachable': False}}) is True  # the ladder's own switch
    assert storage_retry_enabled({'cron': {'retry_storage_refusal': False}}) is False
