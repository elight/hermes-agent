"""Admission-class worker deaths must not masquerade as auth blockers (t_517e3b60).

Defect 3 of t_fcc0463e: after gateway restarts and ``hermes update`` drain windows,
death texts like ``Kanban owner refused: ... Gateway starting: deadline`` were read
as ``blocker_auth`` — the failure class that never self-clears — and the dispatcher
held ready queues fleet-wide ("0 workers spawned ... blocker_auth=*** The
2026-11-30 wave (t_62a6555f) then died the same class into limit-1 ``give_up``s.

Contract pinned here:
* admission-stamped death texts space the retry (``admission_cooldown``) then
  allow it — they NEVER produce ``blocker_auth``, even when captured output also
  contains 401/auth prose;
* genuine 401/402/auth text still produces ``blocker_auth`` while fresh;
* a stale auth stamp expires via the auth-blocker TTL, and
  :func:`kb.clear_failure_state` releases one without DB surgery;
* a whole-fleet admission death wave charges no retry budget and blocks nothing,
  while a real repeated-error wave still trips the breaker.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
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


# Shapes copied from the incident rows (island/gpud board DBs, 2026-11-20..30).
ADMISSION_DEATHS = [
    # update-drain / boot refusals with the worker's captured output riding along
    "pid 4101346 exited with code 1 [managed worker lost: managed_worker_failed] "
    "Worker's last output: 'Kanban owner refused: Kanban owner silent for 237s: "
    "Gateway starting: deadline Session: local-592b0723'",
    "pid 28817 exited with code 130 [managed worker lost: managed_worker_failed] "
    "Worker's last output: 'Session: local-1b22f047 Kanban owner refused: "
    "Kanban execution unknown; retained by owner'",
    "Kanban owner refused: Gateway draining: update_paused",
    "stale_lock=hermes:1402 [owner admission settled interrupted]",
    "spawn refused: missing_gateway_token",
    "worker closed without result [managed worker lost: managed_worker_lost]",
    "Gateway inaccessible: service_identity_unverified",
    # Mixed text: the owner refusal outranks auth prose in captured output —
    # the gateway owner never returns provider auth codes.
    "pid 9 exited with code 1 [managed worker lost: managed_worker_failed] "
    "Worker's last output: 'Kanban owner refused: Gateway draining: update_paused' "
    "context: HTTP 401 seen from some other component",
]

AUTH_DEATHS = [
    "HTTP 401 unauthorized from provider",
    "402 payment required — billing card declined",
    "provider authentication failed",
    "invalid api key supplied",
]


def _seed_stamped_task(conn, title: str, error_text: str, *, ended_at: int) -> str:
    """Task back at ``ready`` with a just-closed non-crash run and a stamped error.

    ``spawn_failed`` is the outcome the old code fed straight into the auth
    regex (a ``crashed`` outcome already short-circuits it), so this is the
    shape that actually produced the incident mislabel.
    """
    tid = kb.create_task(conn, title=title, assignee="a")
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    conn.execute(
        "UPDATE task_runs SET outcome='spawn_failed', status='failed', ended_at=? WHERE id=?",
        (ended_at, run_id),
    )
    conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
        "claim_expires=NULL, worker_pid=NULL, last_failure_error=?, "
        "consecutive_failures=1 WHERE id=?",
        (error_text, tid),
    )
    conn.commit()
    return tid


@pytest.mark.parametrize("error_text", ADMISSION_DEATHS)
def test_admission_death_never_sets_blocker_auth(kanban_home, error_text):
    """The named acceptance test: admission-class death text does not set
    ``blocker_auth``. Inside the cooldown it spaces as ``admission_cooldown``;
    after it the respawn is simply allowed."""
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "drain-death", error_text, ended_at=now - 10)
        assert kbd.check_respawn_guard(conn, tid) == "admission_cooldown"
        # Spaced, then allowed — never the never-self-clearing auth class.
        conn.execute("UPDATE task_runs SET ended_at=? WHERE task_id=?", (now - 400, tid))
        conn.commit()
        assert kbd.check_respawn_guard(conn, tid) is None
    assert kbd._is_admission_death(error_text)


@pytest.mark.parametrize("error_text", AUTH_DEATHS)
def test_genuine_auth_death_still_sets_blocker_auth(kanban_home, error_text):
    """401/402/auth-failure text still trips the guard while the stamp is fresh."""
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "auth-wall", error_text, ended_at=now - 10)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"


def test_stale_auth_stamp_expires(kanban_home, monkeypatch):
    """A stamp older than the auth-blocker TTL stops holding the ready queue:
    the guard allows one probe instead of deferring forever (t_517e3b60)."""
    now = int(time.time())
    with kbc.connect() as conn:
        stale = _seed_stamped_task(
            conn, "stale-auth", "provider authentication failed",
            ended_at=now - 25 * 3600,  # past the 24h default TTL
        )
        fresh = _seed_stamped_task(
            conn, "fresh-auth", "provider authentication failed",
            ended_at=now - 60,
        )
        assert kbd.check_respawn_guard(conn, stale) is None
        assert kbd.check_respawn_guard(conn, fresh) == "blocker_auth"

        # TTL is tunable; <= 0 restores the legacy hold-forever behaviour.
        monkeypatch.setenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", "30")
        assert kbd.check_respawn_guard(conn, fresh) is None  # 60s old > 30s TTL
        monkeypatch.setenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", "0")
        assert kbd.check_respawn_guard(conn, fresh) == "blocker_auth"


def test_clear_failure_state_releases_the_stamp(kanban_home):
    """``hermes kanban clear-failure`` equivalent: kernel clears the guard
    evidence on a READY card (unblock_task refuses those) without DB surgery."""
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(
            conn, "stuck-ready", "provider authentication failed", ended_at=now - 10,
        )
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"
        assert kb.unblock_task(conn, tid) is False  # not blocked/scheduled — the gap
        assert kb.clear_failure_state(conn, tid) is True
        task = kb.get_task(conn, tid)
        assert task.status == "ready"  # status untouched
        assert task.consecutive_failures == 0
        assert task.last_failure_error is None
        assert kbd.check_respawn_guard(conn, tid) is None
        assert kb.clear_failure_state(conn, "t_nonexistent") is False
        kinds = [
            r["kind"]
            for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,)
            )
        ]
        assert "failure_cleared" in kinds


def _admission_dead(text: str) -> kbd._DeadWorker:
    return kbd._DeadWorker(
        kind="nonzero_exit", code=1, error_text=text,
        event_kind="crashed", event_payload={},
    )


def test_admission_death_wave_charges_nothing(kanban_home):
    """One drain window kills the whole fleet on one tick: same fingerprint ×4
    must NOT form a systemic wave, must not spend retry budget, must not
    auto-block (t_62a6555f requirement)."""
    text = (
        "pid 1 exited with code 1 [managed worker lost: managed_worker_failed] "
        "Worker's last output: 'Kanban owner refused: Gateway draining: update_paused'"
    )
    with kbc.connect() as conn:
        tids = []
        for i in range(4):
            tid = kb.create_task(conn, title=f"drain-wave-{i}", assignee="a")
            kb.claim_task(conn, tid)
            tids.append(tid)
        crash_details = [
            (tid, 9_000 + i, "hermes:w0", _admission_dead(text))
            for i, tid in enumerate(tids)
        ]
        assert kbd._account_crashes(conn, crash_details) == []
        for tid in tids:
            task = kb.get_task(conn, tid)
            assert task.consecutive_failures == 0
            # Accounting itself never moves the status (the reclaim path that
            # closed the run already did); crucially it did not block the card.
            assert task.status == "running"
            assert "update_paused" in (task.last_failure_error or "")


def test_real_repeated_crash_wave_still_trips(kanban_home):
    """Control for the exclusion above: three identical genuine crash fingerprints
    in one tick remain a systemic wave and trip the breaker at 1."""
    with kbc.connect() as conn:
        tids = []
        for i in range(3):
            tid = kb.create_task(conn, title=f"boom-{i}", assignee="a")
            kb.claim_task(conn, tid)
            tids.append(tid)
        crash_details = [
            (tid, 9_100 + i, "hermes:w0",
             _admission_dead("pid 1 exited with code 1: AssertionError identical boom"))
            for i, tid in enumerate(tids)
        ]
        assert sorted(kbd._account_crashes(conn, crash_details)) == sorted(tids)
        for tid in tids:
            assert kb.get_task(conn, tid).status == "blocked"


def test_cli_clear_failure_verb(kanban_home, monkeypatch, capsys):
    """The operator escape hatch end-to-end: parse, dispatch, comment, event."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(
            conn, "stuck-ready", "HTTP 401 unauthorized from provider", ended_at=now - 10,
        )
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"

    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)

    args = parser.parse_args(["kanban", "clear-failure", tid, "--reason", "restart artifact"])
    assert kc.kanban_command(args) == 0
    assert "Cleared failure state" in capsys.readouterr().out
    with kbc.connect() as conn:
        assert kbd.check_respawn_guard(conn, tid) is None
        assert kb.get_task(conn, tid).last_failure_error is None
        comments = [
            r["body"]
            for r in conn.execute("SELECT body FROM task_comments WHERE task_id=?", (tid,))
        ]
        assert any("CLEAR-FAILURE: restart artifact" in c for c in comments)

    # Orchestrator-only: a dispatched worker cannot erase its own failure evidence.
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_some_other")
    args = parser.parse_args(["kanban", "clear-failure", tid])
    assert kc.kanban_command(args) == 1
