"""Parked profiles must be visible to worker discovery and to the dispatcher (t_ebf377a1).

``hermes -p X gateway stop`` leaves a ``gateway.parked`` marker in the profile
home as the persistent intent that nothing serves the profile. Before this fix
neither consumer read it: worker discovery saw a dead gateway's lock record as
"starting" and burned the full owner-attach deadline (300 s measured) before
exiting 1, and the dispatcher kept spawning such workers and booked every death
as a card failure toward ``gave_up`` — 235 dead runs across 8 boards on this
fleet. Acceptance: a parked profile's client fast-fails with a terminal parked
verdict, and its cards are suppressed-with-reason instead of spawned.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch import spawn_gate


def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _parked_profile(home: Path, name: str) -> Path:
    """A profile home carrying the marker ``gateway stop`` leaves behind."""
    ph = home / "profiles" / name
    ph.mkdir(parents=True, exist_ok=True)
    (ph / "gateway.parked").touch()
    return ph


# ---------------------------------------------------------------- discovery


def test_park_marker_outranks_active_owner_lock(tmp_path):
    """The whole bug class: a stop may leave its lock record behind; with the
    park marker present the verdict must be the terminal ``parked``, not the
    lock-derived ``starting`` that made every client wait out a deadline."""
    from hermes_cli.gateway_runtime_discovery import missing_owner_state

    home = tmp_path / "parky"
    home.mkdir()
    (home / "gateway.parked").touch()
    lock = home / "gateway.lock"
    lock.write_text('{"pid": 99999999}\n')
    import fcntl
    with open(lock, "r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an "active" owner record
        assert missing_owner_state(home) == "parked"


def test_no_marker_lock_semantics_unchanged(tmp_path):
    """Without the marker the pre-existing classification is untouched:
    a free lock is ``absent``, a flock-held lock is still ``starting`` (the
    start-before-pid reservation the parked check must not disturb)."""
    from hermes_cli.gateway_runtime_discovery import missing_owner_state

    home = tmp_path / "free"
    home.mkdir()
    assert missing_owner_state(home) == "absent"
    lock = home / "gateway.lock"
    lock.write_text("{}\n")
    import fcntl
    with open(lock, "r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert missing_owner_state(home) == "starting"


def test_default_root_marker_is_ignored(tmp_path, monkeypatch):
    """Parking "default" is a host-gateway stop, never a marker (profiles_to_serve
    ignores it). A stale root marker must not fast-fail every client of the host."""
    from hermes_cli.gateway_runtime_discovery import missing_owner_state

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    root = tmp_path / ".hermes"
    root.mkdir()
    (root / "gateway.parked").touch()
    assert missing_owner_state(root) == "absent"


def test_parked_discovery_is_terminal_and_fast(tmp_path, monkeypatch):
    """A client of a parked profile with no control socket gets the terminal
    ``inaccessible``/``profile_parked`` verdict naming the profile — in well
    under one second, not after a wait-out."""
    home = _isolated_home(tmp_path, monkeypatch)
    ph = _parked_profile(home, "sleepy")
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    started = time.monotonic()
    verdict = discover_gateway_endpoint(ph, timeout=2.0)
    elapsed = time.monotonic() - started
    assert verdict.state == "inaccessible"
    assert verdict.reason_code == "profile_parked"
    assert "sleepy" in (verdict.detail or "")
    assert elapsed < 2.0, f"parked discovery waited {elapsed:.1f}s"


def test_parked_verdict_is_not_restartable():
    """The worker/client retry ladder (gateway_owner_restart.restartable) must
    treat the parked error as final — a retry loop cannot unpark a profile."""
    from hermes_cli.gateway_client import GatewayUnavailableError
    from hermes_cli.gateway_owner_restart import restartable

    exc = GatewayUnavailableError(
        "Gateway inaccessible: profile_parked (profile 'sleepy' is parked)",
        "inaccessible", "profile_parked")
    assert restartable(exc) is False


# ---------------------------------------------------------------- dispatcher


def test_parked_assignee_never_spawned_and_event_named_once(tmp_path, monkeypatch):
    """The spawn gate refuses before the claim: no worker, no failure counted,
    the card stays in ready with a ``skipped_parked`` board event naming the
    profile — written once, never by a dry run."""
    home = _isolated_home(tmp_path, monkeypatch)
    _parked_profile(home, "sleepy")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="demo", assignee="sleepy")
        spawned: list[str] = []
        res = kbd.dispatch_once(conn, dry_run=True,
                                spawn_fn=lambda task, _ws: spawned.append(task.assignee) or 4242)
        assert res.skipped_parked == [(tid, "sleepy")] and not res.spawned and not spawned
        assert "skipped_parked" not in [e.kind for e in kb.list_events(conn, tid)]
        for _ in range(3):
            res = kbd.dispatch_once(conn,
                                    spawn_fn=lambda task, _ws: spawned.append(task.assignee) or 4242)
        task = kb.get_task(conn, tid)
        kinds = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
    assert res.skipped_parked == [(tid, "sleepy")]
    assert not res.spawned and not spawned
    assert not res.crashed and not res.auto_blocked
    assert task is not None and task.status == "ready" and task.claim_lock is None
    matches = [p for (k, p) in kinds if k == "skipped_parked"]
    assert matches, f"no per-task parked-skip event, kinds={[k for k, _ in kinds]}"
    assert isinstance(matches[0], dict) and matches[0].get("assignee") == "sleepy"
    assert len(matches) == 1, "parked skip must not append one row per tick"


def test_parked_card_spawns_after_unpark(tmp_path, monkeypatch):
    """Parked is operator-restorable: removing the marker (what
    ``hermes -p X gateway start`` does) makes the very next tick spawn again."""
    home = _isolated_home(tmp_path, monkeypatch)
    ph = _parked_profile(home, "sleepy")
    monkeypatch.setattr(spawn_gate, "_PARKED_CHECK_TTL_SECONDS", 0.0)
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="demo", assignee="sleepy")
        spawned: list[str] = []
        res = kbd.dispatch_once(conn,
                                spawn_fn=lambda task, _ws: spawned.append(task.assignee) or 4242)
        assert res.skipped_parked == [(tid, "sleepy")] and not spawned
        (ph / "gateway.parked").unlink()
        res = kbd.dispatch_once(conn,
                                spawn_fn=lambda task, _ws: spawned.append(task.assignee) or 4242)
    assert not res.skipped_parked
    assert [t for (t, _who, _ws) in res.spawned] == [tid]
    assert spawned == ["sleepy"]


def test_default_assignee_never_parked_by_root_marker(tmp_path, monkeypatch):
    """A stale marker on the default root must not starve every ``default`` card."""
    home = _isolated_home(tmp_path, monkeypatch)
    (home / "gateway.parked").touch()
    assert kbd._assignee_is_parked("default") is False


def test_parked_queue_is_correctly_idle_not_stuck(tmp_path, monkeypatch):
    """``has_spawnable_ready``/``has_spawnable_review`` feed the dispatcher's
    stuck-warning counter: a queue waiting only on a parked profile is
    correctly idle — it must not drive the 'dispatcher stuck... check profile
    health' warning storm, and must light up again when unparked."""
    home = _isolated_home(tmp_path, monkeypatch)
    ph = _parked_profile(home, "sleepy")
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    with kbc.connect() as conn:
        kb.create_task(conn, title="demo", assignee="sleepy")
        assert kbd.has_spawnable_ready(conn) is False
        (ph / "gateway.parked").unlink()
        spawn_gate._parked_check_cache.clear()
        assert kbd.has_spawnable_ready(conn) is True
