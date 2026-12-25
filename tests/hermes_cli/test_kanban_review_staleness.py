"""Review staleness warning: dispatcher-side observability for review cards
that wait past the threshold with no reviewer activity (deliverable gate,
card t_e1b48743)."""

import logging
import sqlite3
import time
from pathlib import Path

import pytest

import hermes_cli.kanban_db as kb
import hermes_cli.kanban_db_connect as kbc
import hermes_cli.kanban_review_staleness as staleness

THRESHOLD = 14400  # 4 h, same as the production default


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    staleness._WARNED_AT.clear()
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _in_review(conn, *, reviewer="levi") -> str:
    tid = kb.create_task(conn, title="handoff", assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    _attach(conn, tid)  # satisfy the deliverable gate floor for the handoff
    ok = kb.request_review(
        conn, tid, summary="done my part", reviewer=reviewer, force=True)
    assert ok is True
    return tid


def _attach(conn, tid) -> None:
    conn.execute(
        "INSERT INTO task_attachments (task_id, filename, stored_path, size,"
        " uploaded_by, created_at) VALUES (?, 'x.pdf', '/tmp/x.pdf', 1, 'coder', ?)",
        (tid, int(time.time())),
    )
    conn.commit()


def _age_review_requested(conn, tid, seconds: int) -> None:
    conn.execute(
        "UPDATE task_events SET created_at = created_at - ?"
        " WHERE task_id = ? AND kind = 'review_requested'",
        (seconds, tid),
    )
    conn.commit()


def test_stale_review_warns(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_review_staleness"):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 1
    assert staleness.STALE_TOKEN in caplog.text
    assert tid in caplog.text
    assert "levi" in caplog.text


def test_fresh_review_is_silent(conn, caplog):
    _in_review(conn)
    with caplog.at_level(logging.WARNING):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    assert staleness.STALE_TOKEN not in caplog.text


def test_reviewer_event_clears_staleness(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    kb._append_event(conn, tid, "changes_requested", {"reviewer": "levi"})
    conn.commit()
    with caplog.at_level(logging.WARNING):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    assert staleness.STALE_TOKEN not in caplog.text


def test_reviewer_comment_clears_staleness(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    conn.execute(
        "INSERT INTO task_comments(task_id, author, body, created_at)"
        " VALUES (?, 'levi', 'looking now', ?)",
        (tid, int(time.time())),
    )
    conn.commit()
    with caplog.at_level(logging.WARNING):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    assert staleness.STALE_TOKEN not in caplog.text


def test_non_reviewer_comment_does_not_clear(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    conn.execute(
        "INSERT INTO task_comments(task_id, author, body, created_at)"
        " VALUES (?, 'coder', 'pinging you', ?)",
        (tid, int(time.time())),
    )
    conn.commit()
    with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_review_staleness"):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 1


def test_human_reopen_resets_the_review_clock(conn, caplog):
    # Regression (t_ab9fa6f0): the scanner listed the phantom kind
    # "reopened_review"; the kernel's reopen writes "review_reopened"
    # (kanban_db.reopen_review_task), so the human's reopen never counted
    # as review activity and the aged review_requested warned anyway.
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    kb._append_event(conn, tid, "review_reopened", None)
    conn.commit()
    with caplog.at_level(logging.WARNING):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    assert staleness.STALE_TOKEN not in caplog.text


def test_done_task_is_silent(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    conn.commit()
    with caplog.at_level(logging.WARNING):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    assert staleness.STALE_TOKEN not in caplog.text


def test_warning_dedupes_within_window(conn, caplog):
    tid = _in_review(conn)
    _age_review_requested(conn, tid, THRESHOLD + 60)
    with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_review_staleness"):
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 1
        assert staleness.warn_stale_reviews(conn, THRESHOLD) == 0
    # Count messages, not raw text: the module/logger name contains the token.
    assert sum(staleness.STALE_TOKEN in r.getMessage() for r in caplog.records) == 1


def test_scan_is_failsoft(monkeypatch):
    class Boom:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("locked")

    assert staleness.warn_stale_reviews(Boom()) == 0
