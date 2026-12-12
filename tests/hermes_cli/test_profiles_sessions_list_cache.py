"""``/api/profiles/sessions`` response cache (card 8919) — per-profile granularity.

The handler fans out over EVERY profile's state.db; under GIL contention one fan-out
costs tens of seconds. The contract these tests pin (house pattern: sidebar
single-flight + roster signature cache):

* a repeat poll is served from the assembled-response cache — no store is opened;
* the assembled cache keeps serving while every store signature is unchanged or racy
  (bounded staleness), and a settled write invalidates immediately;
* when the assembled entry expires, ONLY profiles whose signature moved are re-read —
  one churning store must not poison the other profiles' reads;
* a failed profile scan (errors[]) is never cached (sidebar doctrine: caching it parks
  an empty list in front of a store that has recovered);
* TTL 0 disables everything.

TTL is ``profiles._SIDEBAR_CACHE_TTL_SECONDS`` (5.0 s) — no new invention.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli.web_routers import profiles as profiles_routes
from tui_gateway import session_list_cache as slc


@pytest.fixture(autouse=True)
def _fresh_caches():
    slc.reset()
    yield
    slc.reset()


@pytest.fixture(autouse=True)
def _sync_reads(monkeypatch):
    """8909 moved the MISS-path store reads to a PROCESS pool by default. These
    tests pin the CACHE against the parent-process read seam — ``open_counts``
    monkeypatches ``_open_session_db_at_path`` in-process — and that seam only
    sees reads executed in-process. Pool-on behavior (identical responses, real
    spawn workers, fallback semantics) is pinned in
    tests/hermes_cli/test_profiles_sessions_fanout.py; racing the two paths
    duplicates a read, never a wrong row."""
    from hermes_cli import profile_scan_pool as pool
    monkeypatch.setattr(pool, "_KILL_SWITCH", False)


@pytest.fixture
def homes(monkeypatch, tmp_path, _isolate_hermes_home):
    """Default profile home plus one named profile (``Path.home`` seam, PR #121 —
    the same isolation as test_isolated_scope_listing)."""
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = get_hermes_home()
    worker = root / "profiles" / "worker"
    for home in (root, worker):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    return {"default": root, "worker": worker}


@pytest.fixture
def client(homes):
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


@pytest.fixture
def open_counts(monkeypatch):
    """Count state.db opens per path through the fan-out's own read seam."""
    counts: dict[str, int] = {}
    real = profiles_routes._open_session_db_at_path

    def counting_open(db_path, *args, **kwargs):
        counts[str(db_path)] = counts.get(str(db_path), 0) + 1
        return real(db_path, *args, **kwargs)

    monkeypatch.setattr(profiles_routes, "_open_session_db_at_path", counting_open)
    return counts


def _seed(home: Path, session_id: str) -> None:
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, session_id, "cli")
        seed_messages(db, session_id, {"role": "user", "content": "hi"})


def _settle_mtime(*homes: Path) -> None:
    """Back-date each home's store files (state.db + WAL/SHM) so their signatures read
    SETTLED (outside the racy mtime window): a settled-mismatch pairing is the only
    thing that PROVES a change, so churn-vs-quiet tests need writes they can honestly
    mark as settled. Successive calls land in different instants, so a re-settled file
    gets a different settled signature."""
    import os
    past = time.time_ns() - 60 * 10 ** 9
    for home in homes:
        for path in sorted(Path(home).glob("state.db*")):
            os.utime(path, ns=(past, past))


def _make_store(home: Path) -> None:
    """Create the profile's store file without seeding rows."""
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope(home=home)):
        pass


def _expire_entries(*caches) -> None:
    """Deterministic TTL crossing: back-date each entry's own monotonic stamp.
    Defaults to expiring ONLY the assembled fan-out cache (per-profile entries stay
    fresh — that asymmetry is exactly what the reassembly tests pin)."""
    targets = caches or (slc.PROFILES_SESSIONS,)
    for cache in targets:
        for key, (sig, payload, at) in list(cache._entries.items()):
            cache._entries[key] = (sig, payload, at - (slc._CACHE_TTL_SECONDS + 0.1))


def _ids(payload) -> set:
    return {row["id"] for row in payload["sessions"]}


def test_ttl_matches_the_sidebar_constant():
    assert slc._DEFAULT_TTL_SECONDS == profiles_routes._SIDEBAR_CACHE_TTL_SECONDS == 5.0


def test_repeated_poll_opens_no_store_and_matches(client, homes, open_counts):
    _seed(homes["default"], "chat-1")
    _make_store(homes["worker"])  # both targets have store files: no errors, A caches
    first = client.get("/api/profiles/sessions").json()
    opens_after_first = dict(open_counts)
    assert opens_after_first  # the first poll really opened stores
    second = client.get("/api/profiles/sessions").json()
    assert second == first
    assert open_counts == opens_after_first  # cache hit: zero new opens
    assert not first["errors"], first
    assert "chat-1" in _ids(first)


