"""A mis-stamped parent end_reason must not brick a canonical session whose child proves the reset link.

t_fcc0463e defect 4 (2026-11-20): an older build stamped a parent's ``end_reason`` as
``tui_close`` while the child carried ``_reset_from=<parent>`` (the real transition was a
session_reset). ``validate_local_lineage`` refused with ``storage_unavailable`` — a
RETRYABLE-looking code for a permanently broken record — and Bot Chat owner recovery was
bricked until an operator edited state.db by hand. The child's ``_reset_from`` IS the
link proof; a parent whose stamp was written by an older/buggier build must not outweigh it.
"""
import json

import pytest

from persistence.authority.bindings import local_session_id
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.local_lineage import validate_local_lineage

PRINCIPAL = "user-1"
# The lineage root must BE the derived local identity (validate checks that first).
ROOT = local_session_id("default", PRINCIPAL, "req-1")


def _store(tmp_path, parent_end_reason, child_model_config):
    from persistence.sqlite.conversation._store.sessions import create_session
    db = StoreHolder(tmp_path / "state.db")
    create_session(db, str(ROOT), "cli")
    create_session(db, "child", "cli")
    conn = db._conn
    conn.execute("UPDATE sessions SET end_reason=? WHERE id=?", (parent_end_reason, str(ROOT)))
    conn.execute("UPDATE sessions SET parent_session_id=?, model_config=? WHERE id='child'",
                 (str(ROOT), child_model_config))
    conn.commit()
    return db


def _receipt():
    # A one-reset lineage: root ends, child proves the reset from the root.
    return {
        "session_id": str(ROOT), "profile_id": "default", "principal_id": PRINCIPAL,
        "request_id": "req-1",
        "lineage": [str(ROOT), "child"],
        "entry": {"session_id": "child"},
    }


@pytest.fixture
def db_factory(tmp_path):
    databases = []
    counter = iter(range(1000))

    def make(parent_end_reason, child_model_config):
        db = _store(tmp_path / f"s{next(counter)}.db", parent_end_reason, child_model_config)
        databases.append(db)
        return db

    yield make
    for db in databases:
        db.close()


def test_misstamped_parent_end_reason_validates_when_the_child_proves_the_reset(db_factory):
    """Parent says tui_close (mis-stamp by an older build), child carries _reset_from=parent:
    the child's proof wins and recovery proceeds instead of a storage_unavailable dead end."""
    db = db_factory("tui_close", json.dumps({"_reset_from": str(ROOT)}))
    assert validate_local_lineage(db._conn, _receipt()) == "child"


def test_session_reset_parent_still_validates_through_the_child_proof(db_factory):
    """Protection: the correctly-stamped reset path keeps validating."""
    db = db_factory("session_reset", json.dumps({"_reset_from": str(ROOT)}))
    assert validate_local_lineage(db._conn, _receipt()) == "child"


def test_parent_ended_another_way_without_a_reset_proof_is_still_refused(db_factory):
    """Protection: leniency is the CHILD's proof, not a free pass for a wrong end_reason.
    Without _reset_from (and no compression chain step) the lineage is still storage_unavailable."""
    db = db_factory("tui_close", json.dumps({"some": "config"}))
    with pytest.raises(AuthorityRefusal):
        validate_local_lineage(db._conn, _receipt())


def test_reset_proof_must_name_this_parent(db_factory):
    """Protection: _reset_from pointing at a different session is not a link."""
    db = db_factory("tui_close", json.dumps({"_reset_from": "someone-else"}))
    with pytest.raises(AuthorityRefusal):
        validate_local_lineage(db._conn, _receipt())
