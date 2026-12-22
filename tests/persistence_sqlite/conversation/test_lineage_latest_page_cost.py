"""The newest page of a rotated lineage does not run the whole-lineage read (upstream #164919, card 8916).

Opening a chat reads the compression lineage (``get_messages(..., include_compacted=True, latest=True,
include_ancestors=True)``). That read ran the display dedupe over every row of every segment before
keeping one page, so a 34-segment chat took seconds per page and a burst of opens held the gateway's
default executor for minutes. The latest page is now read from the newest segments only
(``lineage_tail``), and it must still be the page the whole-lineage read cuts.

Port of upstream 32ca0c45/5e0384bc's cost test, adapted to this tree: the legacy ``get_messages`` arm is
walked by offset, while the canonical ``transcript_paging.get_messages_page`` arm also covers durable
cursors and tool previews.
"""

from contextlib import contextmanager

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.conversation.messages import TranscriptView
from persistence.sqlite.conversation._store import lineage_tail
from persistence.sqlite.conversation._store.compression import publish_compression_child
from persistence.sqlite.conversation._store.messages import (
    append_messages_batch,
    deactivate_message,
    get_messages,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.transcript_paging import get_messages_page

SEGMENTS = 6
TIP_ROWS = 40
CARRIED = 3
PAGE = 15


def _seed(db: StoreHolder, ancestor_rows: int) -> str:
    """A ``SEGMENTS``-segment rotated lineage: *ancestor_rows* messages per earlier segment, ``TIP_ROWS`` in the tip."""
    clock = 1_780_000_000.0
    sid = "seg-00"
    create_session(db, sid, source="desktop")
    for seg in range(SEGMENTS):
        rows = []
        for i in range(TIP_ROWS if seg == SEGMENTS - 1 else ancestor_rows):
            clock += 1.0
            rows.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"s{seg} m{i} " + "x" * 300,
                         "timestamp": clock})
        append_messages_batch(db, sid, rows)
        if seg == SEGMENTS - 1:
            return sid
        child = f"seg-{seg + 1:02d}"
        tail = db._read_all("SELECT role, content, timestamp, message_uid FROM messages WHERE session_id = ? "
                            "ORDER BY id DESC LIMIT ?", (sid, CARRIED))
        publish_compression_child(db, parent_session_id=sid, child_session_id=child, source="desktop",
                                  messages=[dict(row) for row in reversed(tail)], require_compression_lease=False)
        sid = child
    return sid


def _page(db: StoreHolder, tip: str, offset: int = 0) -> list[dict]:
    return get_messages(db, tip, include_compacted=True, limit=PAGE, latest=True,
                        offset=offset, include_ancestors=True)


def _whole(db: StoreHolder, tip: str) -> list[dict]:
    return get_messages(db, tip, include_compacted=True, include_ancestors=True)


def _vm_steps(db: StoreHolder, read) -> int:
    """SQLite VM instructions *read* spends."""
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    borrow = db._read_ctx

    @contextmanager
    def counted_read(*, reopen: bool = True, pooled_only: bool = False):
        with borrow(reopen=reopen, pooled_only=pooled_only) as conn:
            conn.set_progress_handler(tick, 1)
            try:
                yield conn
            finally:
                conn.set_progress_handler(None, 0)

    db._read_ctx = counted_read  # type: ignore[method-assign]
    try:
        read()
    finally:
        del db._read_ctx
    return steps


@pytest.fixture
def lineage(tmp_path):
    db = StoreHolder(tmp_path / "long.db")
    try:
        yield db, _seed(db, 400)
    finally:
        db.close()


def test_latest_page_does_not_run_the_whole_lineage_read(lineage):
    db, tip = lineage

    def latest_page():
        rows = _page(db, tip)
        assert len(rows) == PAGE

    whole = _vm_steps(db, lambda: _whole(db, tip))
    # The earlier segments are probed for shared timestamps and uids only, never read and deduped.
    assert _vm_steps(db, latest_page) < 0.5 * whole


def test_canonical_latest_page_does_not_run_the_whole_lineage_read(lineage):
    db, tip = lineage

    def canonical_page():
        rows, _has_more, _next_cursor = get_messages_page(
            db, tip, view=TranscriptView.DISPLAY, limit=PAGE, latest=True,
            include_ancestors=True, with_pagination=False,
        )
        assert len(rows) == PAGE

    def canonical_whole():
        get_messages_page(
            db, tip, view=TranscriptView.DISPLAY, include_ancestors=True, with_pagination=False,
        )

    whole = _vm_steps(db, canonical_whole)
    assert _vm_steps(db, canonical_page) < 0.5 * whole


