"""Idle-scope reaper (gateway/worker_scope_reaper.py, t_7ecb3de3): verdict and grace rules.

The reaper stops a ``hermes-worker-*`` scope only when the owning worker is provably
terminal — cron execution store, Kanban run rows, gateway-generation identity — and
where no store can speak (absent rows, unknown shapes) only when the member age passes
a generous orphan floor. Stopping further requires the unit to have been a candidate
across sweeps spanning the grace window. What these tests pin is exactly the fail-open
direction: a live worker's scope, an ambiguous store, or a young candidate is NEVER
stopped; and every terminal shape gets stopped exactly once the grace elapses, with
the stop rate bounded per sweep.
"""
import sqlite3

import pytest

import gateway.worker_scope_reaper as reaper


@pytest.fixture(autouse=True)
def _clean_state():
    saved = (dict(reaper._OWNED), dict(reaper._STALE), reaper._thread)
    reaper._OWNED.clear()
    reaper._STALE.clear()
    yield
    reaper._OWNED.clear()
    reaper._OWNED.update(saved[0])
    reaper._STALE.clear()
    reaper._STALE.update(saved[1])
    reaper._thread = saved[2]


_GRACE = 900.0


@pytest.fixture
def knobs(monkeypatch):
    values = {"scope_reaper_grace_seconds": _GRACE,
              "scope_reaper_orphan_max_age_seconds": 86400.0,
              "scope_reaper_max_stops_per_sweep": 5}
    monkeypatch.setattr(reaper, "_setting", lambda name: values[name])
    return values


def _members(monkeypatch, pids, age):
    """Members with a fixed oldest age: the age-seam every absent-row / unknown-shape
    verdict needs (the stopped fixture stubs members to []; these tests override)."""
    monkeypatch.setattr(reaper, "_member_pids", lambda unit: list(pids))
    monkeypatch.setattr(reaper, "_oldest_member_age", lambda pids: age)


@pytest.fixture
def stopped(monkeypatch):
    calls = []
    monkeypatch.setattr(reaper, "_stop_unit", lambda unit, members: (calls.append(unit), True)[1])
    monkeypatch.setattr(reaper, "_member_pids", lambda unit: [])
    return calls


def _units(monkeypatch, *units):
    monkeypatch.setattr(reaper, "_list_scopes", lambda: set(units))


def test_live_owned_scope_is_never_stopped(monkeypatch, stopped):
    _units(monkeypatch, "hermes-worker-session-g1-alpha-warm-0123456789ab.scope")
    unit = "hermes-worker-session-g1-alpha-warm-0123456789ab.scope"
    reaper.register_owned_scope(unit, lambda: True)
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []


def test_owned_scope_stops_once_worker_dies_and_grace_elapses(monkeypatch, knobs, stopped):
    unit = "hermes-worker-session-g1-alpha-warm-0123456789ab.scope"
    alive = {"yes": True}
    _units(monkeypatch, unit)
    reaper.register_owned_scope(unit, lambda: alive["yes"])
    reaper.sweep_once(now=0.0)
    assert stopped == []
    alive["yes"] = False
    reaper.sweep_once(now=10.0)  # first stale sighting: nothing dies yet
    assert stopped == []
    reaper.sweep_once(now=10.0 + _GRACE - 1)
    assert stopped == []
    reaper.sweep_once(now=10.0 + _GRACE + 1)
    assert stopped == [unit]


def test_worker_reviving_within_grace_cancels_the_sighting(monkeypatch, knobs, stopped):
    unit = "hermes-worker-session-g1-alpha-warm-0123456789ab.scope"
    alive = {"yes": False}
    _units(monkeypatch, unit)
    reaper.register_owned_scope(unit, lambda: alive["yes"])
    reaper.sweep_once(now=0.0)
    alive["yes"] = True  # the poll raced; the worker is alive again
    reaper.sweep_once(now=_GRACE * 2)
    assert stopped == []
    assert unit not in reaper._STALE


def test_registry_prunes_units_that_left_the_listing(monkeypatch):
    unit = "hermes-worker-session-g1-alpha-warm-0123456789ab.scope"
    _units(monkeypatch)  # systemd no longer lists it
    reaper.register_owned_scope(unit, lambda: False)
    reaper.sweep_once(now=0.0)
    assert unit not in reaper._OWNED


