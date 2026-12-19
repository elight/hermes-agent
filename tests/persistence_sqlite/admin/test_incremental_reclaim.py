"""Online reclaim: the maintenance admin's incremental-VACUUM surface on a live store.

``PRAGMA incremental_vacuum`` releases FREE PAGES AT THE END of the file in a single write transaction. Unlike a
full VACUUM it never rewrites the file, so it does not retire the WAL generation a sibling connection holds and
needs no holder gate — the reclaim an auto-maintenance pass can actually run on a multiplexed box. It works only
on a file whose header says INCREMENTAL: on a ``none`` file the method reports None and changes nothing, and the
one-time conversion is a full VACUUM run by a connection carrying the incremental setting (the store's default).
"""

from __future__ import annotations

import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session, delete_session, end_session
from tests.contracts._scopes import MEDIA_ROOT


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    return store.holder()


@pytest.fixture
def admin(backend, scope_a, store):
    return backend.open_store_admin(scope_a, read_only=False)


def _fill(db, session_id, rows=400):
    """One ended session carrying enough message payload to leave a measurable freelist."""
    create_session(db, session_id, "cli")
    for _ in range(rows):
        append_message(db, session_id, "user", "x" * 900)
    end_session(db, session_id, "done")


def test_new_store_is_born_incremental(db, admin):
    """CONTRACT: with no ``database`` config the default auto-vacuum mode is incremental, so every NEW state.db
    can be reclaimed online without ever waiting for a maintenance window."""
    assert admin.auto_vacuum_mode() == "incremental"


def test_incremental_reclaim_shrinks_the_store_while_a_sibling_connection_holds_it(db, store, admin):
    """CONTRACT: after a bulk delete, one reclaim call releases pages while another live store generation holds
    the same file — the holder-blocked situation that makes full VACUUM impossible on a running gateway — and
    the logical size drops by the released pages. No holder scan gates this path."""
    _fill(db, "bulk")
    delete_session(db, "bulk", media_root=MEDIA_ROOT)
    before = admin.logical_size_bytes()
    sibling = StoreHolder(db_path=db.db_path)
    try:
        pages = admin.incremental_reclaim()
    finally:
        sibling.close()
    assert pages > 0, "reclaim must hand back the freed tail pages"
    assert admin.logical_size_bytes() < before


def test_incremental_reclaim_reports_none_on_a_none_file_and_a_full_vacuum_converts(store, db, admin, backend, scope_a):
    """CONTRACT: a pre-existing ``none`` file refuses the online path (None, file untouched — setting the
    connection PRAGMA on it is a documented SQLite no-op) and is converted exactly once by a full VACUUM run
    through a connection with the default incremental setting; after that the online path works."""
    _fill(db, "bulk")
    delete_session(db, "bulk", media_root=MEDIA_ROOT)
    db.close()
    raw = sqlite3.connect(str(db.db_path))
    try:
        raw.execute("PRAGMA auto_vacuum=NONE")
        raw.execute("VACUUM")
    finally:
        raw.close()
    admin2 = backend.open_store_admin(scope_a, read_only=False)
    assert admin2.auto_vacuum_mode() == "none"
    before = admin2.logical_size_bytes()
    assert admin2.incremental_reclaim() is None
    assert admin2.logical_size_bytes() == before
    admin2.vacuum()
    assert admin2.auto_vacuum_mode() == "incremental"
