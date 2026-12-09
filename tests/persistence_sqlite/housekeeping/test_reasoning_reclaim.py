"""Guarded reclaim of the duplicate reasoning_content column copies (t_3e2947b0).

The reclaim is the migration twin of the write encoding (test_reasoning_dedup.py): it NULLs the
``reasoning_content`` column exactly where the encoder would have stored NULL, so pre-change rows
reach the same encoded shape. It is destructive-by-contract (it rewrites rows) but LOSSLESS:
the reader hydrators re-derive the duplicate key from ``reasoning``. It must never run without an
explicit opt-in — these tests pin dry-run-by-default, the exact dedup predicate (pads and
non-equal pairs untouched), idempotence, batch walking, and byte-for-byte dict parity across the
reclaim.
"""

import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.admin import SQLiteStoreAdmin
from persistence.sqlite.conversation._store.messages import (
    append_message,
    get_messages,
    get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.housekeeping.reasoning_reclaim import (
    estimate_reasoning_duplicates,
    reclaim_reasoning_duplicates,
)

BLOB = "detailed reasoning " * 300
OTHER = "a different carrier text"


@pytest.fixture()
def seeded(tmp_path):
    """One store with the full shape matrix, seeded through the PUBLIC append paths
    (raw INSERTs would skip the write encoding and mis-pin the predicate)."""
    path = tmp_path / "test_state.db"
    holder = StoreHolder(db_path=path)
    create_session(holder, "s1", "test")
    create_session(holder, "s2", "test")
    rows = {}
    rows["equal_a"] = append_message(holder, "s1", "assistant", "a", reasoning=BLOB,
                                     reasoning_content=BLOB)
    rows["non_equal"] = append_message(holder, "s1", "assistant", "b", reasoning=BLOB,
                                       reasoning_content=OTHER)
    rows["pad"] = append_message(holder, "s1", "assistant", "", reasoning=None,
                                 reasoning_content=" ")
    rows["empty_pair"] = append_message(holder, "s1", "assistant", "c", reasoning="",
                                        reasoning_content="")
    rows["user"] = append_message(holder, "s2", "user", "hello")
    # Legacy rows (pre-encoding writers): both columns populated, inserted outside the store.
    with sqlite3.connect(path) as conn:
        rows["legacy_equal"] = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, reasoning,"
            " reasoning_content, active) VALUES ('s2', 'assistant', 'd', 2.0, ?, ?, 1)",
            (BLOB, BLOB)).lastrowid
        rows["legacy_rc_only"] = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, reasoning,"
            " reasoning_content, active) VALUES ('s2', 'assistant', 'e', 3.0, NULL, 'rc only', 1)",
            ).lastrowid
        rows["legacy_tool_equal"] = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, reasoning,"
            " reasoning_content, active) VALUES ('s2', 'tool', 'f', 4.0, ?, ?, 1)",
            (BLOB, BLOB)).lastrowid
        conn.commit()
    yield path, rows
    holder.close()


def _columns(path, row_id):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT reasoning, reasoning_content FROM messages WHERE id = ?", (row_id,)
        ).fetchone()


def _all_columns(path):
    with sqlite3.connect(path) as conn:
        return {row[0]: row[1:] for row in conn.execute(
            "SELECT id, reasoning, reasoning_content FROM messages ORDER BY id")}


# --------------------------------------------------------------------------- estimate / dry-run

def test_estimate_counts_only_equal_nonempty_pairs(seeded):
    path, rows = seeded
    # New-build writes already land encoded: only the legacy row is a candidate here.
    estimate = estimate_reasoning_duplicates(path)
    assert estimate.rows == 1
    assert estimate.bytes == len(BLOB.encode("utf-8"))
    assert estimate.min_id == rows["legacy_equal"]


def test_dry_run_is_the_default_and_mutates_nothing(seeded):
    path, _ = seeded
    before = _all_columns(path)
    result = reclaim_reasoning_duplicates(path)  # dry_run defaults True
    assert result.dry_run is True
    assert result.rows_reclaimed == 0
    assert _all_columns(path) == before


# --------------------------------------------------------------------------- apply

def test_apply_nulls_exactly_the_equal_pairs(seeded):
    path, rows = seeded
    result = reclaim_reasoning_duplicates(path, dry_run=False)
    assert result.rows_reclaimed == 1
    assert result.bytes_reclaimed == len(BLOB.encode("utf-8"))
    assert result.dry_run is False
    # Equal pair -> duplicate column NULLed, canonical column intact.
    assert _columns(path, rows["legacy_equal"]) == (BLOB, None)
    # Every asymmetry untouched:
    assert _columns(path, rows["non_equal"]) == (BLOB, OTHER)
    assert _columns(path, rows["pad"]) == (None, " ")
    assert _columns(path, rows["empty_pair"]) == ("", "")
    assert _columns(path, rows["user"]) == (None, None)
    assert _columns(path, rows["legacy_rc_only"]) == (None, "rc only")
    # Non-assistant rows are outside the encoding: readers never restore a carrier there,
    # so NULLing one would destroy the only copy. The equal pair must survive verbatim.
    assert _columns(path, rows["legacy_tool_equal"]) == (BLOB, BLOB)


