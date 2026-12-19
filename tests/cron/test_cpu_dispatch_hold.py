"""A critical host CPU load holds the whole cron tick before the advance (t_bf3a5f0f).

The 2026-12-09 voice-path incident: 45 systemd-run worker/probe launches in 10
minutes drove load1 38 -> 82 on 28 cores; cron's interval-aligned fan-out owned
~70% of it, and the in-process ticker had no load gate at all. Critical load
must hold the tick in exactly the drain-hold shape — recurring jobs keep their
due state (the at-most-once ``advance_next_runs`` has not run), one-shots get
their grace counted from the hold's end via ``dispatch_hold`` — and elevated
load must serialize the per-tick pool (the convoy was three workers fired in
the SAME second).

Seam: ``cron.scheduler_tick._cpu_pressure_level`` (fail-open module function).
"""

from datetime import datetime, timedelta, UTC

import pytest

from cron import scheduler_tick as st
from cron.dispatch_hold import read as read_hold
from cron.jobs import get_due_jobs, load_jobs, save_jobs


@pytest.fixture()
def cron_store(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    (tmp_path / "cron").mkdir()
    return tmp_path


def _interval_job(jid, due_at):
    return {
        "id": jid, "name": jid, "prompt": "x",
        "schedule": {"kind": "interval", "minutes": 60},
        "next_run_at": due_at.isoformat(), "last_run_at": None,
        "enabled": True, "state": "scheduled",
        "deliver": "local", "run_claim": None, "fire_claim": None,
    }


def _due_now(jid="convoy-job"):
    return _interval_job(jid, datetime.now(UTC) - timedelta(seconds=60))


class _FakePool:
    """Records nothing; the pool SIZE is captured by the fake factory."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _script_tick(monkeypatch, level, configured):
    """Run one tick with a scripted load level and configured max_parallel;
    return the ``max_workers`` the parallel pool was created with (the fact
    under test). Submission is stubbed out — jobs must not actually run."""
    sizes = []

    def fake_pool(max_workers=None):
        sizes.append(max_workers)
        return _FakePool()

    monkeypatch.setattr(st, "_cpu_pressure_level", lambda: level)
    monkeypatch.setattr(
        "cron.scheduler._resolve_max_parallel_workers", lambda: configured)
    monkeypatch.setattr("cron.scheduler._get_parallel_pool", fake_pool)
    monkeypatch.setattr("cron.scheduler._submit_with_guard", lambda *a, **k: None)
    st.tick(verbose=False, sync=True)
    return sizes[0]


def test_critical_cpu_holds_the_tick_and_keeps_jobs_due(cron_store, monkeypatch):
    job = _due_now()
    save_jobs([job])
    monkeypatch.setattr(st, "_cpu_pressure_level", lambda: "critical")

    assert st.tick(verbose=False, sync=True) == 0

    # Recurring bookkeeping untouched: no advance, job still scheduled.
    kept = load_jobs()[0]
    assert kept["next_run_at"] == job["next_run_at"]

    # The hold is stamped for dispatch_hold's one-shot-grace machinery.
    held = read_hold(cron_store / "cron")
    assert held is not None and held["since"] <= held["last"]


def test_recovered_load_still_sees_the_job_due(cron_store, monkeypatch):
    """Held, not missed: after one held tick the SAME due scan still lists it."""
    save_jobs([_due_now("later-job")])
    monkeypatch.setattr(st, "_cpu_pressure_level", lambda: "critical")
    assert st.tick(verbose=False, sync=True) == 0

    monkeypatch.setattr(st, "_cpu_pressure_level", lambda: "ok")
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: datetime.now(UTC))
    due_ids = [d["id"] for d in get_due_jobs()]
    assert due_ids == ["later-job"]


def test_unknown_cpu_never_holds(cron_store, monkeypatch):
    """Fail-open: an unreadable /proc must not silence cron — the tick reaches
    the pool with the UNBOUNDED config (None), exactly as before this guard."""
    save_jobs([_due_now("a")])
    assert _script_tick(monkeypatch, "unknown", None) is None


def test_ok_cpu_leaves_the_configured_cap_alone(cron_store, monkeypatch):
    save_jobs([_due_now("a"), _due_now("b")])
    assert _script_tick(monkeypatch, "ok", 3) == 3


def test_elevated_cpu_serializes_the_pool(cron_store, monkeypatch):
    """Unbounded config (the incident's shape: max_parallel_jobs unset) runs
    due jobs one at a time while load is elevated."""
    save_jobs([_due_now("a"), _due_now("b")])
    assert _script_tick(monkeypatch, "elevated", None) == 1


def test_elevated_cpu_clamps_a_larger_config(cron_store, monkeypatch):
    save_jobs([_due_now("a"), _due_now("b")])
    assert _script_tick(monkeypatch, "elevated", 3) == 1
