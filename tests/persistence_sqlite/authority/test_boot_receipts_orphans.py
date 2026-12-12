"""The boot receipt query drops orphan receipts and nothing else (incident t_62245e41).

The old SQL LEFT JOINed sessions and tested ``s.ended_at IS NULL``: a missing target row (a DELETED
session) read as open, so its receipt was resurrected into every boot and retried forever. The new
predicate drops EXACTLY receipts whose target is decided but whose row is gone — open rows,
compression catch-up, unsettled admissions, stored viewer closes and undecided (undecodable)
receipts keep identical semantics between the two queries.
"""
import json

from persistence.sqlite.authority._admission_store import admit_session_input
from persistence.sqlite.authority._local import _BOOT_RECEIPTS_SQL
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.retirement import VIEWER_CLOSE_PREFIX
from persistence.sqlite.conversation._store.sessions import create_session, end_session

#: The query as shipped through cd0ecb58, kept verbatim as the behavioural baseline.
_OLD_BOOT_RECEIPTS_SQL = (
    "SELECT m.key FROM state_meta m LEFT JOIN sessions s "
    "ON s.id = CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.entry.session_id') END "
    "WHERE m.key LIKE ? AND (s.ended_at IS NULL OR s.end_reason = 'compression' "
    "OR EXISTS (SELECT 1 FROM session_admissions a WHERE a.target_session_id = substr(m.key, ?) "
    "AND a.status IN ('queued','started','unknown')) "
    "OR EXISTS (SELECT 1 FROM state_meta c WHERE c.key = ? || substr(m.key, ?)))")


def _receipt(sid):
    return json.dumps({'entry': {'session_id': sid}})


def _seed(db):
    create_session(db, 'b-open', source='cli')
    create_session(db, 'b-comp', source='cli')
    create_session(db, 'b-queue', source='cli')
    create_session(db, 'b-close', source='cli')
    create_session(db, 'b-ended', source='cli')
    end_session(db, 'b-comp', 'compression')
    end_session(db, 'b-queue', 'user_exit')
    end_session(db, 'b-close', 'user_exit')
    end_session(db, 'b-ended', 'user_exit')
    epoch = begin_runtime_epoch(db, instance_id='owner')
    admit_session_input(db, epoch=epoch, principal_id='human', session_id='b-queue',
                        request_id='b-queue-in', payload={'text': 'unsettled'})
    rows = [(POLICY_PREFIX + sid, _receipt(sid)) for sid in
            ('b-open', 'b-comp', 'b-queue', 'b-close', 'b-ended', 'b-dead')]
    rows.append((POLICY_PREFIX + 'b-mal', 'not json'))
    rows.append((VIEWER_CLOSE_PREFIX + 'b-close', '{}'))

    def insert(conn):
        conn.executemany('INSERT INTO state_meta(key,value) VALUES(?,?)', rows)
    db._execute_write(insert)


def _boot_ids(db, sql):
    start = len(POLICY_PREFIX) + 1
    with db._read_ctx() as conn:
        return {row[0][start - 1:] for row in conn.execute(
            sql, (POLICY_PREFIX + '%', start, VIEWER_CLOSE_PREFIX, start))}


def test_boot_query_change_drops_only_orphan_receipts(backend, scope_a):
    db = backend.open(scope_a).holder()
    _seed(db)
    old, new = _boot_ids(db, _OLD_BOOT_RECEIPTS_SQL), _boot_ids(db, _BOOT_RECEIPTS_SQL)
    # The orphan (a deleted session's receipt, target row gone) is the ONLY semantic change.
    assert old - new == {'b-dead'}
    assert new <= old
    # Every legitimate clause survives unchanged in both queries.
    assert {'b-open', 'b-comp', 'b-queue', 'b-close', 'b-mal'} <= new
    assert 'b-ended' not in old | new
