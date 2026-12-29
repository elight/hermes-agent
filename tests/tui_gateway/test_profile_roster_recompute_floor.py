"""The roster session-field cache has a recompute FLOOR and single-flight (t_6b58ad7b).

On the 2026-12-04 serve box an active gateway keeps every ``state.db``/WAL in constant
motion, so the ``(mtime_ns, size)`` signature never settled and EVERY 5s roster poll on
EVERY connection recomputed every profile's session fields (a fresh sqlite open plus a
probe per profile). ``profiles.list`` ate ~39% of serve's CPU, starved the 8-worker RPC
pool, and session resume timed out. The cache therefore changes contract. A change becomes
visible within the floor instead of on the very next poll, and concurrent recomputes of
one profile collapse into one. These tests pin the new semantics.
"""
from __future__ import annotations

import os
import threading
import time

import pytest

import tui_gateway.server as srv
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import profile_roster_cache as cache
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.waiting import wait_until


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.invalidate()
    yield
    cache.invalidate()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # build_alias_map() scans Path.home()/.local/bin for `hermes*` wrappers — a dev box
    # has a node shim there whose realpath lands inside ~/.hermes, and the real-home
    # guard refuses to READ it (PATH dirs are exempt for metadata stats only). Aliases
    # are meaningless under a tmp HERMES_HOME; point the scan at an empty dir.
    monkeypatch.setattr("hermes_cli.profiles._get_wrapper_dir", lambda: tmp_path / "wrappers")
    (tmp_path / "profiles" / "bob").mkdir(parents=True)
    return tmp_path


def _seed(profile_dir, session_id: str, title: str, text: str = "hello") -> None:
    with open_persistence(profile_scope(home=profile_dir)) as db:
        seed_session(db, session_id, "cli", title=title)
        seed_messages(db, session_id, {"role": "user", "content": text})


def _row(name):
    rows = srv._methods["profiles.list"](1, {})["result"]["profiles"]
    return next(p for p in rows if p["name"] == name)


def _settle(profile_dir, age_ns: int = 60 * 1_000_000_000) -> None:
    now = time.time_ns() - age_ns
    for name in ("state.db", "state.db-wal"):
        (profile_dir / name).write_bytes(b"\0" * 4096)
        os.utime(profile_dir / name, ns=(now, now))


# ---------------------------------------------------------------------------
# floor. a churning store recomputes at most once per floor
# ---------------------------------------------------------------------------

def test_a_churning_store_is_recomputed_at_most_once_per_floor(tmp_path, monkeypatch):
    """A new-but-untrustworthy signature (a store that keeps moving) inside the floor
    must serve the previous value instead of re-reading — that re-read was the fire."""
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 5.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    assert cache.cached_session_fields(tmp_path, compute, signature=("a",)) == {"n": 1}
    assert cache.cached_session_fields(tmp_path, compute, signature=("b",)) == {"n": 1}
    assert len(calls) == 1


def test_an_expired_floor_recomputes_even_with_the_same_signature(tmp_path, monkeypatch):
    """The floor bounds staleness; it never extends the signature cache's life. With the
    floor at zero, a settled store still serves on signature equality, a moved store recomputes."""
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 0.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.cached_session_fields(tmp_path, compute, signature=("a",))
    cache.cached_session_fields(tmp_path, compute, signature=("a",))
    cache.cached_session_fields(tmp_path, compute, signature=("b",))
    assert len(calls) == 2


def test_invalidate_overrides_the_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 60.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.cached_session_fields(tmp_path, compute, signature=("a",))
    cache.invalidate()
    assert cache.cached_session_fields(tmp_path, compute, signature=("a",)) == {"n": 2}


def test_a_volatile_store_signature_is_served_for_the_floor_only(tmp_path, monkeypatch):
    """A store written this very tick cannot be signature-matched, but its value is still
    usable for the floor window. Cache it, serve it inside the floor, recompute after."""
    (tmp_path / "state.db").write_bytes(b"\0" * 4096)  # mtime = now, so racy
    assert cache.store_signature(tmp_path) == cache.VOLATILE

    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 30.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.cached_session_fields(tmp_path, compute)
    cache.cached_session_fields(tmp_path, compute)
    assert len(calls) == 1

    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 0.0)
    assert cache.cached_session_fields(tmp_path, compute) == {"n": 2}


def test_no_store_never_caches_and_picks_a_new_file_up(tmp_path, monkeypatch):
    """Preserved from the old contract. With nothing to key on the cache must not hold
    the value, or a store created later would stay invisible."""
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 60.0)
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache.cached_session_fields(tmp_path, compute)
    assert cache.cached_session_fields(tmp_path, compute) == {"n": 2}


# ---------------------------------------------------------------------------
# single-flight. concurrent callers compute once
# ---------------------------------------------------------------------------

def test_concurrent_recomputes_collapse_into_one(tmp_path, monkeypatch):
    """floor 0 forces a compute attempt per call, isolating the flight. While one thread
    computes, the others must WAIT on it and reuse the result, not race it."""
    _settle(tmp_path)
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 0.0)
    gate = threading.Event()
    entered = threading.Event()
    calls = []
    results = []
    attempts = []

    def compute():
        calls.append(1)
        entered.set()
        gate.wait(5)
        return {"n": len(calls)}

    def go():
        attempts.append(1)  # crossed into the cache; blocked callers never reach compute
        results.append(cache.cached_session_fields(tmp_path, compute))

    workers = [threading.Thread(target=go) for _ in range(3)]
    for w in workers:
        w.start()
    # Condition-based (HX013): wait until all three callers have entered the cache.
    # One is computing (entered); the others are parked on the flight lock, so a
    # racy second compute would already have appended to `calls`.
    wait_until(lambda: len(attempts) == 3 and entered.is_set(),
               what="all three callers to reach the cache")
    assert len(calls) == 1
    gate.set()
    for w in workers:
        w.join(5)

    assert len(calls) == 1
    assert results == [{"n": 1}] * 3


# ---------------------------------------------------------------------------
# handler level. the accepted staleness window, and no store-file side effects
# ---------------------------------------------------------------------------

def test_a_write_inside_the_floor_shows_up_after_it(home, monkeypatch):
    """The accepted cost of the floor. the roster may paint a preview up to one floor old.
    A profile write must become visible once the floor passes (or on invalidate())."""
    monkeypatch.setattr(cache, "_MIN_RECOMPUTE_SECONDS", 60.0)
    bob = home / "profiles" / "bob"
    _seed(bob, "20261204_000001_a", "first chat")
    assert _row("bob")["last_session"]["title"] == "first chat"

    _seed(bob, "20261204_000002_b", "second chat")
    assert _row("bob")["last_session"]["title"] == "first chat"  # inside the floor

    cache.invalidate()
    assert _row("bob")["last_session"]["title"] == "second chat"


def test_polling_a_profile_without_a_store_creates_no_files(home):
    """The roster path opens stores read-only; a missing store must stay missing (an
    empty sidecar here would resurrect the signature churn this cache exists to damp)."""
    bare = home / "profiles" / "bare"
    bare.mkdir()
    (bare / "config.yaml").write_text("model:\n  provider: openai\n", encoding="utf-8")

    assert _row("bare")["last_session"] is None

    assert not (bare / "state.db").exists()
    assert not (bare / "state.db-wal").exists()
    assert not (bare / "state.db-shm").exists()
