"""The receipts timestamp (ADR-284 leak 2): ``worker_receipts`` had no age at all, so no one — engine
or ops — could bound the table (542,419 rows / 116 MB on the root store). A write stamps
``created_at``; the maintenance verb ``reclaim_aged_receipts`` sweeps receipts of *terminal*
executions older than ``sessions.receipts_retention_days`` (default one retry horizon; 0 = never).

Receipts of live (registered/running) executions are never touched: their replay semantics depend
on the rows. Unknown-age rows (the pre-upgrade backfill) age from the upgrade, never earlier.
"""
from __future__ import annotations

import time

import pytest

from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.workers._executions import register_worker_execution
from persistence.sqlite.workers._receipt import apply_worker_receipt


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    return store.holder()


_NOOP = lambda holder, conn, session_id, payload: {'ok': True}  # receipt handler


@pytest.fixture
def finished(db):
    """One execution that finished (terminal) with two receipts, and one that is still live.

    Registration is one live worker per session (``worker_states`` refuses a second), so the
    terminal execution is finished and closed out before the live one is registered."""
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 'parent', 'kanban')
    register_worker_execution(db, epoch=epoch, execution_id='done', session_id='parent',
                              generation=0, kind='compute', adoption_secret='***')
    apply_worker_receipt(db, epoch=epoch, execution_id='done', session_id='parent',
                         generation=0, sequence=1, operation='op', payload={},
                         handlers={'op': _NOOP})
    apply_worker_receipt(db, epoch=epoch, execution_id='done', session_id='parent', generation=0,
                         sequence=2, operation='execution.finish', payload={},
                         handlers={'execution.finish': _NOOP})
    register_worker_execution(db, epoch=epoch, execution_id='live', session_id='parent',
                              generation=0, kind='compute', adoption_secret='***')
    apply_worker_receipt(db, epoch=epoch, execution_id='live', session_id='parent',
                         generation=0, sequence=1, operation='op', payload={},
                         handlers={'op': _NOOP})
    return epoch


def _receipt_rows(db):
    with db._read_ctx() as conn:
        return {row['execution_id']: row['n'] for row in conn.execute(
            'SELECT execution_id, COUNT(*) AS n FROM worker_receipts GROUP BY execution_id')}


def test_a_written_receipt_carries_an_age(db, finished):
    with db._read_ctx() as conn:
        ages = [row[0] for row in conn.execute('SELECT created_at FROM worker_receipts')]
    assert ages and all(age and abs(age - time.time()) < 60 for age in ages)


def _backdate_receipts(db, execution_id, age_s):
    db._execute_write(lambda conn: conn.execute(
        'UPDATE worker_receipts SET created_at = ? WHERE execution_id = ?', (time.time() - age_s, execution_id)))


def test_reclaim_deletes_only_aged_receipts_of_terminal_executions(store, db, finished):
    _backdate_receipts(db, 'done', 8 * 86400)
    _backdate_receipts(db, 'live', 8 * 86400)
    # CONTRACT: terminal at the horizon means the replay fence is spent; a live execution keeps its rows.
    assert store.maintenance.reclaim_aged_receipts(retention_days=7) == 2
    assert _receipt_rows(db) == {'live': 1}


def test_a_fresh_terminal_receipt_survives_the_default_horizon(store, db, finished):
    assert store.maintenance.reclaim_aged_receipts(retention_days=7) == 0
    assert _receipt_rows(db) == {'done': 2, 'live': 1}


def test_zero_means_never_and_touches_nothing(store, db, finished):
    _backdate_receipts(db, 'done', 365 * 86400)
    assert store.maintenance.reclaim_aged_receipts(retention_days=0) == 0
    assert _receipt_rows(db) == {'done': 2, 'live': 1}
