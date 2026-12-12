"""``projects.tree`` response cache (card 8919): a repeat poll rebuilds nothing.

The tree fans over up to ``session_limit`` sessions per call and resolves every cwd;
the SQL is cheap, the GIL-serialized Python around it is the cost. These tests pin the
house cache contract on the live dispatch handler: repeat poll = one build; a store
write settles inside the racy window and is picked up at the TTL crossing (bounded
staleness, exactly the sidebar's ``_SIDEBAR_CACHE_TTL_SECONDS`` value); distinct params
get distinct entries; TTL 0 disables everything.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tui_gateway import server
from tui_gateway import session_list_cache as slc


@pytest.fixture(autouse=True)
def _fresh_caches():
    slc.reset()
    yield
    slc.reset()


@pytest.fixture(autouse=True)
def _fast_git_probe(monkeypatch):
    """Same seam as test_projects_rpc: cheap .git-directory check instead of git probes."""
    from tui_gateway import git_probe

    git_probe.invalidate()

    def _fake_run_git(cwd, *_a):
        d = str(cwd)
        while d and d not in ("/", os.path.dirname(d)):
            if os.path.isdir(os.path.join(d, ".git")):
                return d
            d = os.path.dirname(d)
        return ""

    monkeypatch.setattr(git_probe, "run_git", _fake_run_git)
    yield
    git_probe.invalidate()


def _call(method, params=None):
    handler = server._methods[method]
    resp = handler(1, params or {})
    assert "error" not in resp, resp.get("error")
    return resp["result"]


@contextlib.contextmanager
def _serving_launch_profile(launch_home: Path, monkeypatch):
    """Run handlers as a backend launched under ``launch_home`` and count tree builds."""
    from persistence_assembly import open_persistence, profile_scope

    token = set_hermes_home_override(launch_home)
    prev_db, prev_error, prev_home = server._db, server._db_error, server._hermes_home
    server._hermes_home = launch_home
    server._db = open_persistence(profile_scope(home=launch_home), eager=True)
    server._db_error = None

    builds = []
    real = server._build_project_tree

    def counting_build(db, **kwargs):
        builds.append(1)
        return real(db, **kwargs)

    monkeypatch.setattr(server, "_build_project_tree", counting_build)
    try:
        yield builds
    finally:
        monkeypatch.undo()
        server._db.close()
        server._db, server._db_error, server._hermes_home = prev_db, prev_error, prev_home
        reset_hermes_home_override(token)


def _seed_session(home: Path, session_id: str, cwd: Path) -> None:
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, session_id, "cli", cwd=str(cwd))
        seed_messages(db, session_id, {"role": "user", "content": f"hello from {session_id}"})


def _tree_session_ids(payload) -> set:
    """Session ids the tree surfaces: the per-project previews (lanes carry no rows
    on this hydrate=False path) plus any lane rows."""
    return {s["id"] for p in payload["projects"]
            for s in (p.get("previewSessions") or [])
            + [s for r in p.get("repos") or [] for g in r.get("groups") or []
               for s in g.get("sessions") or []]}


def _expire_tree_entries() -> None:
    """Sanctioned TTL crossing: back-date every entry's own monotonic stamp (the same
    seam as tests/tui_gateway/test_profile_roster_recompute_floor.py), so the boundary
    is crossed deterministically without a wall-clock sleep."""
    for cache in (slc.PROJECTS_TREE, slc.PROFILES_SESSIONS, slc.PROFILES_SESSION_ROWS,
                  slc.API_SESSIONS):
        for key, (sig, payload, at) in list(cache._entries.items()):
            cache._entries[key] = (sig, payload, at - (slc._CACHE_TTL_SECONDS + 0.1))


def test_repeated_tree_poll_builds_once(tmp_path, monkeypatch):
    home = tmp_path / "launch"
    home.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "s1", repo)

    with _serving_launch_profile(home, monkeypatch) as builds:
        first = _call("projects.tree", {"session_limit": 50})
        second = _call("projects.tree", {"session_limit": 50})
        assert len(builds) == 1
        assert second == first
        assert "s1" in _tree_session_ids(first)


def test_tree_picks_up_a_new_session_next_poll(tmp_path, monkeypatch):
    home = tmp_path / "launch"
    home.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "s1", repo)

    with _serving_launch_profile(home, monkeypatch) as builds:
        _call("projects.tree", {"session_limit": 50})

        _seed_session(home, "s2", repo)
        # 8915 v3: the create committed a tombstone, and the deltas gate — not
        # state.db's racy stat — decides the rebuild. The new session is visible on
        # the NEXT poll even while the state.db write is still inside the racy mtime
        # window (the 8919 "bounded stale until the crossing" era is over: membership
        # never waits for the backstop).
        fresh = _call("projects.tree", {"session_limit": 50})
        assert len(builds) == 2
        assert {"s1", "s2"} <= _tree_session_ids(fresh)


def test_tree_cache_keyed_by_params(tmp_path, monkeypatch):
    home = tmp_path / "launch"
    home.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "s1", repo)

    with _serving_launch_profile(home, monkeypatch) as builds:
        _call("projects.tree", {"session_limit": 50})
        _call("projects.tree", {"session_limit": 51})
        assert len(builds) == 2


def test_tree_cache_kill_switch_ttl_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    home = tmp_path / "launch"
    home.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "s1", repo)

    with _serving_launch_profile(home, monkeypatch) as builds:
        _call("projects.tree", {"session_limit": 50})
        _call("projects.tree", {"session_limit": 50})
        assert len(builds) == 2
        assert not slc.PROJECTS_TREE._entries


def test_tree_projects_db_write_invalidates_after_ttl(tmp_path, monkeypatch):
    """The tree reads ``projects.db`` too: a settled project write must not hide behind
    the session-store signature."""
    home = tmp_path / "launch"
    home.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_session(home, "s1", repo)

    with _serving_launch_profile(home, monkeypatch) as builds:
        first = _call("projects.tree", {"session_limit": 50})
        _call("projects.create", {"name": "Demo", "folders": [str(repo)], "use": True})

        _expire_tree_entries()
        second = _call("projects.tree", {"session_limit": 50})
        assert len(builds) == 2
        assert [p["id"] for p in second["projects"]] != [p["id"] for p in first["projects"]]
