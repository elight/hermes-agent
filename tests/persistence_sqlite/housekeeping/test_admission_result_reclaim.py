"""The admission-result leak (ADR-284 leak 1): a settled admission's stored result is the exact-retry
replay fence, so it is kept for the retry horizon and then reclaimed — never at settlement (that would
break the retry of a just-finished turn), and never left forever (that grew 0.5 GB on the fleet).

The reclaim runs inside the prune transaction like the tombstone reclaim, stamps the age at the
terminal transition (``session_admissions.settled_at``), and also drops orphaned result keys (no live
admission row and no tombstone: pre-tombstone residue or a torn reclaim).
"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from gateway.session_results import admission_result
from tests.persistence_sqlite.conftest import store_for
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.authority._admission_store import (
    admit_session_input, cancel_session_input, claim_session_input, settle_session_input)
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.terminal import RESULT_PREFIX
from persistence.sqlite.housekeeping._retirement import reclaim_terminal_results

_HORIZON = 7 * 86400


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    return store.holder()


def _settle_with_result(holder, epoch, sid, request_id, text='charge card'):
    admit_session_input(holder, epoch=epoch, principal_id='api', session_id=sid,
                        request_id=request_id, payload={'text': text})
    row = claim_session_input(holder, epoch=epoch, session_id=sid)
    settle_session_input(holder, epoch=epoch, admission_id=row['admission_id'],
                         generation=row['generation'], outcome='completed',
                         result={'result': {'final_response': 'done'}, 'usage': {}})
    return row['admission_id']


def _columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def test_settling_stamps_settled_at_and_a_queued_row_has_none(db):
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    admit_session_input(db, epoch=epoch, principal_id='api', session_id='s',
                        request_id='r0', payload={'text': 'first'})
    row = claim_session_input(db, epoch=epoch, session_id='s')
    with db._read_ctx() as conn:
        assert conn.execute('SELECT settled_at FROM session_admissions WHERE status!=\'terminal\' '
                            'AND settled_at IS NOT NULL').fetchone() is None
    settle_session_input(db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                         outcome='completed', result={'result': {'final_response': 'ok'}, 'usage': {}})
    with db._read_ctx() as conn:
        stamped = conn.execute('SELECT settled_at FROM session_admissions WHERE admission_id=?',
                               (row['admission_id'],)).fetchone()[0]
    assert stamped is not None and abs(stamped - time.time()) < 60


def test_cancel_stamps_settled_at(db):
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    admit_session_input(db, epoch=epoch, principal_id='api', session_id='s',
                        request_id='r1', payload={'text': 'queued tick'})
    with db._read_ctx() as conn:
        admission_id = conn.execute('SELECT admission_id FROM session_admissions').fetchone()[0]
    cancel_session_input(db, epoch=epoch, admission_id=admission_id)
    with db._read_ctx() as conn:
        row = conn.execute('SELECT status, settled_at FROM session_admissions WHERE admission_id=?',
                           (admission_id,)).fetchone()
    assert row['status'] == 'terminal' and row['settled_at'] is not None


def test_the_result_replays_within_the_horizon(store, db):
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    admission_id = _settle_with_result(db, epoch, 's', 'r1')
    # CONTRACT: within the horizon the stored result is still the exact-retry answer.
    stored = admission_result(store, admission_id)
    assert stored is not None and stored['result']['final_response'] == 'done'


def test_the_result_is_reclaimed_after_the_horizon(store, db, tmp_path):
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    settled_at = time.time() - 8 * 86400
    with pytest.MonkeyPatch.context() as clock:
        clock.setattr(time, 'time', lambda: settled_at)
        admission_id = _settle_with_result(db, epoch, 's', 'r1')
    assert store.state_meta.get(RESULT_PREFIX + admission_id) is not None
    store.maintenance.prune_sessions(older_than_days=90, media_root=str(tmp_path))
    # CONTRACT: after the horizon the key is gone but the terminal admission row stays (identity fence).
    assert store.state_meta.get(RESULT_PREFIX + admission_id) is None
    with db._read_ctx() as conn:
        status = conn.execute('SELECT status FROM session_admissions WHERE admission_id=?',
                              (admission_id,)).fetchone()[0]
    assert status == 'terminal'
    assert admission_result(store, admission_id) is None


def test_a_result_younger_than_the_horizon_survives_the_prune(store, db, tmp_path):
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    admission_id = _settle_with_result(db, epoch, 's', 'r1')
    store.maintenance.prune_sessions(older_than_days=90, media_root=str(tmp_path))
    assert store.state_meta.get(RESULT_PREFIX + admission_id) is not None


def test_an_orphan_result_key_is_reclaimed_without_waiting(store, db, tmp_path):
    store.state_meta.set(RESULT_PREFIX + 'gone-long-ago', json.dumps({'result': {}}))
    store.maintenance.prune_sessions(older_than_days=90, media_root=str(tmp_path))
    # CONTRACT: a result key with neither a live admission nor a tombstone is residue; it goes on
    # sight (an exact retry can never reach it — the admission lookup fails first).
    assert store.state_meta.get(RESULT_PREFIX + 'gone-long-ago') is None


def test_a_tombstoned_result_within_the_horizon_is_left_to_the_tombstone_reclaim(store, db, tmp_path):
    """A deleted session's compacted result rides its ADMISSION tombstone: the age sweep must skip
    keys that have a tombstone, or the fence reclaim's own horizon contract moves."""
    epoch = begin_runtime_epoch(db, instance_id='boot')
    create_session(db, 's', 'api_server')
    admission_id = _settle_with_result(db, epoch, 's', 'r1')
    holder_key = RESULT_PREFIX + admission_id
    db._execute_write(lambda conn: conn.execute(
        'INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        ('gateway.terminal_admission.v1.' + admission_id,
         json.dumps({'admission_id': admission_id, 'principal_id': 'api',
                     'target_session_id': 's', 'request_id': 'r1', 'retired_at': time.time()}))))
    db._execute_write(lambda conn: reclaim_terminal_results(conn, older_than=0))
    assert store.state_meta.get(holder_key) is not None