def test_new_session_picked_up_at_ttl_crossing(client, homes, open_counts, monkeypatch):
    monkeypatch.setattr(slc, "_spawn_refresh", lambda fn: fn())  # deterministic leg
    _seed(homes["default"], "chat-1")
    _make_store(homes["worker"])
    assert "chat-1" in _ids(client.get("/api/profiles/sessions").json())

    _seed(homes["default"], "chat-2")
    # Write landed inside the racy mtime window: bounded staleness serves the previous
    # assembled answer; no store opens.
    before = dict(open_counts)
    stale = client.get("/api/profiles/sessions").json()
    assert "chat-2" not in _ids(stale)
    assert open_counts == before

    # Contract change (t_2e52e27b): the crossing serves the previous assembled answer
    # (unprovable move) and the re-read lands on the background leg — a write can
    # still hide for at most one TTL plus one leg plus one poll, inside the
    # dashboard's visibility budget.
    _expire_entries(slc.PROFILES_SESSIONS, slc.PROFILES_SESSION_ROWS)
    crossing = client.get("/api/profiles/sessions").json()
    assert "chat-2" not in _ids(crossing)
    assert open_counts != before  # the leg re-read the moving store off the response
    fresh = client.get("/api/profiles/sessions").json()
    assert {"chat-1", "chat-2"} <= _ids(fresh)


def test_expiring_entry_with_quiet_stores_reassembles_without_opens(client, homes, open_counts):
    """TTL crossing with NOTHING changed: the assembled entry rebuilds from per-profile
    cache entries — still zero store opens."""
    _seed(homes["default"], "chat-1")
    _seed(homes["worker"], "worker-idle")
    _settle_mtime(homes["default"], homes["worker"])
    client.get("/api/profiles/sessions").json()
    before = dict(open_counts)

    _expire_entries()  # only the assembled entry expires
    rebuilt = client.get("/api/profiles/sessions").json()
    assert {"chat-1", "worker-idle"} <= _ids(rebuilt)
    assert open_counts == before


def test_one_churning_profile_only_rereads_itself(client, homes, open_counts):
    _seed(homes["default"], "default-chat")
    _seed(homes["worker"], "worker-chat")
    _settle_mtime(homes["default"], homes["worker"])  # entries record settled sigs
    payload = client.get("/api/profiles/sessions").json()
    assert {"default-chat", "worker-chat"} <= _ids(payload)

    _seed(homes["worker"], "worker-chat-2")     # only worker's store moves
    _settle_mtime(homes["worker"])              # …and the write settles
    _expire_entries()                           # assembled entry expires
    before = dict(open_counts)
    fresh = client.get("/api/profiles/sessions").json()

    default_db = str(homes["default"] / "state.db")
    worker_db = str(homes["worker"] / "state.db")
    fresh_opened = {p for p, n in open_counts.items() if n > before.get(p, 0)}
    assert worker_db in fresh_opened
    assert default_db not in fresh_opened  # the quiet profile rode its cache entry
    assert {"default-chat", "worker-chat", "worker-chat-2"} <= _ids(fresh)


def test_failed_scan_is_never_cached(client, homes, open_counts):
    broken = homes["worker"] / "state.db"
    broken.write_bytes(b"not a sqlite file")
    first = client.get("/api/profiles/sessions").json()
    assert first["errors"], first
    opens_after_first = dict(open_counts)

    # A 200 carrying errors[] must not park: the next poll re-reads (sidebar doctrine).
    client.get("/api/profiles/sessions").json()
    assert sum(open_counts.values()) > sum(opens_after_first.values())


def test_distinct_params_get_distinct_entries(client, homes, open_counts):
    _seed(homes["default"], "chat-1")
    _make_store(homes["worker"])
    client.get("/api/profiles/sessions", params={"limit": 1}).json()
    client.get("/api/profiles/sessions", params={"limit": 2}).json()
    # Both polls fanned out (different keys) — the second was not a hit on the first.
    assert len(slc.PROFILES_SESSIONS._entries) == 2


def test_kill_switch_opens_every_poll(client, homes, open_counts, monkeypatch):
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    _seed(homes["default"], "chat-1")
    client.get("/api/profiles/sessions").json()
    first_total = sum(open_counts.values())
    client.get("/api/profiles/sessions").json()
    assert sum(open_counts.values()) == 2 * first_total
    assert not slc.PROFILES_SESSIONS._entries and not slc.PROFILES_SESSION_ROWS._entries
