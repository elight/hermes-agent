"""``/api/cron/jobs`` on the SHARED bounded-staleness cache (t_e6386ba6, card 8989).

The route re-read EVERY profile's jobs.json on EVERY poll (19 profiles / 120 jobs
measured 718 ms pure compute per sweep on deployed head a03873de12a, ~3.0 s mean in
service behind the gateway GIL, p95 9.2 s). This suite pins the fold onto
``tui_gateway.session_list_cache`` (the house pattern: t_990f9134 tree fold, sidebar
t_15ff704c):

* a warm poll performs ZERO store reads — the slice is served from the cache;
* a mutation THIS process made through the cron seam (create/update/pause/resume/
  remove/cancel/note-fire-failure) busts the owning profile's slice: the NEXT poll
  shows it (read-after-write; TTL is only the backstop);
* an out-of-process write (SETTLED jobs.json change) is a proven change: visible on
  the very next poll too;
* ``scheduler_heartbeat_age_s`` is re-read per poll — never served stale from cache
  (the dashboard's "scheduler stopped ticking" diagnostic stays honest);
* a profile without a jobs.json has no signature and is never cached
  (asymmetric-None doctrine): its first write is seen on the next poll;
* a failed read is never cached;
* ``HERMES_SESSION_LIST_CACHE_TTL_S<=0`` (module attribute in tests) bypasses.

Harness cloned from ``test_web_server_cron_profiles.py`` (profile isolation) and
``test_profiles_sidebar_shared_cache.py`` (cache discipline: settled mtimes with a
FIXED past ns, no wall-clock sleeps).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import hermes_cli.web_routers.cron as cron_routes
import hermes_cli.web_server_cron as wsc
from tui_gateway import session_list_cache as slc

# FIXED past ns for settle stamps (wiki playbook pitfall #3: per-call
# ``time.time_ns() - 60e9`` makes two settles seconds apart differ and fakes a flap).
_SETTLED_NS = time.time_ns() - 60 * 10**9


@pytest.fixture(autouse=True)
def _fresh_caches():
    slc.reset()
    yield
    slc.reset()


@pytest.fixture()
def isolated_profiles(tmp_path, monkeypatch):
    """Default home + one named profile, cron dirs ready (clone of the sibling route
    suite's fixture)."""
    from hermes_cli import profiles

    default_home = tmp_path / ".hermes"
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker_alpha"

    for home in (default_home, worker_home):
        (home / "cron").mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("model: test-model\n", encoding="utf-8")

    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)
    return {"default": default_home, "worker_alpha": worker_home}


@pytest.fixture()
def client(isolated_profiles):
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


