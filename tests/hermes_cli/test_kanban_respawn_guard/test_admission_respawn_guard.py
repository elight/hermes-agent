"""Admission-class worker deaths must not masquerade as auth blockers (t_517e3b60).

Defect 3 of t_fcc0463e: after gateway restarts and ``hermes update`` drain
windows, death texts like ``Kanban owner refused: ... Gateway starting:
deadline`` (and one ``missing_gateway_token`` from a mid-boot spawn) were read
as ``blocker_auth`` — the failure class that never self-clears — and the
dispatcher held ready queues fleet-wide ("ready queue non-empty for 16
consecutive ticks but 0 workers spawned. Last tick held back:
blocker_auth=*** Island recovered only via manual unblock (t_cf2d484b);
the 2026-11-30 wave died the same class into limit-1 ``give_up``s (t_62a6555f).

Contract pinned here (the card's named acceptance test):
* admission/host-stamped death text NEVER produces ``blocker_auth``, even when
  captured output also carries 401/auth prose — the gateway owner never returns
  provider auth codes, so the admission stamp outranks the regex;
* genuine 401/402/auth text still produces ``blocker_auth`` while fresh;
* a stale auth stamp expires via the auth-blocker TTL (probe, restamp, retry);
* ``failure_state.clear_failure_state`` (``hermes kanban clear-failure``)
  releases one without DB surgery, and the CLI verb parses and dispatches.

The drain-window charging side (no retry-budget ticks, no systemic hold, the
infrastructure cooldown pacing) is pinned in
tests/hermes_cli/kanban_db_dispatch/test_drain_window_infra.py (t_f686a76e).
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
from hermes_cli.kanban_db.failure_state import clear_failure_state
from hermes_cli.kanban_worker_error import is_drain_window_error


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)  # CLI is orchestrator-only
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# Shapes copied from the incident rows (island/gpud board DBs, 2026-11-20..30,
# and the Dec-5/6 waves): death texts the kernel/owner stamps when the HOST
# could not place or keep the attempt.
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


def _seed_stamped_task(conn, title: str, error_text: str, *, ended_at: int,
                       outcome: str = "spawn_failed", run_error: str | None = None) -> str:
    """Task back at ``ready``, one closed failed run, error stamped on both rows.

    ``spawn_failed`` is the outcome the old code fed straight into the auth
    regex (a ``crashed`` outcome is retired by supersession), so this is the
    shape that actually produced the incident mislabel. ``run_error`` defaults
    to the same text (production stamps both); pass ``""`` for the legacy
    row-only stamp the 2026-11-20 wave left behind.
    """
    tid = kb.create_task(conn, title=title, assignee="a")
    claim = kb.claim_task(conn, tid)
    conn.execute(
        "UPDATE task_runs SET outcome=?, status='failed', ended_at=?, error=? WHERE id=?",
        (outcome, ended_at, error_text if run_error is None else run_error, claim.current_run_id),
    )
    conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
        "claim_expires=NULL, worker_pid=NULL, last_failure_error=?, "
        "consecutive_failures=1 WHERE id=?",
        (error_text, tid),
    )
    conn.commit()
    return tid


# --- the named acceptance test -------------------------------------------------

@pytest.mark.parametrize("error_text", ADMISSION_DEATHS)
def test_admission_death_never_sets_blocker_auth(kanban_home, error_text):
    """The named test: admission-class death text does not set ``blocker_auth``.

    Inside the cooldown the retry spaces as ``infrastructure_cooldown``; after
    it the respawn is simply allowed. Either way the never-self-clearing auth
    class is never reported, so the ready queue can never be fleet-held by it."""
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "drain-death", error_text, ended_at=now - 10)
        reason = kbd.check_respawn_guard(conn, tid, now=now)
        assert reason in (None, "infrastructure_cooldown"), reason
        # After the cooldown: allowed, no auth hold.
        reason_late = kbd.check_respawn_guard(conn, tid, now=now + 400)
        assert reason_late != "blocker_auth"


@pytest.mark.parametrize("error_text", ADMISSION_DEATHS)
def test_row_only_legacy_stamp_never_sets_blocker_auth(kanban_home, error_text):
    """The 2026-11-20 incident shape: the stamp lives on the task row, the run
    carries nothing readable. The row-level admission exclusion (t_517e3b60)
    keeps the auth regex from reading the host's voice as credentials."""
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "legacy-stamp", error_text,
                                 ended_at=now - 10, run_error="")
        assert kbd.check_respawn_guard(conn, tid, now=now) != "blocker_auth"