def test_cron_absent_row_fails_open_below_the_orphan_floor(monkeypatch, knobs, stopped):
    # The measured live-worker-with-no-row case (t_7ecb3de3 dry-run): a young member's
    # absent-row scope must NEVER be stopped.
    unit = "hermes-worker-cron-job1-exec-abc.scope"
    _units(monkeypatch, unit)
    from cron import executions
    monkeypatch.setattr(executions, "get_execution", lambda exec_id: None)
    _members(monkeypatch, [1234], age=60.0)
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []
    assert unit not in reaper._STALE


def test_cron_absent_row_past_the_orphan_floor_is_reaped(monkeypatch, knobs, stopped):
    # The card's headline scenario: execution row pruned long ago, leaked `op daemon`
    # member aged 4.9 days — absence + age condemns, grace then stops it.
    unit = "hermes-worker-cron-8a424ba4c735-exec-a71ef78838604956aed1a56f55d043c2.scope"
    _units(monkeypatch, unit)
    from cron import executions
    monkeypatch.setattr(executions, "get_execution", lambda exec_id: None)
    _members(monkeypatch, [9248], age=4.9 * 86400)
    reaper.sweep_once(now=0.0)
    assert stopped == []  # grace still owed
    reaper.sweep_once(now=_GRACE + 1)
    assert stopped == [unit]


def test_cron_live_execution_is_never_reaped(monkeypatch, knobs, stopped):
    unit = "hermes-worker-cron-job1-exec-abc.scope"
    _units(monkeypatch, unit)
    from cron import executions
    monkeypatch.setattr(executions, "get_execution", lambda exec_id: {"status": "running"})
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []
    assert unit not in reaper._STALE


def test_cron_terminal_status_is_reaped(monkeypatch, knobs, stopped):
    unit = "hermes-worker-cron-job1-exec-abc.scope"
    _units(monkeypatch, unit)
    from cron import executions
    monkeypatch.setattr(executions, "get_execution", lambda exec_id: {"status": "unknown"})
    reaper.sweep_once(now=0.0)
    reaper.sweep_once(now=_GRACE + 1)
    assert stopped == [unit]


def test_malformed_cron_shape_gets_no_verdict(monkeypatch, knobs, stopped):
    unit = "hermes-worker-cron-job1.scope"  # no -exec- segment: cannot name an execution
    _units(monkeypatch, unit)
    from cron import executions
    monkeypatch.setattr(executions, "get_execution", lambda exec_id: pytest.fail("must not look up"))
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []


def _board(tmp_path, slug, rows):
    db = tmp_path / slug / "kanban.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, outcome TEXT)")
    conn.executemany("INSERT INTO task_runs VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return tmp_path


def test_kanban_terminal_run_is_reaped_others_are_not(monkeypatch, knobs, stopped, tmp_path):
    from hermes_cli import kanban_db
    root = _board(tmp_path, "hermes-agent", [(101, "t_aaa", "completed"), (102, "t_bbb", None)])
    # a second board with a corrupt file must not veto verdicts from readable ones
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "kanban.db").write_bytes(b"not a database")
    monkeypatch.setattr(kanban_db, "boards_root", lambda: root)
    _units(monkeypatch, "hermes-worker-kanban-t_aaa-run-101.scope",
           "hermes-worker-kanban-t_bbb-run-102.scope")
    for now in (0.0, _GRACE + 1):
        reaper.sweep_once(now=now)
    assert stopped == ["hermes-worker-kanban-t_aaa-run-101.scope"]


def test_kanban_run_absent_everywhere_fails_open(monkeypatch, knobs, stopped, tmp_path):
    from hermes_cli import kanban_db
    root = _board(tmp_path, "hermes-agent", [])
    monkeypatch.setattr(kanban_db, "boards_root", lambda: root)
    _units(monkeypatch, "hermes-worker-kanban-t_ccc-run-999.scope")
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []


