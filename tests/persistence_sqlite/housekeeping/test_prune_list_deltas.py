"""8915 v3: both prune sweeps must emit list tombstones for the sessions they delete.

``note_list_mutation`` is a documented no-op outside an armed ``_execute_write``
(pinned by ``tests/persistence_sqlite/conversation/test_session_deltas.py``), and
upstream's per-batch ``_do_batch`` restructure is exactly the shape that lets a tap
land AFTER the transaction has committed and drained — text survives, behaviour
dies, and a git-diff both-sides check cannot see it. PR #537 review round 2 (F-1)
found the retention-prune and ghost-purge taps in that dead position. These are
the first tests that drive the two sweeps and read the deltas DB back, so the
placement cannot silently regress again.
"""

from __future__ import annotations

import time

import pytest

from persistence.sqlite import deltas


@pytest.fixture(autouse=True)
def _deltas_writer_clean():
    yield
    deltas._reset_writer_connections_for_tests()


def _drain(store) -> list[str]:
    """What the gateway's next session-list poll would consume."""
    ids, healthy = deltas.consume_deltas(store.holder().db_path)
    assert healthy and ids is not None
    return sorted(str(i) for i in ids)


def _old_session(sid: str, *, started_at: float, ended_at: float) -> dict:
    return {
        "id": sid,
        "source": "cron",
        "started_at": started_at,
        "ended_at": ended_at,
        "end_reason": "completed",
        "model": "test-model",
        "messages": [{"role": "user", "content": f"msg {sid}", "timestamp": started_at}],
    }


def _ghost(sid: str, started_at: float) -> dict:
    # Ghost law: source tui, never titled, ended, older than the 24 h cutoff, empty.
    return {
        "id": sid,
        "source": "tui",
        "started_at": started_at,
        "ended_at": started_at + 1,
        "end_reason": "completed",
        "model": "m",
        "messages": [],
    }


def test_retention_prune_deletes_emit_list_deltas(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    old = time.time() - 120 * 86400
    sids = [f"pr-{i:02d}" for i in range(5)]
    payloads = [_old_session(sid, started_at=old + i, ended_at=old + i + 1) for i, sid in enumerate(sids)]
    assert store.maintenance.import_sessions(payloads).imported == 5
    _drain(store)  # clear the import birth tombstones

    result = store.maintenance.prune_sessions(older_than_days=30, media_root=str(tmp_path))
    assert result.count == 5
    # F-1 contract: every id the sweep deleted reaches the deltas the gateway polls.
    assert _drain(store) == sorted(sids)


def test_ghost_purge_deletes_emit_list_deltas(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    old = time.time() - 3 * 86400  # the ghost cutoff is 24 h
    sids = [f"gh-{i:02d}" for i in range(3)]
    assert store.maintenance.import_sessions([_ghost(sid, old + i) for i, sid in enumerate(sids)]).imported == 3
    _drain(store)  # clear the import birth tombstones

    removed = store.maintenance.prune_empty_ghost_sessions(media_root=str(tmp_path))
    assert sorted(str(sid) for sid in removed) == sorted(sids)
    # F-1 contract: the ghost purge is a membership change too.
    assert _drain(store) == sorted(sids)
