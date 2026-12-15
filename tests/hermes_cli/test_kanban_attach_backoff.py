"""Two attach-failure deaths in a row make the dispatcher wait before the third spawn.

The amplifier t_09402976 left open (its implementer's "direction 3", scoped out for blast
radius). Measured on the hermes-agent board DB: 461 runs died at owner attach
("Kanban owner refused: Kanban owner silent for 300s: Gateway starting: deadline" and its
relatives), and **107 of the following runs on the SAME card started within 2 s of the death**
(median gap 208 s, but the floor is 0 s). One card, ``t_af0e689d``, chained 15 attach deaths:
crash, instant re-claim, crash, breaker park, healer release, crash. Each doomed spawn waits
the full ~300 s owner deadline before dying, so the board pays wall-clock and spawn budget for
a fault the host caused, and any future attach-class defect gets the same free pass.

The fix is a small backoff on REPEATED deaths of this one class, keyed per card. The class is
read structurally, never from prose: a crashed run whose attempt never produced an
``owner_admitted`` event. That marker is written by the profile owner itself
(``gateway/session_kanban.py``, inside the same write transaction that validates the claim), so
its absence means the worker was launched and never reached its owner. No string is consulted,
which is what keeps a card bug that QUOTES the owner-refusal text from slowing its own retry.

Scope, deliberately small: a single death never delays anything (the first retry stays as fast
as it is today), healthy cards never match (their runs carry the marker), the hold is one flat
short window rather than an escalating ladder (the breaker and the healer ladder already
escalate), and the guard answers LAST so every existing reason keeps reporting as it does now.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_respawn_guard import (
    ATTACH_BACKOFF_REASON,
    ATTACH_BACKOFF_SECONDS,
)
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

# The worker's own last words when its profile owner never answers the attach. Carried here as
# texture for the fixture, not as a classifier: the guard never reads it.
OWNER_REFUSAL = "Kanban owner refused: Kanban owner silent for 300s: Gateway starting: deadline\n"


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated board where every recorded worker pid is already dead."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _spawn_spy(calls: list):
    def _spawn(task, workspace, **_kw):
        calls.append(task.id)
        return 4242
    return _spawn


def _attach_death(conn, tid: str, pid: int, *, admitted: bool = False) -> None:
    """Book one real attach-failure death through the dispatcher's own crash path.

    Claim, publish the worker pid, leave a log that ends in the exit trailer with rc=1 (the
    code the worker CLI returns when the owner refuses the attach), and let
    ``detect_crashed_workers`` reap it. ``admitted=True`` first writes the two receipts the
    profile owner writes for an attempt it actually served — ``owner_admitted`` (claim accepted,
    written in the same transaction that validates the claim) and ``worker_bound`` (interpreter
    started, dead here) — which is also what releases the owner-recovery pause so the crash
    sweep may book an admitted run. That pair is the control: it separates "the host could not
    attach" from "the worker died mid-card".
    """
    host = kb._claimer_id().split(":", 1)[0]
    assert kb.claim_task(conn, tid, claimer=f"{host}:w{pid}") is not None
    if admitted:
        run_id = kb.get_task(conn, tid).current_run_id
        kb._append_event(conn, tid, "owner_admitted",
                         {"session_id": "local-test", "pid": pid, "birth": 0}, run_id=run_id)
        kb._append_event(conn, tid, "worker_bound",
                         {"pid": 987654, "started_at": int(time.time()) - 120}, run_id=run_id)
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid))
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"{OWNER_REFUSAL}\n{KANBAN_WORKER_EXIT_TRAILER}1\n", encoding="utf-8")
    kbd.detect_crashed_workers(conn)


def _surviving_card(conn, tid: str) -> None:
    """Give the card enough retry budget that the breaker never parks it.

    The backoff is about the DISPATCH cadence, so the test card must stay ``ready`` after two
    counted deaths instead of being parked by the failure breaker (limit 2 by default).
    """
    conn.execute("UPDATE tasks SET max_retries=9 WHERE id=?", (tid,))
    conn.commit()


def _dispatch(conn, calls: list):
    return kbd.dispatch_once(conn, dry_run=False, spawn_fn=_spawn_spy(calls))


# ---------------------------------------------------------------------------
# The pin the card asked for: two deaths delay the third dispatch, one does not
# ---------------------------------------------------------------------------

def test_two_attach_deaths_in_a_row_hold_the_third_dispatch(kanban_home, all_assignees_spawnable):
    """Two consecutive attach-failure deaths -> the next tick spawns NOTHING and says why."""
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="attach-storm victim", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        assert kb.get_task(conn, tid).status == "ready"  # breaker held off, so the tick decides
        res = _dispatch(conn, calls)
        events = [e.kind for e in kb.list_events(conn, tid)]

    assert calls == [], "a third doomed worker was spawned inside the backoff window"
    assert res.respawn_guarded == [(tid, ATTACH_BACKOFF_REASON)]
    assert ATTACH_BACKOFF_REASON in [e[1] for e in res.respawn_guarded]
    assert "respawn_guarded" in events  # board-visible: `hermes kanban tail` explains the hold


def test_one_attach_death_never_slows_the_first_retry(kanban_home, all_assignees_spawnable):
    """The card's own constraint: first retries stay exactly as fast as they are today."""
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="single attach death", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        res = _dispatch(conn, calls)

    assert calls == [tid]
    assert res.respawn_guarded == []


