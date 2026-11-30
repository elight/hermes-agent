"""``sessions delete`` retires the whole private footprint of the row (incident t_62245e41).

A delete used to remove the ``sessions`` row while leaving the legacy adoption key
(``gateway.local_legacy.v1:<id>``) behind, and kanban subscriptions (``kanban_notify_subs``) pointed
at the dead chat forever: the notifier could never deliver to it and the wake path refused it every
tick. A delete now removes the receipts/legacy keys with the row, and ``after_sessions_removed``
purges the subscriptions of every removed id from every live board."""
import json
from pathlib import Path

import pytest

from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.local_migration import LEGACY_PREFIX
from persistence.sqlite.conversation._store.sessions import delete_session, get_session
from tests.contracts._scopes import MEDIA_ROOT
from tests.persistence_sqlite.housekeeping._local_session import _local_session


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


def _meta_keys(db, like):
    with db._read_ctx() as conn:
        return [row[0] for row in conn.execute('SELECT key FROM state_meta WHERE key LIKE ?', (like,))]


def test_delete_removes_receipt_and_legacy_key_with_the_row(store, tmp_path):
    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id='owner')
    sid = _local_session(db, epoch, tmp_path)
    # The pre-migration binding a legacy adoption carried for this row; seed a valid one the way
    # the migration wrote it (fields matching the receipt).
    legacy = {'session_id': sid, 'profile_id': 'profile', 'principal_id': 'human', 'legacy_session_id': sid}
    db._execute_write(lambda c: c.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                                          (LEGACY_PREFIX + sid, json.dumps(legacy))))
    assert get_session(db, sid) is not None
    assert _meta_keys(db, POLICY_PREFIX + '%') and _meta_keys(db, LEGACY_PREFIX + '%')
    assert delete_session(db, sid, media_root=MEDIA_ROOT) == (sid,)
    assert get_session(db, sid) is None
    # No receipt or legacy binding keyed to the deleted id survives: nothing for a boot scan to
    # resurrect, nothing for an adoption scan to refuse on. The scoped terminal tombstone stays.
    assert _meta_keys(db, f'{POLICY_PREFIX}%') == []
    assert _meta_keys(db, f'{LEGACY_PREFIX}%') == []
    assert _meta_keys(db, 'gateway.retired_session.v1.%') == [f'gateway.retired_session.v1.{sid}']


def test_after_sessions_removed_purges_notify_subs_from_every_board(store, tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_boards as kbb
    from hermes_cli import kanban_db_notify as kbn
    from session_retention import after_sessions_removed

    # An isolated kanban home so the sweep only ever touches this test's boards.
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    kbb.create_board('alpha')

    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id='owner')
    sid = _local_session(db, epoch, tmp_path)

    # Subscriptions on the dead chat across BOTH boards and two platforms, plus a live chat that
    # must survive on each.
    for board in (None, 'alpha'):
        conn = kbc.connect(board=board)
        task = kb.create_task(conn, title='cascade probe', assignee='w')
        kbn.add_notify_sub(conn, task_id=task, platform='tui', chat_id=sid)
        kbn.add_notify_sub(conn, task_id=task, platform='telegram', chat_id=sid, thread_id='7')
        kbn.add_notify_sub(conn, task_id=task, platform='telegram', chat_id='chat-live')

    removed = delete_session(db, sid, media_root=MEDIA_ROOT)
    after_sessions_removed(store, home, removed, reason='delete')

    for board in (None, 'alpha'):
        conn = kbc.connect(board=board)
        rows = conn.execute('SELECT chat_id FROM kanban_notify_subs').fetchall()
        assert [r[0] for r in rows] == ['chat-live']