@pytest.fixture()
def list_reads(monkeypatch):
    """Count ``cron.jobs.list_jobs`` executions — the store-read seam the cache
    must eliminate on a warm poll."""
    from cron import jobs as cron_jobs

    counts = {"n": 0}
    real = cron_jobs.list_jobs

    def counting(*args, **kwargs):
        counts["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(cron_jobs, "list_jobs", counting)
    return counts


def _settle_jobs_json(home: Path) -> None:
    path = home / "cron" / "jobs.json"
    if path.exists():
        os.utime(path, ns=(_SETTLED_NS, _SETTLED_NS))


def _add_job_directly(home: Path, name: str) -> None:
    """Out-of-process write: append a job straight to jobs.json, then SETTLE the
    mtime so the signature reads settled-settled-changed."""
    jobs_file = home / "cron" / "jobs.json"
    data = json.loads(jobs_file.read_text(encoding="utf-8-sig")) if jobs_file.exists() else {"jobs": []}
    jobs = data["jobs"] if isinstance(data, dict) else data
    jobs.append({"id": f"{name}-id", "name": name, "prompt": f"{name} prompt",
                 "schedule": "every 1h", "enabled": True, "state": "active"})
    jobs_file.write_text(json.dumps(data), encoding="utf-8")
    _settle_jobs_json(home)


def _seed_via_seam(home_key: str, **kw):
    kw.setdefault("prompt", "p")
    kw.setdefault("schedule", "every 1h")
    return wsc._call_cron_for_profile(home_key, "create_job", **kw)


# ── warm poll performs zero store reads ─────────────────────────────────────


def test_warm_poll_performs_no_store_read(isolated_profiles, list_reads):
    _seed_via_seam("default")
    _settle_jobs_json(isolated_profiles["default"])

    first = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert list_reads["n"] == 1
    again = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert list_reads["n"] == 1, "warm poll must not re-read jobs.json"
    assert again == first


def test_warm_poll_shape_matches_cold(isolated_profiles, list_reads):
    _seed_via_seam("worker_alpha")
    _settle_jobs_json(isolated_profiles["worker_alpha"])
    cold = wsc._call_cron_for_profile("worker_alpha", "list_jobs", True)
    warm = wsc._call_cron_for_profile("worker_alpha", "list_jobs", True)
    assert list_reads["n"] == 1
    assert warm == cold
    row = warm[0]
    assert row["profile"] == "worker_alpha"
    assert row["profile_name"] == "worker_alpha"
    assert row["hermes_home"] == str(isolated_profiles["worker_alpha"])
    assert row["is_default_profile"] is False


def test_returned_rows_are_isolated_from_the_cache(isolated_profiles):
    _seed_via_seam("default")
    first = wsc._call_cron_for_profile("default", "list_jobs", True)
    first[0]["prompt"] = "MUTATED BY CALLER"
    first[0]["skills"].append("poison")  # nested list: shallow sharing would leak
    second = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert second[0]["prompt"] == "p"
    assert second[0]["skills"] == []


# ── mutation taps: read-after-write on the very next poll ──────────────────


def test_create_via_seam_visible_on_next_poll(isolated_profiles, list_reads):
    assert wsc._call_cron_for_profile("default", "list_jobs", True) == []  # cold
    _seed_via_seam("default", prompt="fresh")
    listed = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert [j["prompt"] for j in listed] == ["fresh"]
    assert list_reads["n"] == 2  # exactly one recompute paid


def test_update_and_remove_via_seam_bust(isolated_profiles):
    job = _seed_via_seam("default")
    assert wsc._call_cron_for_profile("default", "list_jobs", True)[0]["prompt"] == "p"
    wsc._mutate_cron_for_profile("default", "update_job", job["id"], {"name": "renamed"})
    assert wsc._call_cron_for_profile("default", "list_jobs", True)[0]["name"] == "renamed"
    assert wsc._mutate_cron_for_profile("default", "remove_job", job["id"]) is True
    assert wsc._call_cron_for_profile("default", "list_jobs", True) == []


def test_pause_resume_note_fire_failure_bust(isolated_profiles):
    """Every mutation function reachable through the seam shares ONE bust tap."""
    job = _seed_via_seam("default")
    wsc._call_cron_for_profile("default", "list_jobs", True)
    wsc._call_cron_for_profile("default", "pause_job", job["id"])
    assert wsc._call_cron_for_profile("default", "list_jobs", True)[0]["state"] == "paused"
    wsc._call_cron_for_profile("default", "resume_job", job["id"])
    assert wsc._call_cron_for_profile("default", "list_jobs", True)[0]["state"] != "paused"
    wsc._call_cron_for_profile("default", "note_fire_forward_failure", job["id"], "boom")
    listed = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert listed[0]["last_fire_error"]["detail"] == "boom"


# ── out-of-process writes ride the settled signature ────────────────────────


def test_settled_out_of_process_write_visible_next_poll(isolated_profiles, list_reads):
    _add_job_directly(isolated_profiles["default"], "one")
    assert [j["name"] for j in wsc._call_cron_for_profile("default", "list_jobs", True)] == ["one"]
    assert list_reads["n"] == 1

    _add_job_directly(isolated_profiles["default"], "two")
    listed = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert sorted(j["name"] for j in listed) == ["one", "two"]
    assert list_reads["n"] == 2, "a settled store move is a proven change: recompute"


def test_absent_jobs_json_never_caches(isolated_profiles, list_reads):
    """No jobs.json -> no signature -> the cache never parks an answer: each poll
    reads, and the file's first appearance is seen on the very next poll."""
    for _ in range(2):
        assert wsc._call_cron_for_profile("worker_alpha", "list_jobs", True) == []
    assert list_reads["n"] == 2
    _add_job_directly(isolated_profiles["worker_alpha"], "first")
    assert [j["name"] for j in wsc._call_cron_for_profile("worker_alpha", "list_jobs", True)] == ["first"]


# ── heartbeat stays live on cache hits ──────────────────────────────────────


def test_heartbeat_age_is_live_on_cache_hits(isolated_profiles, list_reads):
    marker = isolated_profiles["default"] / "cron" / "ticker_heartbeat"
    marker.write_text(f"{time.time() - 900} 4242", encoding="utf-8")
    _seed_via_seam("default")
    _settle_jobs_json(isolated_profiles["default"])

    first = wsc._call_cron_for_profile("default", "list_jobs", True)
    marker.write_text(f"{time.time()} 4242", encoding="utf-8")
    second = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert list_reads["n"] == 1  # slice came from cache…
    assert first[0]["scheduler_heartbeat_age_s"] > 800
    assert second[0]["scheduler_heartbeat_age_s"] < 60  # …but the age is re-read


# ── failed reads are never cached ───────────────────────────────────────────


def test_failed_list_is_not_cached(isolated_profiles):
    from cron import jobs as cron_jobs

    def boom(*args, **kwargs):
        raise RuntimeError("store unreadable")

    _add_job_directly(isolated_profiles["default"], "one")
    # Direct set/restore: monkeypatch.undo() would ALSO undo the fixture's profile
    # isolation patches (same function-scoped instance).
    real = cron_jobs.list_jobs
    cron_jobs.list_jobs = boom
    try:
        with pytest.raises(RuntimeError):  # store faults propagate (unchanged behavior)
            wsc._call_cron_for_profile("default", "list_jobs", True)
    finally:
        cron_jobs.list_jobs = real
    assert list(slc.CRON_JOBS._entries) == [], "a failed read must not be cached"
    listed = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert [j["name"] for j in listed] == ["one"]


# ── kill switch ─────────────────────────────────────────────────────────────


def test_ttl_zero_bypasses_the_cache(isolated_profiles, list_reads, monkeypatch):
    _seed_via_seam("default")
    _settle_jobs_json(isolated_profiles["default"])
    monkeypatch.setattr(slc, "_CACHE_TTL_SECONDS", 0.0)
    for expected in (1, 2):
        wsc._call_cron_for_profile("default", "list_jobs", True)
        assert list_reads["n"] == expected


# ── route-level fan-out + acceptance-shaped freshness ───────────────────────


def test_all_fanout_shares_per_profile_slices(isolated_profiles, list_reads):
    _seed_via_seam("default", prompt="d")
    _seed_via_seam("worker_alpha", prompt="w")
    _settle_jobs_json(isolated_profiles["default"])
    _settle_jobs_json(isolated_profiles["worker_alpha"])

    both = cron_routes._list_cron_jobs_sync("all")
    assert sorted(j["profile"] for j in both) == ["default", "worker_alpha"]
    assert list_reads["n"] == 2

    again = cron_routes._list_cron_jobs_sync("all")
    assert sorted(j["profile"] for j in again) == ["default", "worker_alpha"]
    assert list_reads["n"] == 2, "warm fan-out pays zero store reads"

    # The single-profile seam reuses the fan-out's slice (one key per home).
    scoped = wsc._call_cron_for_profile("default", "list_jobs", True)
    assert [j["prompt"] for j in scoped] == ["d"]
    assert list_reads["n"] == 2


def test_route_create_update_freshness_spotcheck(client):
    """The card's freshness acceptance, at the route: create + update via the
    dashboard API, visible on the NEXT GET (mutation taps, not the TTL)."""
    assert client.get("/api/cron/jobs").json() == []
    created = client.post("/api/cron/jobs", json={
        "prompt": "acceptance job", "schedule": "every 1h", "name": "spotcheck"})
    assert created.status_code == 200
    job_id = created.json()["id"]

    listed = client.get("/api/cron/jobs").json()
    assert [j["name"] for j in listed if j["id"] == job_id] == ["spotcheck"]

    upd = client.put(f"/api/cron/jobs/{job_id}", json={"updates": {"name": "renamed-spotcheck"}})
    assert upd.status_code == 200
    listed = client.get("/api/cron/jobs").json()
    assert [j["name"] for j in listed if j["id"] == job_id] == ["renamed-spotcheck"]

    assert client.delete(f"/api/cron/jobs/{job_id}").status_code == 200
    assert [j for j in client.get("/api/cron/jobs").json() if j["id"] == job_id] == []