def test_session_units_by_gateway_generation(monkeypatch, knobs, stopped):
    dead = "hermes-worker-session-g999999-s-0123456789ab.scope"
    foreign = "hermes-worker-session-g999998-s-0123456789ab.scope"
    _units(monkeypatch, dead, foreign)
    monkeypatch.setattr(reaper, "_pid_alive", lambda pid: pid == 999998)
    for now in (0.0, _GRACE + 1):
        reaper.sweep_once(now=now)
    assert stopped == [dead]  # the live foreign gateway keeps its worker


def test_unknown_shape_needs_old_members(monkeypatch, knobs, stopped):
    unit = "hermes-worker-handmade-thing.scope"
    _units(monkeypatch, unit)
    monkeypatch.setattr(reaper, "_member_pids", lambda unit: [4242])
    ages = {"age": 60.0}
    monkeypatch.setattr(reaper, "_oldest_member_age", lambda pids: ages["age"])
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []
    ages["age"] = 90000.0
    reaper.sweep_once(now=_GRACE * 20)
    reaper.sweep_once(now=_GRACE * 20 + _GRACE + 1)
    assert stopped == [unit]


def test_empty_scope_self_collects_untouched(monkeypatch, knobs, stopped):
    unit = "hermes-worker-handmade-thing.scope"
    _units(monkeypatch, unit)
    monkeypatch.setattr(reaper, "_member_pids", lambda unit: [])
    for now in (0.0, _GRACE * 10):
        reaper.sweep_once(now=now)
    assert stopped == []


def test_kanban_absent_row_past_the_orphan_floor_is_reaped(monkeypatch, knobs, stopped, tmp_path):
    """The kanban analogue of the measured op-daemon leak: no verdict from any board,
    but the member has outlived every real job — the floor, not a store row, condemns."""
    from hermes_cli import kanban_db
    root = _board(tmp_path, "hermes-agent", [])
    monkeypatch.setattr(kanban_db, "boards_root", lambda: root)
    unit = "hermes-worker-kanban-t_dddd-run-777.scope"
    _units(monkeypatch, unit)
    _members(monkeypatch, [7001], 100000.0)  # ~28h, no row anywhere
    reaper.sweep_once(now=0.0)
    reaper.sweep_once(now=_GRACE + 1)
    assert stopped == [unit]


def test_stop_budget_bounds_one_sweep(monkeypatch, knobs, stopped):
    units = tuple(f"hermes-worker-handmade-{n}.scope" for n in range(7))
    _units(monkeypatch, *units)
    monkeypatch.setattr(reaper, "_classify", lambda unit: True)
    reaper.sweep_once(now=0.0)
    reaper.sweep_once(now=_GRACE + 1)
    assert len(stopped) == 5  # budget; the rest wait for the next sweep
    reaper.sweep_once(now=_GRACE + 2)
    assert len(stopped) == 7


def test_failed_stop_retries_next_sweep(monkeypatch, knobs):
    unit = "hermes-worker-handmade-thing.scope"
    _units(monkeypatch, unit)
    monkeypatch.setattr(reaper, "_classify", lambda unit: True)
    result = {"ok": False}
    calls = []
    monkeypatch.setattr(reaper, "_member_pids", lambda unit: [])
    monkeypatch.setattr(reaper, "_stop_unit", lambda unit, members: (calls.append(unit), result["ok"])[1])
    reaper.sweep_once(now=0.0)
    reaper.sweep_once(now=_GRACE + 1)
    assert calls == [unit] and unit in reaper._STALE
    result["ok"] = True
    reaper.sweep_once(now=_GRACE + 2)  # the sighting survived the failed stop: retried at once
    assert calls == [unit, unit]
    assert unit not in reaper._STALE


@pytest.mark.platforms("linux")
def test_start_is_probe_and_config_gated(monkeypatch):
    from gateway import systemd_scope  # nmm home of the scope family

    def _fake_loop():
        pass

    monkeypatch.setattr(reaper, "_loop", _fake_loop)
    monkeypatch.setattr(reaper, "_setting", lambda name: False)
    reaper.start_scope_reaper()
    assert reaper._thread is None
    monkeypatch.setattr(reaper, "_setting", lambda name: True)
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available", lambda: False)
    reaper.start_scope_reaper()
    assert reaper._thread is None
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available", lambda: "/usr/bin/systemd-run")
    reaper.start_scope_reaper()
    assert reaper._thread is not None
    reaper._thread.join(timeout=5)
