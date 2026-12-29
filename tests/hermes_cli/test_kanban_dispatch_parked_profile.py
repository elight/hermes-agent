"""Parked assignee profile: defer the spawn instead of burning the retry budget.

A ``gateway.parked`` marker (``hermes -p X gateway stop``) removes the profile
from the host multiplexer's served list (``profiles_to_serve``), so no owner
gateway will ever answer worker admission. Spawning is doomed from the start:
the worker hangs ~300s, dies with "Kanban owner silent for 301s: Gateway
starting: deadline", the healer requeues, and the crash budget burns board-wide
while the profile stays parked (live incident 2026-12-05: board-wide
spawned=N crashed=N churn on the parked ``code-monkey`` profile).

The dispatcher now checks the marker before claiming: the card is deferred in
``ready`` (zero doomed workers, zero failure counted), one board-visible event
names the parked profile and the unpark verb, and the next tick after the
profile is served again spawns normally — no manual rescue.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _parked(home: Path, name: str) -> None:
    """Create a live profile directory and park it the way the gateway stop does."""
    profile = home / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "gateway.parked").write_text("stopped by operator\n", encoding="utf-8")


def _spawn_spy(calls: list):
    def _spawn(task, workspace, **_kw):
        calls.append(task.id)
        return 4242
    return _spawn


def test_parked_assignee_defers_without_spawn_or_budget_burn(kanban_home, all_assignees_spawnable):
    """The doomed-spawn gate: parked assignee -> deferred card, no worker
    process, no crash-budget burn, and the board shows the unpark verb."""
    _parked(kanban_home, "worker")
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="work for a parked profile", assignee="worker")
        assert kbd.has_spawnable_ready(conn) is False  # correctly idle, not stuck
        res = kbd.dispatch_once(conn, dry_run=False, spawn_fn=_spawn_spy(calls))
        task = kb.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
    assert calls == []  # zero doomed worker processes
    assert res.spawned == []
    assert res.skipped_parked_profile == [(tid, "worker")]
    assert task.status == "ready"  # deferred, NOT blocked/failed
    assert (task.consecutive_failures or 0) == 0  # zero retry-budget burn
    kinds = [k for k, _p in events]
    assert "skipped_parked_profile" in kinds
    payload = dict(events[kinds.index("skipped_parked_profile")][1])
    assert payload["assignee"] == "worker"
    assert "hermes -p worker gateway start" in payload["reason"]


def test_parked_defer_events_written_once_across_ticks(kanban_home, all_assignees_spawnable):
    """The deferral repeats every tick; the event must not (t_14777936 one-shot
    pattern). One row per tick would flood ``tail`` for as long as the profile
    stays parked."""
    _parked(kanban_home, "worker")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="queued behind a park", assignee="worker")
        for _ in range(3):
            res = kbd.dispatch_once(conn, dry_run=False, spawn_fn=lambda _t, _w: 4242)
        assert res.skipped_parked_profile == [(tid, "worker")]
        events = [e for e in kb.list_events(conn, tid) if e.kind == "skipped_parked_profile"]
    assert len(events) == 1


def test_dry_run_parked_defer_writes_no_event(kanban_home, all_assignees_spawnable):
    """dry_run must stay read-only like the nonspawnable gate."""
    _parked(kanban_home, "worker")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="dry tick", assignee="worker")
        res = kbd.dispatch_once(conn, dry_run=True)
        events = [e for e in kb.list_events(conn, tid) if e.kind == "skipped_parked_profile"]
    assert res.skipped_parked_profile == [(tid, "worker")]
    assert events == []


def test_unparked_profile_resumes_on_the_next_tick(kanban_home, all_assignees_spawnable):
    """Acceptance: when the profile is served again, the deferred card spawns
    with no manual intervention — no unblock, no reassign."""
    _parked(kanban_home, "worker")
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="queued behind a park", assignee="worker")
        res = kbd.dispatch_once(conn, dry_run=False, spawn_fn=_spawn_spy(calls))
        assert res.spawned == []
        (kanban_home / "profiles" / "worker" / "gateway.parked").unlink()
        assert kbd.has_spawnable_ready(conn) is True
        res = kbd.dispatch_once(conn, dry_run=False, spawn_fn=_spawn_spy(calls))
        task = kb.get_task(conn, tid)
    assert calls == [tid]
    assert [t for t, _a, _w in res.spawned] == [tid]
    assert task.status == "running"


def test_parked_marker_on_default_home_never_defers(kanban_home, all_assignees_spawnable):
    """``profiles_to_serve`` deliberately ignores a parked marker on the default
    home (stop the host gateway instead). A dispatcher that gated on it would
    deadlock the board: a running dispatcher IS proof the default owner is up."""
    (kanban_home / "gateway.parked").write_text("stale marker\n", encoding="utf-8")
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="default-home card", assignee="default")
        assert kbd.has_spawnable_ready(conn) is True
        res = kbd.dispatch_once(conn, dry_run=False, spawn_fn=_spawn_spy(calls))
    assert calls == [tid]
    assert res.skipped_parked_profile == []
    assert [t for t, _a, _w in res.spawned] == [tid]


def test_parked_suppression_is_reported(kanban_home, all_assignees_spawnable):
    """The stuck-warning suppression line must name parked deferrals, not the
    misleading \"check profile health\" (t_69607cbc precedent for the cap bucket)."""
    from hermes_cli.kanban_db_dispatch.suppression import describe_suppression
    _parked(kanban_home, "worker")
    with kbc.connect() as conn:
        kb.create_task(conn, title="parked work", assignee="worker")
        res = kbd.dispatch_once(conn, dry_run=True)
    text = describe_suppression([res])
    assert "parked" in text
    assert "worker" in text
