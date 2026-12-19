"""t_7c11d475 — the ``session.resume`` live_reuse build tail.

The receipts this card answers show the SAME heavy transcript rebuilt 49-74x because every reconnect
re-resumes every open session, and the build held the process-wide ``_session_resume_lock`` across the
whole full-transcript read+convert — a convoy, not a cost. Two levers land here:

* **A (cache)** — the built wire messages are cached on the live session keyed by
  ``(history_version, display_history_prefix identity, inline_images)`` AND the DB transcript
  fingerprint, so a reattach burst reuses one build. The fingerprint also closes the window the
  agent's own mid-turn flush opens (it writes rows without bumping ``history_version``).
* **B (lock split)** — the refusal + reap-cancel + transport rebind stay atomic under the resume lock;
  the read+convert+assembly moves OUTSIDE it, matching ``session.activate``.

These pin reuse and both invalidation windows (A), and that the build no longer holds the lock (B).
"""

import threading
import types
from types import SimpleNamespace

from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server


def _live_session(tmp_path, *, rows=(("user", "hello"), ("assistant", "hi"))):
    """A launch-profile live session backed by a seeded store; ``_get_db`` is pointed at it."""
    home = tmp_path / "home"
    home.mkdir()
    db = storage_handle(home)
    seed_session(db, "s-cache", "tui")
    seed_messages(db, "s-cache", *[{"role": role, "content": text} for role, text in rows])
    session = {
        "session_key": "s-cache", "agent": types.SimpleNamespace(), "history": [],
        "display_history_prefix": [], "history_lock": threading.Lock(), "created_at": 1.0,
        "last_active": 1.0, "running": False,
    }
    return db, session


def _count_builds(monkeypatch):
    """Count ``_history_to_messages`` invocations — the conversion the cache exists to skip."""
    builds = []
    real = server._history_to_messages
    monkeypatch.setattr(server, "_history_to_messages",
                        lambda history, **kw: builds.append(1) or real(history, **kw))
    return builds


# ── lever A: the cache reuses, and invalidates exactly when the transcript moves ──────────────

def test_second_resume_reuses_the_cached_build(monkeypatch, tmp_path):
    db, session = _live_session(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    builds = _count_builds(monkeypatch)
    first = server._live_session_payload("sid", session)
    second = server._live_session_payload("sid", session)
    assert len(builds) == 1, "the transcript must convert once; the second resume is a cache hit"
    assert second["messages"] is first["messages"], "a cache hit returns the cached wire list itself"
    assert first["messages"] and second["messages"] == first["messages"]


def test_history_version_bump_invalidates_the_cache(monkeypatch, tmp_path):
    db, session = _live_session(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    builds = _count_builds(monkeypatch)
    first = server._live_session_payload("sid", session)
    session["history_version"] = int(session.get("history_version", 0)) + 1  # every mutation bumps it
    second = server._live_session_payload("sid", session)
    assert len(builds) == 2, "a bumped history_version must force a rebuild"
    assert second["messages"] is not first["messages"]


def test_db_flush_without_version_bump_invalidates_the_cache(monkeypatch, tmp_path):
    """The agent's own mid-turn flush appends rows WITHOUT bumping ``history_version``. The DB
    transcript fingerprint must still invalidate the cache — this is the red-at-base window lever A
    closes (PE comment 7782: the staleness window the cache invalidation must close)."""
    db, session = _live_session(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    builds = _count_builds(monkeypatch)
    first = server._live_session_payload("sid", session)
    seed_messages(db, "s-cache", {"role": "assistant", "content": "flushed mid-turn"})  # version untouched
    second = server._live_session_payload("sid", session)
    assert len(builds) == 2, "a DB write the version never saw must still rebuild (fingerprint moves)"
    assert len(second["messages"]) > len(first["messages"])


def test_inline_images_variant_gets_its_own_cache_entry(monkeypatch, tmp_path):
    db, session = _live_session(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    builds = _count_builds(monkeypatch)
    server._live_session_payload("sid", session, inline_images=True)
    server._live_session_payload("sid", session, inline_images=False)  # distinct projection -> rebuild
    server._live_session_payload("sid", session, inline_images=True)   # its entry is still warm
    assert len(builds) == 2, "each inline_images variant builds once; a warm variant is not rebuilt"


# ── lever B: the payload build no longer holds the process-wide resume lock ───────────────────

def test_resume_reuse_builds_payload_outside_the_resume_lock(monkeypatch, tmp_path):
    """The refusal + reap-cancel + rebind stay atomic under ``_session_resume_lock``; the transcript
    build runs OUTSIDE it (mirrors ``session.activate``). Holding the lock across the full-transcript
    rebuild was the 12-15s convoy (t_7c11d475 lever B)."""
    db, session = _live_session(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    lock_held = {"value": False}

    class _TrackingResumeLock:
        def __enter__(self):
            lock_held["value"] = True

        def __exit__(self, *exc):
            lock_held["value"] = False

    monkeypatch.setattr(server, "_session_resume_lock", _TrackingResumeLock())
    held_during_build = []
    real_build = server._history_to_messages

    def _tracked_build(history, **kw):
        held_during_build.append(lock_held["value"])
        return real_build(history, **kw)

    monkeypatch.setattr(server, "_history_to_messages", _tracked_build)
    ctx = SimpleNamespace(rid=1, cols=80, omit_messages=False, inline_images=True,
                          defer_history=False, target="s-cache", profile_home=None)
    server._sessions["sid"] = session
    try:
        resp = server._resume_reuse_live(ctx, "sid", session)
    finally:
        server._sessions.pop("sid", None)
    assert resp.get("error") is None, resp
    assert held_during_build, "the transcript build must have run"
    assert not any(held_during_build), "the payload build must run outside the resume lock"