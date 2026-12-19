"""``session_retention.run_session_budget``: the per-profile byte budget inside the retention pass.

state.db growth is continuous (an active writer measured ~55 MB/h on the fleet box), so retention alone does not
bound the file. When the store is over ``sessions.max_bytes`` the pass exports the OLDEST CLOSED sessions older
than the grace window to a JSONL archive, verifies the archive holds every id it exported, and only then deletes
them through the lease-guarded bulk delete. No archive directory configured means NO deletion — an unbounded
store beats an unrecoverable one. The pass never raises.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

import session_retention
from persistence import SessionId
from tests.contracts._scopes import MEDIA_ROOT

NOW = time.time()
DAY = 86400.0


def _payload(sid, age_days):
    return {"id": sid, "source": "cli", "started_at": NOW - age_days * DAY, "ended_at": NOW - age_days * DAY,
            "end_reason": "done", "model": "model-a", "parent_session_id": None,
            "messages": [{"role": "user", "content": f"hello from {sid}", "timestamp": NOW - age_days * DAY}]}


def _seed(store, *payloads):
    assert store.maintenance.import_sessions(list(payloads)).ok


def _run(store, scope, admin, archive_dir, **kwargs):
    return session_retention.run_session_budget(
        store, admin, max_bytes=kwargs.pop("max_bytes", 1), archive_dir=archive_dir,
        grace_days=kwargs.pop("grace_days", 14), store_home=scope.profile_dir, media_root=MEDIA_ROOT, **kwargs)


@pytest.fixture
def archive_dir(tmp_path):
    return tmp_path / "budget-archive"


class _SizeAdmin:
    """A physical admin whose logical size always exceeds the budget, with the online-reclaim arm recorded."""

    def __init__(self, *, mode="incremental"):
        self.mode = mode
        self.reclaims = 0

    def logical_size_bytes(self):
        return 10 ** 12

    def auto_vacuum_mode(self):
        return self.mode

    def incremental_reclaim(self):
        self.reclaims += 1
        return 3


def test_under_budget_deletes_nothing_and_writes_no_archive(backend, scope_a, archive_dir, caplog):
    store = backend.open(scope_a)
    _seed(store, _payload("s-old", 100))

    class _Small(_SizeAdmin):
        def logical_size_bytes(self):
            return 10

    result = _run(store, scope_a, _Small(), archive_dir, max_bytes=1000)
    # CONTRACT: under budget the pass reports that and touches nothing.
    assert result["over_budget"] is False
    assert result.get("deleted", 0) == 0
    assert store.sessions.get(SessionId("s-old")) is not None
    assert not archive_dir.exists()


def test_over_budget_without_an_archive_dir_refuses_and_warns(backend, scope_a, caplog):
    store = backend.open(scope_a)
    _seed(store, _payload("s-old", 100))
    caplog.set_level(logging.WARNING, logger="hermes_state")
    result = _run(store, scope_a, _SizeAdmin(), None)
    # CONTRACT: nowhere to archive means NO deletion, stated loudly.
    assert result["over_budget"] is True
    assert result["deleted"] == 0
    assert store.sessions.get(SessionId("s-old")) is not None
    assert any("archive" in r.getMessage().lower() and r.levelname == "WARNING" for r in caplog.records)


def test_over_budget_exports_verifies_then_deletes_only_closed_rows_past_the_grace(backend, scope_a, archive_dir):
    store = backend.open(scope_a)
    _seed(store, _payload("s-ancient", 100), _payload("s-mid", 60), _payload("s-recent", 5),
          _payload("s-open", 100) | {"ended_at": None})
    result = _run(store, scope_a, _SizeAdmin(), archive_dir)
    # CONTRACT: the two closed rows past the 14-day grace go; the fresh one and the OPEN one stay.
    assert result["over_budget"] is True
    assert result["deleted"] == 2
    assert result.get("skipped_guarded", 0) == 0
    assert {sid: store.sessions.get(SessionId(sid)) is not None
            for sid in ("s-ancient", "s-mid", "s-recent", "s-open")} == {
                "s-ancient": False, "s-mid": False, "s-recent": True, "s-open": True}
    archived = list(archive_dir.glob("*.jsonl"))
    assert len(archived) == 1
    lines = [json.loads(line) for line in archived[0].read_text().splitlines()]
    # CONTRACT: the archive is written and verified BEFORE the delete: one line per deleted session, carrying
    # the session payload with its messages, exactly the ids that were deleted.
    assert sorted(line["session"]["id"] for line in lines) == ["s-ancient", "s-mid"]
    assert all(line["session"]["messages"] for line in lines)
    assert result["exported_to"] == str(archived[0])
    assert result.get("reclaim_pages") == 3 or result.get("reclaimed") == 3


def test_a_failing_budget_pass_never_raises_and_reports(backend, scope_a, archive_dir, monkeypatch, caplog):
    store = backend.open(scope_a)
    _seed(store, _payload("s-old", 100))
    caplog.set_level(logging.WARNING, logger="hermes_state")

    def boom(*args, **kwargs):
        raise RuntimeError("budget boom")

    monkeypatch.setattr(store.sessions, "delete_many", boom)
    result = _run(store, scope_a, _SizeAdmin(), archive_dir)
    # CONTRACT: the failure lands in the dict, the rows stay, the caller of the maintenance pass sees no raise.
    assert result["error"] == "budget boom"
    assert store.sessions.get(SessionId("s-old")) is not None