def test_a_card_with_no_deaths_dispatches_immediately(kanban_home, all_assignees_spawnable):
    """Healthy cadence control: a fresh card is never held by this guard."""
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="healthy card", assignee="worker")
        res = _dispatch(conn, calls)
    assert calls == [tid]
    assert res.respawn_guarded == []


# ---------------------------------------------------------------------------
# The key is the missing admission, not "two crashes" and not the error text
# ---------------------------------------------------------------------------

def test_two_deaths_that_reached_the_owner_are_not_an_attach_storm(kanban_home, all_assignees_spawnable):
    """Control for the class key: two mid-card crashes keep the current (immediate) cadence.

    Those deaths are the card's problem, not the host's, and they are already policed by the
    failure breaker. If this test ever goes red, the backoff has widened past its class.
    """
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="dies twice mid-card", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101, admitted=True)
        _attach_death(conn, tid, 102, admitted=True)
        res = _dispatch(conn, calls)

    assert calls == [tid]
    assert res.respawn_guarded == []


def test_a_quoted_owner_refusal_does_not_arm_the_backoff(kanban_home, all_assignees_spawnable):
    """Prose holds no power here: the same words quoted by an admitted worker are a card bug."""
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quotes the refusal", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101, admitted=True)
        _attach_death(conn, tid, 102, admitted=True)
        assert OWNER_REFUSAL.strip() in (kb.get_task(conn, tid).last_failure_error or "")
        assert kbd.check_respawn_guard(conn, tid, lane="ready") is None
        _dispatch(conn, calls)

    assert calls == [tid]


# ---------------------------------------------------------------------------
# The window is short, expiring, and switchable
# ---------------------------------------------------------------------------

def test_the_hold_expires_when_the_window_passes(kanban_home, all_assignees_spawnable):
    """A backoff, not a hold: once the window is old the card dispatches again."""
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="attach storm, aged out", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        assert _dispatch(conn, calls).respawn_guarded == [(tid, ATTACH_BACKOFF_REASON)]
        # The realistic shape: the clock simply moves on. Age BOTH attach deaths together so the
        # run timeline stays monotonic (an out-of-order ended_at would make the older run the
        # "newest" one, which is a fixture artefact, not a board state).
        conn.execute(
            "UPDATE task_runs SET ended_at = ended_at - (?) "
            "WHERE id IN (SELECT id FROM task_runs WHERE task_id = ?)",
            (ATTACH_BACKOFF_SECONDS + 5, tid))
        conn.commit()
        res = _dispatch(conn, calls)

    assert calls == [tid]
    assert res.respawn_guarded == []


def test_zero_disables_the_backoff(kanban_home, monkeypatch, all_assignees_spawnable):
    """Ops escape hatch, same shape as the other kanban timing overrides (0 = off)."""
    monkeypatch.setenv("HERMES_KANBAN_ATTACH_BACKOFF_SECONDS", "0")
    calls: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="backoff switched off", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        res = _dispatch(conn, calls)
    assert calls == [tid]
    assert res.respawn_guarded == []


def test_the_window_is_measured_on_the_callers_clock(kanban_home):
    """The guard answers to the caller's clock, and its age test fails open on nonsense.

    The healer runs on an injectable clock; a guard reading wall time behind its back is how a
    bounded retry ladder gets held forever the moment a test fakes the clock (measured on the
    first draft of this change: two ladder tests in test_kanban_healer.py went red for exactly
    that reason). A death stamped in the future is equally unmeasurable, and must not hold.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="window arithmetic", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        death = conn.execute(
            "SELECT MAX(ended_at) AS t FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["t"]
        assert kbd.check_respawn_guard(conn, tid, lane="ready", now=death + 44) == ATTACH_BACKOFF_REASON
        assert kbd.check_respawn_guard(conn, tid, lane="ready", now=death + 46) is None
        assert kbd.check_respawn_guard(conn, tid, lane="ready", now=death - 1) is None


def test_the_window_is_a_short_band_not_a_ladder(kanban_home):
    """The card asked for 30-60 s and explicitly not an escalating hold; pin the band."""
    assert 30 <= ATTACH_BACKOFF_SECONDS <= 60


# ---------------------------------------------------------------------------
# Review spawns burn the same doomed budget, and the healer must not release into the hold
# ---------------------------------------------------------------------------

def test_review_lane_is_spaced_by_the_same_backoff(kanban_home):
    """A review worker that cannot attach costs the same 300 s wall; space it too."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review attach storm", assignee="reviewer")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        assert kbd.check_respawn_guard(conn, tid, lane="review") == ATTACH_BACKOFF_REASON


def test_existing_guard_reasons_keep_their_precedence(kanban_home):
    """The new reason answers LAST: a card that already had a reason still reports the old one.

    ``active_pr`` is the ready-lane reason checked immediately before the backoff, so it is the
    tightest precedence pin available here.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="attach-stormed with an open PR", assignee="worker")
        _surviving_card(conn, tid)
        _attach_death(conn, tid, 101)
        _attach_death(conn, tid, 102)
        assert kbd.check_respawn_guard(conn, tid, lane="ready") == ATTACH_BACKOFF_REASON
        kb.add_comment(conn, tid, "worker",
                       "https://github.com/elight/hermes-agent/pull/245")
        assert kbd.check_respawn_guard(conn, tid, lane="ready") == "active_pr"
