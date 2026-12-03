"""R3 park-once classification for ``kanban_skills_unavailable`` (t_a98faace).

A card whose demanded skill preloads ALL fail to resolve for the assignee dies
identically before turn one. Retrying the identical spawn just burns board
capacity (observed: one card, ten deaths in seven hours), so the first death
must park the card with a reason that NAMES the missing ids — precedent
88a1c1f4b1 / ``terminal_provider``. Real crashes are untouched: they keep
burning the ``consecutive_failures`` breaker exactly as before.
"""

from __future__ import annotations

import json

import pytest

import sqlite_support
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

POISON_OUTPUT = (
    "ValueError: kanban_skills_unavailable: skills=['ghost-skill', 'phantom-skill'] "
    "profile=code-monkey"
)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _exited_status(code: int) -> int:
    """Raw wait-status for a WIFEXITED child with the given exit code."""
    return code << 8


def _seed_dead_worker(conn, tid, claimer, pid, run_id, last_output):
    """Book the worker's own ``worker_result`` (its ``finally`` does this in
    production, writing the redacted pre-first-turn diagnosis into
    ``last_output``), point the claim at a dead pid, and reap it."""
    kb._append_event(conn, tid, "worker_result", {
        "pid": pid, "claim_lock": claimer, "exit_code": 1,
        "last_output": last_output,
    }, run_id=run_id)
    conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
    conn.commit()
    kbd._record_worker_exit(pid, _exited_status(1))


def _reap(conn):
    crashed = kbd.detect_crashed_workers(conn)
    auto_blocked = getattr(kbd.detect_crashed_workers, "_last_auto_blocked", [])
    return crashed, auto_blocked


def _gave_up_payload(conn, tid):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up' ORDER BY id",
        (tid,),
    ).fetchall()
    return [json.loads(r["payload"]) for r in row]


def test_poison_skill_card_parks_after_first_death(kanban_home, monkeypatch):
    """Marker in this claim's ``worker_result.last_output``: park ``blocked`` on
    the FIRST death — below ``failure_limit``/``max_retries`` — sticky against
    ``recompute_ready``, with the missing ids named in ``last_failure_error``."""
    import hermes_cli.kanban_db as _kb
    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        claimer = f"{host}:w0"
        tid = kb.create_task(conn, title="poison", assignee="a", max_retries=5)
        claimed = kb.claim_task(conn, tid, claimer=claimer)
        _seed_dead_worker(conn, tid, claimer, 73000, claimed.current_run_id, POISON_OUTPUT)

        crashed, auto_blocked = _reap(conn)
        assert tid in crashed
        assert tid in auto_blocked

        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 1  # one death, not max_retries of them
        assert "kanban_skills_unavailable" in (task.last_failure_error or "")
        assert "ghost-skill" in (task.last_failure_error or "")

        (gave_up,) = _gave_up_payload(conn, tid)
        assert gave_up["skill_preload_unavailable"] is True
        assert gave_up["sticky"] is True  # operator removes the bad skills=, not recompute_ready

        kb.recompute_ready(conn)
        assert kb.get_task(conn, tid).status == "blocked"


def test_real_crash_still_burns_the_breaker(kanban_home, monkeypatch):
    """Negative control: a crash WITHOUT the poison marker is booked exactly as
    before — retryable after the first death, parked only at the counter limit,
    no park-once marker in the ``gave_up`` payload."""
    import hermes_cli.kanban_db as _kb
    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="real", assignee="a")

        claimer = f"{host}:w0"
        claimed = kb.claim_task(conn, tid, claimer=claimer)
        _seed_dead_worker(conn, tid, claimer, 73100, claimed.current_run_id,
                          "RuntimeError: unrelated bug in the task body")
        crashed, auto_blocked = _reap(conn)
        assert tid in crashed
        assert tid not in auto_blocked
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1
        assert _gave_up_payload(conn, tid) == []

        claimer = f"{host}:w1"
        claimed = kb.claim_task(conn, tid, claimer=claimer)
        _seed_dead_worker(conn, tid, claimer, 73101, claimed.current_run_id,
                          "RuntimeError: unrelated bug in the task body")
        crashed, auto_blocked = _reap(conn)
        assert tid in auto_blocked
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 2  # DEFAULT_FAILURE_LIMIT, counter-driven
        (gave_up,) = _gave_up_payload(conn, tid)
        assert "skill_preload_unavailable" not in gave_up


def test_marker_from_a_different_claim_does_not_park(kanban_home, monkeypatch):
    """The match is per-claim: a stale run's poison text must not park a card
    whose current worker died of something else."""
    import hermes_cli.kanban_db as _kb
    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="mismatch", assignee="a")
        claimed = kb.claim_task(conn, tid, claimer=f"{host}:w0")
        _seed_dead_worker(conn, tid, f"{host}:stale", 73200, claimed.current_run_id,
                          POISON_OUTPUT)

        crashed, auto_blocked = _reap(conn)
        assert tid in crashed
        assert tid not in auto_blocked
        assert kb.get_task(conn, tid).status == "ready"


def test_raise_site_message_is_the_on_board_contract():
    """The spawn-side raise and the board-side classifier share ONE marker; the
    exception stays a ValueError so pre-classification callers are unchanged."""
    from hermes_cli.kanban_skill_guard import (
        SKILL_PRELOAD_FAILURE_MARKER,
        SkillPreloadUnavailable,
        is_skill_preload_failure,
    )

    demanded = ["ghost-skill", "phantom-skill"]
    message = (f"{SKILL_PRELOAD_FAILURE_MARKER} skills={demanded} profile=code-monkey")
    assert isinstance(SkillPreloadUnavailable(message), ValueError)
    assert is_skill_preload_failure(POISON_OUTPUT)
    assert POISON_OUTPUT == f"ValueError: {message}"  # _failure_output's f"{type(exc).__name__}: {exc}"
    assert not is_skill_preload_failure("RuntimeError: unrelated bug in the task body")
    assert not is_skill_preload_failure("")