@pytest.mark.parametrize("error_text", ADMISSION_DEATHS)
def test_admission_deaths_are_classified(kanban_home, error_text):
    assert is_drain_window_error(error_text)


@pytest.mark.parametrize("error_text", AUTH_DEATHS)
def test_genuine_auth_death_still_sets_blocker_auth(kanban_home, error_text):
    """401/402/auth-failure text still trips the guard while the stamp is
    fresh — the admission exclusion must not widen into auth amnesty."""
    now = int(time.time())
    assert not is_drain_window_error(error_text)
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "auth-wall", error_text, ended_at=now - 10)
        assert kbd.check_respawn_guard(conn, tid, now=now) == "blocker_auth"


# --- stale auth stamps expire ----------------------------------------------------

def test_stale_auth_stamp_expires_to_one_probe(kanban_home):
    """Past the TTL the guard allows a probe instead of holding forever: a real
    wall restamps (fresh run, clock restarts); a mislabeled artifact drains."""
    now = int(time.time())
    stale = now - (24 * 3600 + 600)  # older than DEFAULT_AUTH_BLOCKER_TTL_SECONDS
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "stale-auth", "provider authentication failed",
                                 ended_at=stale)
        assert kbd.check_respawn_guard(conn, tid, now=now) is None


def test_auth_ttl_env_override_and_disable(kanban_home, monkeypatch):
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "ttl-tuned", "quota exceeded by provider",
                                 ended_at=now - 120)
        # Shorter TTL: the 120 s stamp is stale -> probe.
        monkeypatch.setenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", "60")
        assert kbd.check_respawn_guard(conn, tid, now=now) is None
        # <= 0 disables expiry: legacy hold-forever behaviour.
        monkeypatch.setenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", "0")
        assert kbd.check_respawn_guard(conn, tid, now=now) == "blocker_auth"
        # A real wall that re-stamped is fresh again under any TTL.
        monkeypatch.setenv("HERMES_KANBAN_AUTH_BLOCKER_TTL_SECONDS", "60")
        tid2 = _seed_stamped_task(conn, "restamped", "quota exceeded by provider",
                                  ended_at=now - 5)
        assert kbd.check_respawn_guard(conn, tid2, now=now) == "blocker_auth"


# --- the manual shortcut: clear-failure, no DB surgery ---------------------------

def test_clear_failure_state_releases_the_guard(kanban_home):
    now = int(time.time())
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "stuck-ready", "provider authentication failed (403)",
                                 ended_at=now - 10)
        assert kbd.check_respawn_guard(conn, tid, now=now) == "blocker_auth"
        assert clear_failure_state(conn, tid) is True
        row = conn.execute(
            "SELECT status, last_failure_error, consecutive_failures FROM tasks WHERE id=?",
            (tid,)).fetchone()
        assert row["status"] == "ready"          # a *clear* verb, not an unblock
        assert row["last_failure_error"] is None
        assert row["consecutive_failures"] == 0
        assert conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='failure_cleared'",
            (tid,)).fetchone() is not None
        assert kbd.check_respawn_guard(conn, tid, now=now) is None


def test_clear_failure_cli_end_to_end(kanban_home, capsys):
    """``hermes kanban clear-failure <id>`` parses, dispatches, and clears."""
    now = int(time.time())
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)
    with kbc.connect() as conn:
        tid = _seed_stamped_task(conn, "cli-stamp", "invalid api key supplied",
                                 ended_at=now - 10)
        assert kbd.check_respawn_guard(conn, tid, now=now) == "blocker_auth"
    args = parser.parse_args(["kanban", "clear-failure", tid,
                              "--reason", "restart artifact, not a credential wall"])
    assert kc.kanban_command(args) == 0
    out = capsys.readouterr().out
    assert "Cleared failure state" in out
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).last_failure_error is None
        assert kbd.check_respawn_guard(conn, tid, now=now) is None
        # The reason rode in as an auditable comment.
        comments = conn.execute(
            "SELECT body FROM task_comments WHERE task_id=?", (tid,)).fetchall()
        assert any("CLEAR-FAILURE" in r["body"] for r in comments)


def test_clear_failure_refused_for_assigned_worker(kanban_home, monkeypatch):
    """A worker must not erase the failure evidence on its own task."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)
    args = parser.parse_args(["kanban", "clear-failure", "t_worker"])
    assert kc.kanban_command(args) != 0