def test_non_assistant_equal_pair_survives_reclaim_with_reader_parity(seeded):
    """The defect the assistant-only predicate pins: a tool row's equal pair has NO restore
    surface, so the reclaim must leave it alone — columns AND every reader dict unchanged."""
    path, rows = seeded
    estimate = estimate_reasoning_duplicates(path)
    assert estimate.rows == 1 and estimate.min_id != rows["legacy_tool_equal"], \
        "the estimate must count only the assistant legacy row"
    holder = StoreHolder(db_path=path)
    before = get_messages(holder, "s2")
    holder.close()
    reclaim_reasoning_duplicates(path, dry_run=False)
    assert _columns(path, rows["legacy_tool_equal"]) == (BLOB, BLOB)
    holder = StoreHolder(db_path=path)
    after = get_messages(holder, "s2")
    holder.close()
    tool_dicts = [m for m in after if m.get("role") == "tool" and m.get("reasoning_content") is not None]
    assert tool_dicts and all(m["reasoning_content"] == BLOB for m in tool_dicts), \
        "the browse/export carrier on the tool row must survive the reclaim"
    assert after == before


def test_reclaim_is_idempotent(seeded):
    path, _ = seeded
    reclaim_reasoning_duplicates(path, dry_run=False)
    second = reclaim_reasoning_duplicates(path, dry_run=False)
    assert second.rows_reclaimed == 0
    assert second.bytes_reclaimed == 0


def test_batch_rows_walks_the_whole_table(seeded):
    path, rows = seeded
    # Seed many equal-pair legacy rows across both sessions, then reclaim in tiny batches.
    with sqlite3.connect(path) as conn:
        for i in range(25):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, reasoning,"
                " reasoning_content, active) VALUES (?, 'assistant', ?, ?, ?, ?, 1)",
                ("s1" if i % 2 else "s2", f"row{i}", 10.0 + i, f"r{i}" * 50, f"r{i}" * 50))
        conn.commit()
    result = reclaim_reasoning_duplicates(path, dry_run=False, batch_rows=4)
    assert result.rows_reclaimed == 26  # 25 seeded + the fixture legacy row
    assert result.batches >= 7
    fixture_ids = set(rows.values())
    for row_id, (reasoning, rc) in _all_columns(path).items():
        if row_id in fixture_ids:
            continue
        assert rc is None and reasoning, f"row {row_id} escaped the batch walk"


def test_encoded_and_reclaimed_shapes_agree(seeded):
    """The reclaim predicate and the write encoder must agree byte-for-byte: for the same
    (reasoning, reasoning_content) input, a pre-change row after reclaim has the SAME column
    shape as a post-change row written directly."""
    path, rows = seeded
    holder = StoreHolder(db_path=path)
    new_row = append_message(holder, "s1", "assistant", "d", reasoning=BLOB,
                             reasoning_content=BLOB)
    encoded_shape = _columns(path, new_row)
    reclaim_reasoning_duplicates(path, dry_run=False)
    legacy_shape = _columns(path, rows["legacy_equal"])
    holder.close()
    assert legacy_shape == encoded_shape == (BLOB, None)


def test_readers_see_identical_dicts_across_the_reclaim(seeded):
    """The whole point: reclamation is invisible to every reader hydrator."""
    path, _ = seeded
    holder = StoreHolder(db_path=path)
    conversation_before = get_messages_as_conversation(holder, "s1") + \
        get_messages_as_conversation(holder, "s2")
    messages_before = get_messages(holder, "s1") + get_messages(holder, "s2")
    holder.close()

    reclaim_reasoning_duplicates(path, dry_run=False)

    holder = StoreHolder(db_path=path)
    conversation_after = get_messages_as_conversation(holder, "s1") + \
        get_messages_as_conversation(holder, "s2")
    messages_after = get_messages(holder, "s1") + get_messages(holder, "s2")
    holder.close()
    assert conversation_after == conversation_before
    assert messages_after == messages_before


def test_transcript_revision_bumps_notify_caches(seeded):
    """The payload UPDATE fires messages_transcript_revision_update: caches keyed on the
    transcript revision must be invalidated, not silently served stale."""
    path, _ = seeded
    with sqlite3.connect(path) as conn:
        before = dict(conn.execute("SELECT id, transcript_revision FROM sessions"))
    reclaim_reasoning_duplicates(path, dry_run=False)
    with sqlite3.connect(path) as conn:
        after = dict(conn.execute("SELECT id, transcript_revision FROM sessions"))
    assert after["s2"] > before["s2"], "session holding the reclaimed row must bump"
    assert after["s1"] == before["s1"], "sessions with nothing to reclaim must not churn"


# --------------------------------------------------------------------------- StoreAdmin surface

def test_admin_verbs_carry_the_reclaim_on_the_contract(seeded):
    """``hermes sessions reclaim-reasoning`` drives these StoreAdmin verbs (the CLI never reaches
    into persistence.sqlite): dict results keyed for the print, the same predicate as the module
    functions, and a finished store that reclaims 0 rows on the next pass."""
    path, rows = seeded
    admin = SQLiteStoreAdmin(path)
    blob_bytes = len(BLOB.encode("utf-8"))
    estimate = admin.estimate_reasoning_duplicates()
    assert estimate == {"rows": 1, "bytes": blob_bytes,
                        "min_id": rows["legacy_equal"], "max_id": rows["legacy_equal"]}
    result = admin.reclaim_reasoning_duplicates(batch_rows=1)
    assert result == {"rows_reclaimed": 1, "bytes_reclaimed": blob_bytes, "batches": 1}
    assert admin.estimate_reasoning_duplicates() == {"rows": 0, "bytes": 0, "min_id": None, "max_id": None}
    assert _columns(path, rows["legacy_equal"]) == (BLOB, None)
    assert _columns(path, rows["non_equal"]) == (BLOB, OTHER), "the contract must share the predicate"
