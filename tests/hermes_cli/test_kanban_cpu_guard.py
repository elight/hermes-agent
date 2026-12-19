"""CPU-load lane of the kanban spawn budget (t_bf3a5f0f).

Mirror of ``test_kanban_memory_guard.py`` for the load convoy that starved the
voice path on 2026-12-09 (34 scope launches in 10 min -> load1 82 on 28 cores):
critical load must defer spawns without dropping tasks, elevated must cap the
tick at one, unknown must not restrict, and the lane must never widen a
tighter budget. Attribution rule: when memory already froze the tick, the CPU
lane never runs and stays out of the telemetry.

Seam: :func:`hermes_cli.kanban_db_dispatch.host_pressure.cpu_pressure_level`
— the module-level function ``_tick_spawn_budget`` resolves at call time.
"""

from __future__ import annotations

import time as _time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch import host_pressure

# tests/lessons/hermes-agent-module-identity.md — these are flat modules and
# dispatch re-execs; resolve live (this import is at test-module scope, which
# pytest's per-file collection makes the live one; patches below go through
# the objects bound here, resolved fresh per collection).


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB (memory-guard fixture)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


GIB = 1024 * 1024


def _fake_spawn_factory(spawns):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    return fake_spawn


def test_critical_cpu_spawns_nothing(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: "critical")
    spawns = []
    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert not spawns
    assert not res.spawned
    assert res.cpu_pressure == "critical"


def test_critical_cpu_defers_not_drops(kanban_home, all_assignees_spawnable, monkeypatch):
    """Tasks skipped under critical load stay 'ready' and spawn once load clears."""
    level = {"value": "critical"}
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: level["value"])
    spawns = []
    with kbc.connect() as conn:
        task = kb.create_task(conn, title="a", assignee="alice")
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
        assert not spawns
        row = kb.get_task(conn, task)
        assert row is not None and row.status == "ready"

        level["value"] = "ok"
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert spawns == [task]
    assert res.cpu_pressure is None


def test_elevated_cpu_spawns_at_most_one(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: "elevated")
    spawns = []
    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert len(spawns) == 1
    assert len(res.spawned) == 1
    assert res.cpu_pressure == "elevated"


def test_elevated_cpu_never_widens_tighter_budget(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    """CPU elevated clamps to 1 but a budget of 0 (lane spent) stays 0."""
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: "elevated")
    spawns = []
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
        running = kb.create_task(conn, title="other", assignee="bob")
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock='x', claim_expires=? "
            "WHERE id = ?",
            (int(_time.time()) + 600, running),
        )
        conn.commit()
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=1)
    assert not spawns  # global budget consumed -> 0; the CPU lane must not raise it
    assert not res.spawned
    # A cap-saturated tick returns before the CPU lane: telemetry must not
    # blame CPU for a hold the concurrency caps caused.
    assert res.cpu_pressure is None


def test_unknown_cpu_imposes_no_restriction(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    """Fail-open doctrine: 'could not read load' must not gate dispatch."""
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: "unknown")
    spawns = []
    with kbc.connect() as conn:
        for title in ("a", "b", "c"):
            kb.create_task(conn, title=title, assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert len(spawns) == 3
    assert res.cpu_pressure is None


def test_critical_memory_owns_attribution(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    """Memory-critical returns before the CPU lane runs: cpu_pressure stays
    None so telemetry names the pressure that actually froze the tick."""
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {
        "mem_available_kib": 32 * 1024, "mem_total_kib": 1 * GIB})
    monkeypatch.setattr(host_pressure, "cpu_pressure_level", lambda: "critical")
    spawns = []
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert not spawns
    assert res.memory_pressure == "critical"
    assert res.cpu_pressure is None
