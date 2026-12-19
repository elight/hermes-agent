"""``/api/profiles/sessions/sidebar`` WALL BUDGET + degraded answers (card t_e93030ef).

Measured on the deployed #407 bytes (2026-12-14): the sidebar's churn miss — a
settled store move — recomputed synchronously on the request thread while the
gateway interpreter was ~80% GIL-busy, measuring p95 19.2 s / max 43.3 s. The
client budget is 30 s (Vory), so the tail is exactly the user-visible
"inconsistently timing out". The bounded contract:

* warm cache + gate churn: answer the previous payload marked
  ``degraded:"stale"`` with NO request-path store opens; one background leg
  lands the fresh entry for the next poll;
* cold: the scan carries the request deadline; past-budget it answers
  ``degraded:"partial"`` (what it gathered) and a leg warms the cache;
* a degraded answer is never cached (it must not outlive the moment it bought);
* ``_SIDEBAR_BUDGET_S = 0`` is the kill switch: byte-for-byte the old
  synchronous-visible doctrine.

Harness cloned from ``test_profiles_sidebar_shared_cache.py``.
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


@pytest.fixture
def homes(monkeypatch, tmp_path, _isolate_hermes_home):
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
    """Count state.db opens per path through the sidebar read seam."""
    counts: dict[str, int] = {}
    real = profiles_routes._open_session_db_at_path

    def counting_open(db_path, *args, **kwargs):
        counts[str(db_path)] = counts.get(str(db_path), 0) + 1
        return real(db_path, *args, **kwargs)

    monkeypatch.setattr(profiles_routes, "_open_session_db_at_path", counting_open)
    return counts


@pytest.fixture
def budget(monkeypatch):
    """Armed by default at 2.0 s — tests that want the legacy doctrine zero it."""
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_BUDGET_S", 2.0)
    return 2.0


class _Scheduler:
    def __init__(self, monkeypatch):
        self.scheduled = []
        self.total = 0
        monkeypatch.setattr(slc, "_spawn_refresh", self._kick)

    def _kick(self, fn):
        self.total += 1
        self.scheduled.append(fn)

    def run_all(self) -> int:
        n = len(self.scheduled)
        while self.scheduled:
            self.scheduled.pop(0)()
        return n


def _seed(home: Path, session_id: str) -> None:
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, session_id, "cli")
        seed_messages(db, session_id, {"role": "user", "content": "hi"})


def _settle_mtime(*homes: Path) -> None:
    import os

    past = time.time_ns() - 60 * 10**9
    for home in homes:
        for path in sorted(Path(home).glob("state.db*")):
            os.utime(path, ns=(past, past))


def _seeded_stores(homes) -> None:
    _seed(homes["default"], "chat-def")
    _seed(homes["worker"], "chat-worker")
    _settle_mtime(homes["default"], homes["worker"])


def _recents_ids(payload) -> set[str]:
    return {row["id"] for row in payload["recents"]["sessions"]}


# ── Warm churn: degraded stale answer, zero request-path opens, one leg ──────


def test_gate_churn_serves_stale_marked_degraded_and_refreshes_off_path(
        client, homes, open_counts, monkeypatch, budget):
    sched = _Scheduler(monkeypatch)
    _seeded_stores(homes)
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert "degraded" not in first
    assert _recents_ids(first) == {"chat-def", "chat-worker"}
    opens = sum(open_counts.values())

    _seed(homes["worker"], "chat-late")
    _settle_mtime(homes["worker"])  # settled move = PROVEN change

    second = client.get("/api/profiles/sessions/sidebar").json()
    # The bounded contract: the previous answer rides, marked; chat-late is NOT
    # inline (the request path opened no store — that open is what stalled 43 s
    # under contention), and exactly one background leg is in flight.
    assert second.get("degraded") == "stale"
    assert _recents_ids(second) == {"chat-def", "chat-worker"}
    assert sum(open_counts.values()) == opens
    assert sched.total == 1

    # The leg lands the fresh entry; the next poll is fresh and UNMARKED.
    assert sched.run_all() == 1
    third = client.get("/api/profiles/sessions/sidebar").json()
    assert "degraded" not in third
    assert "chat-late" in _recents_ids(third)


def test_second_churn_poll_during_leg_stale_serves_no_second_leg(
        client, homes, monkeypatch, budget):
    sched = _Scheduler(monkeypatch)
    _seeded_stores(homes)
    client.get("/api/profiles/sessions/sidebar")
    _seed(homes["worker"], "chat-late")
    _settle_mtime(homes["worker"])
    a = client.get("/api/profiles/sessions/sidebar").json()
    b = client.get("/api/profiles/sessions/sidebar").json()
    assert a.get("degraded") == "stale" and b.get("degraded") == "stale"
    assert a["recents"] == b["recents"]
    assert sched.total == 1  # the in-flight slot absorbs the storm


def test_degraded_stale_answer_is_never_cached(client, homes, monkeypatch, budget):
    _Scheduler(monkeypatch)  # deterministic legs; nothing may spawn real threads
    _seeded_stores(homes)
    client.get("/api/profiles/sessions/sidebar")
    _seed(homes["worker"], "chat-late")
    _settle_mtime(homes["worker"])
    degraded = client.get("/api/profiles/sessions/sidebar").json()
    assert degraded.get("degraded") == "stale"
    # Drop the churn: with the ORIGINAL signature the stored (unmarked) entry
    # answers — proof the degraded copy never replaced it.
    stored = next(iter(slc.SIDEBAR._entries.values()))
    assert "degraded" not in stored[1]


# ── Cold: deadline-carrying scan, partial past budget, cache converges ───────


def test_cold_scan_past_budget_answers_partial_and_leg_warms(
        client, homes, monkeypatch, budget):
    sched = _Scheduler(monkeypatch)
    _seeded_stores(homes)

    real_scan = profiles_routes._sidebar_scan

    def slow_scan(scope, caps, recents_ex, messaging_ex, scanned, deadline=None):
        # Deterministic contention stand-in: a request-path leg (deadline set)
        # always reports past-budget, like the real per-profile check would on
        # a starved interpreter; the background leg (deadline None) runs whole.
        body = real_scan(scope, caps, recents_ex, messaging_ex, scanned, deadline=deadline)
        if deadline is not None:
            body["degraded"] = "partial"
        return body

    monkeypatch.setattr(profiles_routes, "_sidebar_scan", slow_scan)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_BUDGET_S", 0.01)  # 10 ms budget
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert first.get("degraded") == "partial"
    assert sched.total == 1  # a leg was kicked to warm the cache

    monkeypatch.setattr(profiles_routes, "_SIDEBAR_BUDGET_S", 2.0)  # back to sane
    assert sched.run_all() == 1
    second = client.get("/api/profiles/sessions/sidebar").json()
    assert "degraded" not in second
    assert _recents_ids(second) == {"chat-def", "chat-worker"}


# ── Kill switch: the old doctrine, byte-for-byte ──────────────────────────────


def test_budget_zero_keeps_synchronous_visibility_doctrine(
        client, homes, monkeypatch, open_counts, budget):
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_BUDGET_S", 0.0)
    _seeded_stores(homes)
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-late" not in _recents_ids(first)
    _seed(homes["worker"], "chat-late")
    _settle_mtime(homes["worker"])
    second = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-late" in _recents_ids(second)
    assert "degraded" not in second
