"""``/api/sessions`` response cache (card 8919): the single-profile twin of the fan-out
cache. Same contract — repeat poll opens nothing; a settled store write invalidates;
a racy write serves bounded-stale until the TTL crossing; errors never cached; TTL 0
disables. The wall-clock ``is_active`` stamp is served at most TTL-stale (the sidebar
does exactly this with the same 5.0 s value).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli.web_routers import sessions as sessions_routes
from tui_gateway import session_list_cache as slc


@pytest.fixture(autouse=True)
def _fresh_caches():
    slc.reset()
    yield
    slc.reset()


@pytest.fixture
def home(_isolate_hermes_home):
    from hermes_constants import get_hermes_home

    root = get_hermes_home()
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    return root


@pytest.fixture
def client(home):
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


@pytest.fixture
def open_counts(monkeypatch):
    counts = {"n": 0}
    real = sessions_routes._open_session_db_for_profile

    def counting_open(profile, *args, **kwargs):
        counts["n"] += 1
        return real(profile, *args, **kwargs)

    monkeypatch.setattr(sessions_routes, "_open_session_db_for_profile", counting_open)
    return counts


def _seed(home: Path, session_id: str) -> None:
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, session_id, "cli")
        seed_messages(db, session_id, {"role": "user", "content": "hi"})


def _expire_entries() -> None:
    for cache in (slc.PROJECTS_TREE, slc.PROFILES_SESSIONS, slc.PROFILES_SESSION_ROWS,
                  slc.API_SESSIONS):
        for key, (sig, payload, at) in list(cache._entries.items()):
            cache._entries[key] = (sig, payload, at - (slc._CACHE_TTL_SECONDS + 0.1))


def _ids(payload) -> set:
    return {row["id"] for row in payload["sessions"]}


def test_repeated_poll_opens_no_store(client, home, open_counts):
    _seed(home, "chat-1")
    first = client.get("/api/sessions").json()
    assert open_counts["n"] == 1
    second = client.get("/api/sessions").json()
    assert second == first
    assert open_counts["n"] == 1
    assert "chat-1" in _ids(first)


def test_new_session_picked_up_at_ttl_crossing(client, home, open_counts, monkeypatch):
    monkeypatch.setattr(slc, "_spawn_refresh", lambda fn: fn())  # deterministic leg
    _seed(home, "chat-1")
    assert "chat-1" in _ids(client.get("/api/sessions").json())

    _seed(home, "chat-2")
    stale = client.get("/api/sessions").json()  # racy write: bounded stale, no open
    assert "chat-2" not in _ids(stale)
    assert open_counts["n"] == 1

    _expire_entries()
    crossing = client.get("/api/sessions").json()
    # Contract change (t_2e52e27b): the crossing serves the previous answer (the move
    # is unprovable) and the re-read lands on the background leg — off the response
    # path; the very next read is refreshed.
    assert "chat-2" not in _ids(crossing)
    assert open_counts["n"] == 2  # the leg re-read (inline stand-in)
    fresh = client.get("/api/sessions").json()
    assert {"chat-1", "chat-2"} <= _ids(fresh)
    assert open_counts["n"] == 2


def test_distinct_params_get_distinct_entries(client, home, open_counts):
    _seed(home, "chat-1")
    client.get("/api/sessions", params={"limit": 1}).json()
    client.get("/api/sessions", params={"limit": 2}).json()
    assert open_counts["n"] == 2
    assert len(slc.API_SESSIONS._entries) == 2


def test_error_response_not_cached(client, home, open_counts):
    _seed(home, "chat-1")
    # Validation failures raise before any read; nothing lands in the cache.
    bad = client.get("/api/sessions", params={"archived": "sideways"})
    assert bad.status_code == 400
    assert not slc.API_SESSIONS._entries
    ok = client.get("/api/sessions")
    assert ok.status_code == 200
    assert "chat-1" in _ids(ok.json())
    assert open_counts["n"] == 1


def test_kill_switch(client, home, open_counts, monkeypatch):
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    _seed(home, "chat-1")
    client.get("/api/sessions").json()
    client.get("/api/sessions").json()
    assert open_counts["n"] == 2
    assert not slc.API_SESSIONS._entries
