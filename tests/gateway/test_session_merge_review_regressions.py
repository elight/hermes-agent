"""Regression tests for the step-5 session merge resolutions.

These exercise behavior, not source shape: a concurrent heal must win a local
reset, deferred boot writes must drain, and fallback updates must not read the
routing database while the store lock is held.
"""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from gateway import session_persistence as persistence_module
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_persistence import SessionPersistenceMixin


class _TrackLock:
    """RLock wrapper that records ownership for the I/O lock assertions."""

    def __init__(self, inner):
        self.inner = inner
        self.owner = None
        self.depth = 0

    def acquire(self, *args, **kwargs):
        got = self.inner.acquire(*args, **kwargs)
        if got:
            self.owner = threading.get_ident()
            self.depth += 1
        return got

    def release(self):
        self.depth -= 1
        if not self.depth:
            self.owner = None
        self.inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def mine(self):
        return self.owner == threading.get_ident()


def _new_store(root: Path) -> SessionStore:
    sessions = root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    return SessionStore(sessions, GatewayConfig())


def _run_local_reset(tmp_path: Path, monkeypatch, heal: bool):
    store = _new_store(tmp_path)
    store._lock = _TrackLock(store._lock)
    store._loaded = store._routing_db_loaded = True
    store._local_authority_epoch = 1
    now = datetime.now(UTC)
    source = SessionSource(platform=Platform.LOCAL, chat_id="L1", user_id="u1")
    key = "agent:main:local:dm:L1"

    def make_entry(session_id):
        return SessionEntry(
            session_key=key,
            session_id=session_id,
            created_at=now,
            updated_at=now,
            origin=source,
            platform=Platform.LOCAL,
        )

    store._entries[key] = make_entry("sid-old")
    seen = {"heal": "not attempted", "publish_lock_held": []}

    def heal_route():
        if not store._lock.acquire(timeout=1.0):
            seen["heal"] = "blocked"
            return
        try:
            store._entries[key] = make_entry("sid-healed")
            seen["heal"] = "landed"
        finally:
            store._lock.release()

    def reset_target(*, epoch, parent_session_id, entry):
        if heal:
            thread = threading.Thread(target=heal_route)
            thread.start()
            thread.join()

    handle = SimpleNamespace(
        bindings=SimpleNamespace(reset_target=reset_target),
        scope=SimpleNamespace(hermes_home_key="home"),
    )
    monkeypatch.setattr(store, "_persistence_for_key", lambda _key: handle)
    if hasattr(store, "_publish_route_locked"):
        real_publish = store._publish_route_locked

        def spy_publish(entry, entry_json):
            seen["publish_lock_held"].append(store._lock.mine())
            return real_publish(entry, entry_json)

        monkeypatch.setattr(store, "_publish_route_locked", spy_publish)

    try:
        child = store.reset_session(key)
        return {
            "heal": seen["heal"],
            "publish_lock_held": seen["publish_lock_held"],
            "route_after": store._entries[key].session_id,
            "child_session_id": child.session_id if child is not None else None,
        }
    finally:
        store.close_all_db_handles()


def test_local_reset_heal_wins_and_publish_holds_the_lock(tmp_path, monkeypatch):
    healed = _run_local_reset(tmp_path / "heal", monkeypatch, heal=True)
    control = _run_local_reset(tmp_path / "control", monkeypatch, heal=False)

    assert healed["heal"] == "landed"
    assert healed["route_after"] == "sid-healed"
    assert healed["child_session_id"] is None
    assert healed["publish_lock_held"] == []
    assert control["route_after"] == control["child_session_id"]
    assert control["publish_lock_held"] == [True]


