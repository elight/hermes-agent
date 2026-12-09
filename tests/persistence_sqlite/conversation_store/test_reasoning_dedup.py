"""Storage-side dedup of the (reasoning, reasoning_content) column pair.

Measured live (2026-12-08, t_3e2947b0): the two columns are byte-identical on ~99.998% of rows
that carry reasoning — a pure duplicate of ~330MB per busy profile. The fix is a storage ENCODING:
an equal non-empty pair is stored once (``reasoning`` column kept, ``reasoning_content`` NULL) and
every reader hydrator re-derives the duplicate key, so the dicts consumers see stay byte-identical
to the pre-encoding shape. These tests pin the encode at the single bind site, the decode at the
three hydrators, and the preservation of every asymmetry (DeepSeek/Kimi pads, non-equal pairs,
empty-string pairs).
"""

import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    _serialized_message_row,
    append_message,
    get_messages,
    get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.messages_sql import (
    derive_reasoning_content,
    encode_reasoning_content_columns,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.transcript_repair import _OWNED_COLUMNS

REASONING = "chain of thought " * 400  # a realistic streamed reasoning blob


@pytest.fixture()
def store(tmp_path):
    path = tmp_path / "test_state.db"
    holder = StoreHolder(db_path=path)
    create_session(holder, "s1", "test")
    yield holder, path
    holder.close()


def _columns(path, row_id):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT reasoning, reasoning_content FROM messages WHERE id = ?", (row_id,)
        ).fetchone()


# --------------------------------------------------------------------------- encode

def test_equal_pair_is_stored_once(store):
    holder, path = store
    row_id = append_message(holder, "s1", "assistant", "final", reasoning=REASONING,
                            reasoning_content=REASONING)
    stored_reasoning, stored_rc = _columns(path, row_id)
    assert stored_reasoning == REASONING
    assert stored_rc is None, "the duplicate copy must not be persisted"


def test_non_equal_pair_is_stored_verbatim(store):
    holder, path = store
    row_id = append_message(holder, "s1", "assistant", "final", reasoning=REASONING,
                            reasoning_content="SDK-exposed text")
    assert _columns(path, row_id) == (REASONING, "SDK-exposed text")


def test_thinking_pad_pair_is_stored_verbatim(store):
    """DeepSeek/Kimi pads: a single-space reasoning_content over an empty/absent reasoning.
    Not an equal pair — the pad must survive untouched (it is the whole echo-back contract)."""
    holder, path = store
    padded = append_message(holder, "s1", "assistant", "", reasoning="", reasoning_content=" ")
    blank = append_message(holder, "s1", "assistant", "", reasoning=None, reasoning_content=" ")
    assert _columns(path, padded) == ("", " ")
    assert _columns(path, blank) == (None, " ")


def test_empty_pair_is_not_deduped(store):
    """'' == '' is not worth a reclaim and the empty-string pair is load-bearing for a
    contract test pinning reasoning_content='' round trips (test_messages.py)."""
    holder, path = store
    row_id = append_message(holder, "s1", "assistant", "final", reasoning="", reasoning_content="")
    assert _columns(path, row_id) == ("", "")


# --------------------------------------------------------------------------- decode

def test_conversation_replay_rehydrates_the_duplicate_key(store):
    holder, _ = store
    append_message(holder, "s1", "user", "q")
    append_message(holder, "s1", "assistant", "final", reasoning=REASONING,
                   reasoning_content=REASONING)
    conversation = get_messages_as_conversation(holder, "s1")
    assistant = conversation[-1]
    assert assistant["reasoning"] == REASONING
    assert assistant["reasoning_content"] == REASONING, (
        "the replay dict must carry the reasoning_content carrier exactly as the producer wrote it")


def test_get_messages_dicts_rehydrate(store):
    holder, _ = store
    append_message(holder, "s1", "assistant", "final", reasoning=REASONING,
                   reasoning_content=REASONING)
    rows = get_messages(holder, "s1")
    assistant = rows[-1]
    assert assistant["reasoning_content"] == REASONING


def test_pad_row_replay_shape_is_unchanged(store):
    holder, _ = store
    append_message(holder, "s1", "assistant", "", reasoning=None, reasoning_content=" ")
    assistant = get_messages_as_conversation(holder, "s1")[-1]
    assert assistant.get("reasoning_content") == " "
    assert "reasoning" not in assistant, "the pad must not fabricate reasoning text"


def test_legacy_stored_pair_still_round_trips(store):
    """A row written before the encoding (both columns populated) reads exactly as before."""
    holder, path = store
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, reasoning,"
            " reasoning_content, active) VALUES ('s1', 'assistant', 'legacy', 1.0, ?, ?, 1)",
            (REASONING, REASONING))
    assistant = get_messages_as_conversation(holder, "s1")[-1]
    assert assistant["reasoning"] == REASONING
    assert assistant["reasoning_content"] == REASONING
    assert _columns(path, 1) == (REASONING, REASONING), "reads never mutate storage"


def test_non_assistant_rows_are_never_derived(store):
    holder, _ = store
    append_message(holder, "s1", "tool", "result", reasoning=REASONING, reasoning_content=None)
    row = get_messages(holder, "s1")[-1]
    assert not row.get("reasoning_content"), "derivation is assistant-only"


# --------------------------------------------------------------------------- CAS stability

def test_serialization_of_the_resumed_dict_matches_the_stored_encoded_row(store):
    """The CAS repair compares the serialized live dict against the stored row column-by-column;
    with the write encoding in place a resumed dict must produce ZERO owned-column diffs (no
    spurious rewrite, no re-duplication of the reasoning_content column)."""
    holder, path = store
    row_id = append_message(holder, "s1", "assistant", "final", reasoning=REASONING,
                            reasoning_content=REASONING)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (row_id,)).fetchone()
    live_dict = {"role": "assistant", "content": "final", "reasoning": REASONING,
                 "reasoning_content": REASONING}
    serialized = _serialized_message_row(holder, "s1", live_dict, float(row["timestamp"]))
    owned_diffs = [c for c in _OWNED_COLUMNS if row[c] != serialized[c]]
    assert owned_diffs == [], f"CAS would rewrite on: {owned_diffs}"


# --------------------------------------------------------------------------- helpers

@pytest.mark.parametrize("reasoning,rc,expected", [
    ("same", "same", ("same", None)),
    ("", "", ("", "")),
    (None, None, (None, None)),
    ("a", "b", ("a", "b")),
    (None, " ", (None, " ")),
    ("", " ", ("", " ")),
])
def test_encode_matrix(reasoning, rc, expected):
    assert encode_reasoning_content_columns(reasoning, rc) == expected


@pytest.mark.parametrize("msg,expected_rc", [
    ({"role": "assistant", "reasoning": "r"}, "r"),
    ({"role": "assistant", "reasoning": "r", "reasoning_content": "x"}, "x"),
    ({"role": "assistant", "reasoning": ""}, None),
    ({"role": "assistant", "reasoning_content": " "}, " "),
    ({"role": "user", "reasoning": "r"}, None),
])
def test_derive_matrix(msg, expected_rc):
    derive_reasoning_content(msg)
    assert msg.get("reasoning_content") == expected_rc
