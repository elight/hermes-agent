"""Shared board-enumeration cache for the TUI kanban notification poller (t_61cb279e).

Under busy-fleet load every live session carries one ``tui-notif-poller`` thread, and each
5 s tick re-enumerates the identical board set: ``list_boards`` (one ``board.json`` read per
board) plus a ``Path.resolve`` per board. A ``py-spy record --gil`` capture taken during a
stall episode (8h fleet window follow-up, 2026-12-08) attributed ~40% of the poller family's
GIL-held time to that enumeration, and the poller family to ~1/3 of the interpreter's total
busy GIL — the request path then queues behind it (``/api/status`` p50 measured 2.3 s at 26
sessions).

The fix shares ONE enumeration across all pollers for a TTL window. Event claims stay
per-session and per-tick; only *which boards exist* is cached, so its staleness is bounded by
the TTL. These tests pin the cache behaviour, its key (boards root + pinned DB env), and the
bounded staleness semantics.
"""

from unittest.mock import patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from tui_gateway import server

# The poller bodies are rebound onto tui_gateway.server (method_ctx.bind_module), so the
# server copies are the authoritative ones: its globals dict is what the rebound functions
# read, including the TTL constant patched below.
from tui_gateway.server import (
    _clear_notif_board_enum_cache,
    _collect_kanban_notifications,
)

SESSION_KEY = "tui-session-key-enum-cache"


@pytest.fixture(autouse=True)
def _fresh_enum_cache():
    _clear_notif_board_enum_cache()
    yield
    _clear_notif_board_enum_cache()


def _session(key: str = SESSION_KEY) -> dict:
    return {"session_key": key}


def _subscribed_done_task(board: str | None = None) -> str:
    conn = kbc.connect(board=board)
    try:
        tid = kb.create_task(conn, title="enum-cache task", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform="tui", chat_id=SESSION_KEY)
        kb.complete_task(
            conn, tid, summary="done on " + (board or "default"), force=True
        )
        return tid
    finally:
        conn.close()


class TestBoardEnumCache:
    def test_repeated_poll_within_ttl_enumerates_boards_once(self):
        _subscribed_done_task()
        # Long TTL so the FIRST collect's schema-init latency cannot age the entry out
        # before the second collect; the semantics under test (one refresh per window)
        # are unchanged.
        with (
            patch.object(server, "_KANBAN_BOARD_ENUM_TTL_S", 3600.0),
            patch.object(kb, "list_boards", wraps=kb.list_boards) as spy,
        ):
            first = _collect_kanban_notifications(_session())
            second = _collect_kanban_notifications(_session())
        assert len(first) == 1 and len(second) == 0  # event claimed exactly once
        assert spy.call_count == 1  # second tick rode the cache

    def test_new_board_is_invisible_within_ttl_and_visible_after(self):
        # TTL patched BEFORE the cold refresh so its deadline genuinely covers the slow
        # sandbox board creation between the two collects (staleness must be the cache's,
        # not a wall-clock flake).
        with (
            patch.object(server, "_KANBAN_BOARD_ENUM_TTL_S", 3600.0),
            patch.object(kb, "list_boards", wraps=kb.list_boards) as spy,
        ):
            _collect_kanban_notifications(
                _session()
            )  # cold enumeration: no second board yet
            kb.create_board("enum-late-board")
            tid = _subscribed_done_task(board="enum-late-board")

            stale = _collect_kanban_notifications(
                _session()
            )  # rides the cached enumeration
            assert tid not in " ".join(stale)
            assert spy.call_count == 1

            _clear_notif_board_enum_cache()  # TTL expiry, simulated
            fresh = _collect_kanban_notifications(_session())
        assert tid in " ".join(fresh)  # bounded staleness: one TTL at most
        assert spy.call_count == 2

    def test_ttl_of_zero_refreshes_every_tick(self):
        with patch.object(server, "_KANBAN_BOARD_ENUM_TTL_S", 0.0):
            with patch.object(kb, "list_boards", wraps=kb.list_boards) as spy:
                _collect_kanban_notifications(_session())
                _collect_kanban_notifications(_session())
        assert spy.call_count == 2

    def test_pinned_db_env_change_invalidates_the_key(self, monkeypatch):
        with patch.object(kb, "list_boards", wraps=kb.list_boards) as spy:
            _collect_kanban_notifications(_session())
            monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()) + "-pinned")
            _collect_kanban_notifications(_session())
        assert (
            spy.call_count == 2
        )  # a different (root, db-pin) key must not reuse the cache

    def test_per_board_event_claim_still_runs_for_cached_slugs(self):
        # A claim made between two cached ticks must still be delivered by the next tick:
        # the cache covers board EXISTENCE only, never the per-board subscription poll.
        # (Warm refresh gets a long TTL so the slow sandbox task creation cannot expire it.)
        with patch.object(server, "_KANBAN_BOARD_ENUM_TTL_S", 3600.0):
            _collect_kanban_notifications(_session())  # warms enumeration
        tid = _subscribed_done_task()
        with patch.object(kb, "list_boards", wraps=kb.list_boards) as spy:
            texts = _collect_kanban_notifications(_session())
        assert tid in " ".join(texts)
        assert spy.call_count == 0