def _run_locked_first_boot(tmp_path: Path, monkeypatch, first: str):
    live = _routing_entry("1", "sid-live")
    stale = _routing_entry("2", "sid-stale")
    box = {}
    routing = _Routing(
        {entry.session_key: json.dumps(entry.to_dict()) for entry in (live, stale)}, box
    )
    store = _make_routing_store(tmp_path / f"d-{first}", monkeypatch, routing, box)
    store._stale_entry_verdict = lambda key, entry, row=None, **kwargs: (
        "prune" if entry.session_id == "sid-stale" else None
    )

    def prune(entries=None, held=None, **kwargs):
        target = entries if entries is not None else store._entries
        hit = [key for key, entry in list(target.items()) if entry.session_id == "sid-stale"]
        for key in hit:
            del target[key]
        return hit, []

    if hasattr(store, "_prune_stale_entries_dict"):
        monkeypatch.setattr(store, "_prune_stale_entries_dict", prune)
    else:
        original_defer = getattr(store, "_defer_routing_save_locked", None)

        def prune_locked():
            hit, _ = prune()
            if hit and original_defer is not None:
                original_defer()

        monkeypatch.setattr(store, "_prune_stale_sessions_locked", prune_locked)

    try:
        if first == "locked":
            with store._lock:
                store._ensure_loaded_locked()
        else:
            store._ensure_loaded()
        after_first = stale.session_key in routing.rows
        store._ensure_loaded()
        store._ensure_loaded()
        return {
            "stale_in_memory": stale.session_key in store._entries,
            "stale_row_after_first_load": after_first,
            "stale_row_after_public_ensure_loaded": stale.session_key in routing.rows,
            "pending_save_left_queued": getattr(store, "_pending_routing_save", None) is not None,
        }
    finally:
        store.close_all_db_handles()


def test_locked_first_boot_drains_deferred_route_removal(tmp_path, monkeypatch):
    locked = _run_locked_first_boot(tmp_path, monkeypatch, "locked")

    assert locked["stale_row_after_first_load"] is True
    assert locked["stale_in_memory"] is False
    assert locked["stale_row_after_public_ensure_loaded"] is False
    assert locked["pending_save_left_queued"] is False


class _Routing:
    def __init__(self, rows, box, failing=0):
        self.rows = dict(rows)
        self.box = box
        self.failing = failing
        self.loads_under_lock = 0
        self.loads = 0
        self.replaces = 0

    def load_routing_entries(self, *, routing_scope=""):
        self.loads += 1
        store = self.box.get("store")
        if self.box.get("armed") and store is not None and store._lock.depth > 0:
            self.loads_under_lock += 1
        if self.failing:
            self.failing -= 1
            raise OSError("routing read failure")
        return dict(self.rows)

    def upsert_routing_entry(self, key, entry_json, *, routing_scope=""):
        self.rows[key] = entry_json

    def replace_routing_entries(self, entries, *, routing_scope=""):
        self.replaces += 1
        self.rows = dict(entries)
        return set()

    def route_retired(self, key, entry_json):
        return False

    def latest_session_for_peer(self, *args, **kwargs):
        return None


def _routing_entry(chat: str, session_id: str) -> SessionEntry:
    now = datetime.now(UTC)
    source = SessionSource(
        platform=Platform.TELEGRAM, chat_id=chat, user_id="u1"
    )
    return SessionEntry(
        session_key=f"agent:main:telegram:dm:{chat}",
        session_id=session_id,
        created_at=now,
        updated_at=now,
        origin=source,
        platform=Platform.TELEGRAM,
    )


def _make_routing_store(tmp_path: Path, monkeypatch, routing: _Routing, box: dict):
    directory = tmp_path / "sessions"
    directory.mkdir(parents=True, exist_ok=True)
    store = SessionStore(directory, GatewayConfig())
    store._lock = _TrackLock(store._lock)
    monkeypatch.setattr(
        SessionStore,
        "_routing_persistence",
        property(lambda _self: SimpleNamespace(routing=routing)),
    )
    box["store"] = store
    return store


