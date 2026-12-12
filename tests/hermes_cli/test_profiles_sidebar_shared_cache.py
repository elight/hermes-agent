"""``/api/profiles/sessions/sidebar`` on the SHARED bounded-staleness cache (t_15ff704c).

The sidebar used to run its own hand-rolled single-flight decorator: key = every raw
query parameter, blocking refresh (the caller WAITED through the full every-profile
scan on every TTL crossing — measured mean 19.9 s, p95 >= 30 s), no store signatures,
no SWR, no bust coverage. This suite pins the fold into ``tui_gateway.session_list_cache``
(same shape as PR #299/#352):

* a TTL crossing with nothing PROVEN changed serves the previous value immediately
  and lands the recompute on ONE background leg per key — the request path opens
  no store;
* a SETTLED write (new session, settled store) is a proven change: visible on the
  very next poll, synchronously;
* ``bust_profile_tree`` covers the sidebar: a write this process made drops the
  sidebar entries for that home;
* keys are NORMALIZED: exclude-list order/whitespace/duplication, ``recents_profile``
  spelling (""/"all"), and clamped limits share one entry — poll variants that ask
  the same question pay one scan;
* a failed scan (errors[]) is never cached (sidebar doctrine);
* both kill switches work: the route-local ``_SIDEBAR_CACHE_TTL_SECONDS`` and the
  shared ``HERMES_SESSION_LIST_CACHE_TTL_S`` knob (module attribute in tests).

Harness cloned from ``test_profiles_sessions_list_cache.py`` (the sibling fold).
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
    """Default profile home plus one named profile (``Path.home`` seam, PR #121)."""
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


class _Scheduler:
    """Test seam for the background leg (cloned from test_session_list_cache.py):
    records refresh callables instead of threading them, so the stale window and
    the refresh's store are deterministic."""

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
    """Back-date store files so signatures read SETTLED (wiki playbook pitfall #3:
    ns resolution, never same-second int stamps)."""
    import os

    past = time.time_ns() - 60 * 10**9
    for home in homes:
        for path in sorted(Path(home).glob("state.db*")):
            os.utime(path, ns=(past, past))


def _expire_sidebar_entries() -> None:
    """Deterministic TTL crossing for BOTH sidebar layers: back-date every entry's
    own monotonic stamp (never wall-clock sleep)."""
    for cache in (slc.SIDEBAR, slc.SIDEBAR_SLICES):
        for key, (sig, payload, at) in list(cache._entries.items()):
            cache._entries[key] = (sig, payload, at - (slc._CACHE_TTL_SECONDS + 0.1))


def _seeded_stores(homes: dict) -> None:
    """Both profiles have a readable store with one row: no errors, cacheable."""
    _seed(homes["default"], "chat-def")
    _seed(homes["worker"], "chat-worker")
    _settle_mtime(homes["default"], homes["worker"])


def _recents_ids(payload) -> set:
    return {row["id"] for row in payload["recents"]["sessions"]}


# ── SWR across the TTL crossing ───────────────────────────────────────────────


def test_ttl_crossing_with_settled_stores_serves_stale_and_refreshes_once(
        client, homes, open_counts, monkeypatch):
    sched = _Scheduler(monkeypatch)
    _seeded_stores(homes)

    first = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-def" in _recents_ids(first)
    opens_after_cold = sum(open_counts.values())
    assert opens_after_cold > 0

    _expire_sidebar_entries()
    second = client.get("/api/profiles/sessions/sidebar").json()

    # Request path rebuilt NOTHING (no new opens) and served the previous answer;
    # exactly one background leg was kicked.
    assert second == first
    assert sum(open_counts.values()) == opens_after_cold
    assert len(sched.scheduled) == 1

    # The leg lands the recompute OFF the request path...
    assert sched.run_all() == 1
    assert sum(open_counts.values()) > opens_after_cold

    # ...and the next poll is fresh again with no second leg.
    before = sched.total
    third = client.get("/api/profiles/sessions/sidebar").json()
    assert third == first
    assert sched.total == before  # fresh again: the fresh path kicks nothing
    # One leg per EXPIRED KEY, layered: the assembled leg ran its scan while the
    # slice entries were also expired, so it stale-served slices and kicked one
    # refresh per stale slice key (2 profiles) — bounded staleness composed, the
    # same shape the PROFILES_SESSION_ROWS layer composes. No key ever has two
    # legs in flight.
    assert sched.total == 1 + 2


def test_racy_churn_at_crossing_serves_stale_without_a_request_path_scan(
        client, homes, open_counts, monkeypatch):
    sched = _Scheduler(monkeypatch)
    _seeded_stores(homes)
    first = client.get("/api/profiles/sessions/sidebar").json()
    opens = sum(open_counts.values())

    # Churn: a FRESH mtime (inside the racy window) makes the signature VOLATILE —
    # an unprovable move.
    import os

    now_ns = time.time_ns()
    os.utime(Path(homes["default"]) / "state.db", ns=(now_ns, now_ns))

    _expire_sidebar_entries()
    second = client.get("/api/profiles/sessions/sidebar").json()

    assert second == first
    assert sum(open_counts.values()) == opens  # the request path opened nothing
    assert len(sched.scheduled) == 1
    assert sched.run_all() == 1  # the leg pays for the churn, off the path


# ── Proven-write freshness (the acceptance bar: new sessions within ~5 s) ─────


def test_settled_new_session_is_visible_on_the_very_next_poll(client, homes):
    _seeded_stores(homes)
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-late" not in _recents_ids(first)

    _seed(homes["worker"], "chat-late")
    _settle_mtime(homes["worker"])  # settled: the move is PROVEN

    second = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-late" in _recents_ids(second)


def test_bust_profile_tree_covers_the_sidebar(client, homes, open_counts):
    """t_15ff704c: session-change busting must reach the folded sidebar."""
    _seeded_stores(homes)
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-bust" not in _recents_ids(first)
    opens = sum(open_counts.values())

    # A write this process made, still RACY (fresh mtime): nothing is proven, so
    # only the write-side bust can make the fresh entries honest.
    _seed(homes["worker"], "chat-bust")
    slc.bust_profile_tree(homes["worker"])

    second = client.get("/api/profiles/sessions/sidebar").json()
    assert "chat-bust" in _recents_ids(second)
    assert sum(open_counts.values()) > opens  # synchronous rebuild, not a stale serve


# ── Key normalization (fragmented keys paid one cold scan per poll variant) ───


def test_exclude_list_order_and_whitespace_share_one_entry(client, homes, open_counts):
    _seeded_stores(homes)
    a = client.get("/api/profiles/sessions/sidebar",
                   params={"recents_exclude": "telegram, whatsapp"}).json()
    cold = sum(open_counts.values())
    assert cold > 0

    b = client.get("/api/profiles/sessions/sidebar",
                   params={"recents_exclude": " whatsapp ,telegram,telegram"}).json()
    assert b == a
    assert sum(open_counts.values()) == cold  # same entry: no second scan


def test_blank_recents_profile_shares_the_all_entry(client, homes, open_counts):
    _seeded_stores(homes)
    a = client.get("/api/profiles/sessions/sidebar", params={"recents_profile": ""}).json()
    cold = sum(open_counts.values())
    b = client.get("/api/profiles/sessions/sidebar", params={"recents_profile": " all "}).json()
    assert b == a
    assert sum(open_counts.values()) == cold


def test_clamped_limits_share_one_entry(client, homes, open_counts):
    """600 and 999 both clamp to 500: one answer, therefore one entry."""
    _seeded_stores(homes)
    a = client.get("/api/profiles/sessions/sidebar", params={"recents_limit": 600}).json()
    cold = sum(open_counts.values())
    b = client.get("/api/profiles/sessions/sidebar", params={"recents_limit": 999}).json()
    assert b == a
    assert sum(open_counts.values()) == cold


# ── Never-cache-failures + kill switches (pinned doctrine) ────────────────────


def test_failed_scan_is_never_cached_and_recovery_shows_on_next_poll(
        client, homes, monkeypatch):
    from persistence_assembly import open_persistence, profile_scope

    _seed(homes["default"], "chat-def")
    _settle_mtime(homes["default"])
    # worker's store file is unreadable: its slice fails into errors[].
    broken = Path(homes["worker"]) / "state.db"
    broken.write_bytes(b"definitely-not-an-sqlite-file")
    first = client.get("/api/profiles/sessions/sidebar").json()
    assert first.get("errors"), "worker's unreadable store must report an error row"

    # The error payload must not park in front of the recovery.
    broken.unlink()
    from tests.fixtures.storage_seed import seed_messages, seed_session

    with open_persistence(profile_scope(home=homes["worker"])) as db:
        seed_session(db, "chat-worker", "cli")
        seed_messages(db, "chat-worker", {"role": "user", "content": "hi"})
    _settle_mtime(homes["worker"])
    second = client.get("/api/profiles/sessions/sidebar").json()
    assert not second.get("errors")
    assert "chat-worker" in _recents_ids(second)


def test_route_local_kill_switch_bypasses_everything(client, homes, open_counts, monkeypatch):
    _seeded_stores(homes)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 0.0)
    client.get("/api/profiles/sessions/sidebar")
    cold = sum(open_counts.values())
    client.get("/api/profiles/sessions/sidebar")
    assert sum(open_counts.values()) == cold * 2  # every poll pays the full scan


def test_shared_kill_switch_bypasses_the_sidebar_layers(client, homes, open_counts, monkeypatch):
    _seeded_stores(homes)
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    client.get("/api/profiles/sessions/sidebar")
    cold = sum(open_counts.values())
    client.get("/api/profiles/sessions/sidebar")
    assert sum(open_counts.values()) == cold * 2