def test_canonical_latest_page_preserves_whole_lineage_cursor(lineage, monkeypatch):
    db, tip = lineage

    def read_page():
        return get_messages_page(
            db, tip, view=TranscriptView.DISPLAY, limit=PAGE, latest=True,
            include_ancestors=True, with_pagination=True,
        )

    original = lineage_tail.read_lineage_tail_page
    calls = []
    results = []

    def spy(*args, **kwargs):
        calls.append(kwargs)
        result = original(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", spy)
    fast = read_page()
    assert calls
    assert results[-1] is not None
    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", lambda *_args, **_kwargs: None)
    whole = read_page()
    assert fast[0] == whole[0]
    assert fast[1] == whole[1] is True
    assert fast[2] is not None and whole[2] is not None
    assert fast[2].encode() == whole[2].encode()


def test_canonical_cursor_page_uses_tail_fast_path(lineage, monkeypatch):
    db, tip = lineage

    def read_page(before_cursor=None):
        return get_messages_page(
            db, tip, view=TranscriptView.DISPLAY, limit=PAGE, latest=True,
            include_ancestors=True, before_cursor=before_cursor, with_pagination=True,
        )

    original = lineage_tail.read_lineage_tail_page
    calls = []
    results = []

    def spy(*args, **kwargs):
        calls.append(kwargs)
        result = original(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", spy)
    first = read_page()
    assert first[2] is not None
    assert results[-1] is not None
    calls.clear()
    fast = read_page(first[2])
    assert calls
    assert results[-1] is not None
    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", lambda *_args, **_kwargs: None)
    whole = read_page(first[2])
    assert fast[0] == whole[0]
    assert fast[1] == whole[1]
    assert fast[2] is not None and whole[2] is not None
    assert fast[2].encode() == whole[2].encode()


def test_canonical_latest_page_keeps_tool_preview_reread(lineage, monkeypatch):
    db, tip = lineage
    timestamp = db._read_one("SELECT MAX(timestamp) FROM messages")[0] + 1.0
    append_messages_batch(db, tip, [{
        "role": "tool", "content": "Z" * 10000 + "PREVIEW_TAIL", "tool_name": "terminal",
        "tool_call_id": "lineage-preview", "timestamp": timestamp,
    }])

    def read_page():
        return get_messages_page(
            db, tip, view=TranscriptView.DISPLAY, limit=PAGE, latest=True,
            include_ancestors=True, tool_preview_chars=32, with_pagination=False,
        )

    original = lineage_tail.read_lineage_tail_page
    calls = []
    results = []

    def spy(*args, **kwargs):
        calls.append(kwargs)
        result = original(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", spy)
    fast = read_page()
    assert calls
    assert results[-1] is not None
    monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", lambda *_args, **_kwargs: None)
    whole = read_page()
    assert fast == whole
    assert any(row.get("content_truncated") for row in fast[0])


def test_offset_walk_from_the_tip_is_the_whole_lineage_display(lineage):
    db, tip = lineage
    whole = _whole(db, tip)
    assert len(whole) == (SEGMENTS - 1) * 400 + TIP_ROWS
    walked, offset = [], 0
    while True:
        rows = _page(db, tip, offset)
        walked = rows + walked  # latest pages are chronological inside the page
        if len(rows) < PAGE:
            break
        offset += PAGE
    assert [(row["id"], row["content"]) for row in walked] == [(row["id"], row["content"]) for row in whole]


def _uid(db: StoreHolder, content: str) -> str:
    return db._read_one("SELECT message_uid FROM messages WHERE content = ?", (content,))[0]


def _carrier_on_a_parent_uid(db: StoreHolder) -> None:
    """A summary carrier holding its parent message's uid, with its own timestamp: it folds onto that row."""
    append_messages_batch(db, "child", [
        {"role": "user", "content": "wrapped", "timestamp": 102.0, "message_uid": _uid(db, "original"),
         "_compressed_summary": True},
        {"role": "assistant", "content": "child3", "timestamp": 103.0}])


def _copies_of_a_rewound_row(db: StoreHolder) -> None:
    """Two copies of a rewound row's uid: both messages take its durable id, and a copy in the tip
    stands for a parent-timestamped original."""
    append_messages_batch(db, "child", [{"role": "user", "content": "rewound", "timestamp": 102.0}])
    uid = _uid(db, "rewound")
    deactivate_message(db, "child", db._read_one("SELECT id FROM messages WHERE content = 'rewound'", ())[0])
    append_messages_batch(db, "child", [
        {"role": "assistant", "content": "older copy", "timestamp": 100.0, "message_uid": uid},
        *({"role": "user", "content": f"between {n}", "timestamp": 103.0 + n} for n in range(3)),
        {"role": "assistant", "content": "newer copy", "timestamp": 106.0, "message_uid": uid},
        {"role": "user", "content": "newest", "timestamp": 107.0}])


def _walk(db: StoreHolder) -> list:
    pages, offset = [], 0
    while True:
        rows = get_messages(db, "child", include_compacted=True, limit=2, latest=True,
                            offset=offset, include_ancestors=True)
        pages.append([row["content"] for row in rows])
        if len(rows) < 2 or len(pages) > 8:  # a page that stops stepping back never ends the walk
            return pages
        offset += 2


def _canonical_walk(db: StoreHolder) -> list:
    pages, cursor = [], None
    while True:
        rows, has_more, cursor = get_messages_page(
            db, "child", view=TranscriptView.DISPLAY, limit=2, latest=True,
            include_ancestors=True, before_cursor=cursor,
        )
        pages.append(([row["content"] for row in rows], has_more, cursor and cursor.encode()))
        if not has_more or len(pages) > 8:  # a cursor that steps back never ends the walk
            return pages


@pytest.mark.parametrize("reader", ["legacy", "canonical"])
@pytest.mark.parametrize("shape", [_carrier_on_a_parent_uid, _copies_of_a_rewound_row])
def test_a_latest_page_walk_is_the_whole_lineage_reads_walk(tmp_path, monkeypatch, shape, reader):
    """Rows the whole-lineage dedupe links across segments by uid, or by a durable id, not by a timestamp."""
    db = StoreHolder(tmp_path / "lineage.db")
    try:
        create_session(db, "parent", source="desktop")
        append_messages_batch(db, "parent", [{"role": "user", "content": "original", "timestamp": 100.0}])
        publish_compression_child(db, parent_session_id="parent", child_session_id="child", source="desktop",
                                  messages=[{"role": "assistant", "content": "child1", "timestamp": 101.0}],
                                  require_compression_lease=False)
        shape(db)
        walk = _canonical_walk if reader == "canonical" else _walk
        walked = walk(db)
        monkeypatch.setattr(lineage_tail, "read_lineage_tail_page", lambda *_args, **_kwargs: None)
        assert walked == walk(db)
    finally:
        db.close()