def _run_update_entry(tmp_path: Path, monkeypatch, fallback: bool):
    first = _routing_entry("1", "sid-a")
    second = _routing_entry("2", "sid-db-only")
    box = {}
    routing = _Routing(
        {entry.session_key: json.dumps(entry.to_dict()) for entry in (first, second)},
        box,
        failing=1 if fallback else 0,
    )
    store = _make_routing_store(tmp_path, monkeypatch, routing, box)
    store._save_sessions_json({first.session_key: first.to_dict()})
    store._ensure_loaded()
    if fallback:
        routing.failing = 1

    serializations = {"count": 0}
    original = store._entries_as_dicts

    def counted():
        serializations["count"] += 1
        return original()

    monkeypatch.setattr(store, "_entries_as_dicts", counted)
    routing.loads = 0
    box["armed"] = True
    try:
        ok = store._update_entry(
            first.session_key, lambda entry: setattr(entry, "suspended", True)
        )
        return {
            "ok": ok,
            "db_loads_under_lock": routing.loads_under_lock,
            "index_serializations": serializations["count"],
            "suspended_durable": json.loads(routing.rows[first.session_key]).get("suspended"),
            "db_only_route_kept": second.session_key in routing.rows,
        }
    finally:
        store.close_all_db_handles()


def test_update_entry_fallback_avoids_locked_db_reads_and_duplicate_snapshots(
    tmp_path, monkeypatch
):
    fallback = _run_update_entry(tmp_path / "fallback", monkeypatch, fallback=True)
    healthy = _run_update_entry(tmp_path / "healthy", monkeypatch, fallback=False)

    assert fallback["ok"] is True
    assert fallback["db_loads_under_lock"] == 0
    assert fallback["suspended_durable"] is True
    assert fallback["db_only_route_kept"] is True
    assert healthy["db_loads_under_lock"] == 0
    assert healthy["index_serializations"] == 1


class _DeferredStore:
    _persist_deferred_routing_saves = SessionPersistenceMixin._persist_deferred_routing_saves

    def __init__(self, pending: tuple[dict[str, Any], int]):
        self._lock = threading.RLock()
        self._pending_mirror_strip = False
        self._pending_routing_save: tuple[dict[str, Any], int] = pending
        self.persisted: list[tuple[dict[str, Any], int]] = []

    def _persist_routing_data(self, data, generation):
        self.persisted.append((data, generation))


def test_deferred_drain_claims_newer_snapshot_atomically(monkeypatch):
    older = ({"route": "old"}, 1)
    newer = ({"route": "new"}, 2)
    store = _DeferredStore(older)
    read_paused = threading.Event()
    allow_drain = threading.Event()
    drain_done = threading.Event()
    attempt_settled = threading.Event()
    real_getattr = getattr

    def fake_getattr(obj, name, default=None):
        value = real_getattr(obj, name, default)
        if (
            obj is store
            and name == "_pending_routing_save"
            and threading.current_thread().name == "drain"
            and not read_paused.is_set()
        ):
            read_paused.set()
            if not allow_drain.wait(timeout=5):
                raise RuntimeError("drain was not released")
        return value

    monkeypatch.setattr(persistence_module, "getattr", fake_getattr, raising=False)

    def drain():
        store._persist_deferred_routing_saves()
        drain_done.set()

    def queue_newer():
        if store._lock.acquire(timeout=0.2):
            try:
                store._pending_routing_save = newer
            finally:
                store._lock.release()
            attempt_settled.set()
            return
        attempt_settled.set()
        if not drain_done.wait(timeout=5):
            raise RuntimeError("drain did not finish")
        with store._lock:
            store._pending_routing_save = newer

    drain_thread = threading.Thread(target=drain, name="drain")
    queue_thread = threading.Thread(target=queue_newer, name="queue")
    drain_thread.start()
    assert read_paused.wait(timeout=5)
    queue_thread.start()
    assert attempt_settled.wait(timeout=5)
    allow_drain.set()
    drain_thread.join(timeout=5)
    queue_thread.join(timeout=5)
    assert not drain_thread.is_alive()
    assert not queue_thread.is_alive()
    assert store._pending_routing_save is newer
    assert store.persisted == [older]