def test_upgrade_adds_age_columns_and_backfills_existing_terminal_rows(backend, scope_a):
    """A pre-34 store lands the age columns and ages unknown-time rows from the upgrade, never earlier."""
    seed = backend.open(scope_a)
    holder = seed.holder()
    epoch = begin_runtime_epoch(holder, instance_id='boot')
    create_session(holder, 's', 'api_server')
    admit_session_input(holder, epoch=epoch, principal_id='api', session_id='s',
                        request_id='r1', payload={'text': 'hi'})
    row = claim_session_input(holder, epoch=epoch, session_id='s')
    settle_session_input(holder, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                         outcome='completed', result={'result': {'final_response': 'done'}, 'usage': {}})
    admit_session_input(holder, epoch=epoch, principal_id='api', session_id='s',
                        request_id='r2', payload={'text': 'stay queued'})
    path = store_for(scope_a)
    backend.close()  # release the store before rewriting the file behind it
    conn = sqlite3.connect(path)
    conn.executescript(
        "UPDATE schema_version SET version = 33;"
        "DROP INDEX IF EXISTS session_admissions_terminal_settled;"
        "ALTER TABLE session_admissions DROP COLUMN settled_at;"
        "ALTER TABLE worker_receipts DROP COLUMN created_at;")
    conn.commit()
    conn.close()
    fresh = SQLiteBackend({scope_a.hermes_home_key: path})
    try:
        reopened = fresh.open(scope_a)
        reopened.maintenance.count_prune_matches()  # open is lazy: force the schema init before probing the file
        assert 'settled_at' in _columns(path, 'session_admissions')
        assert 'created_at' in _columns(path, 'worker_receipts')
        with sqlite3.connect(path) as probe:
            assert probe.execute('SELECT version FROM schema_version').fetchone()[0] >= 34
            settled = probe.execute(
                'SELECT settled_at FROM session_admissions WHERE status=\'terminal\'').fetchall()
            assert settled and all(row[0] is not None and row[0] <= time.time() for row in settled)
            queued = probe.execute(
                'SELECT COUNT(*) FROM session_admissions WHERE status!=\'terminal\' '
                'AND settled_at IS NOT NULL').fetchone()[0]
            assert queued == 0
        # Backfilled rows are not reclaim candidates until a full horizon after the upgrade.
        reopened.maintenance.prune_sessions(older_than_days=90, media_root='/tmp')
        assert reopened.state_meta.get(RESULT_PREFIX + row['admission_id']) is not None
    finally:
        fresh.close()
