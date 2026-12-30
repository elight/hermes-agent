"""Tests for the kanban healer (card t_4765f873).

The healer is plain code (no AI model) that runs on the dispatcher tick and
self-heals cards the failure breaker parked in ``blocked`` after worker
crashes, while never touching deliberate blocks.

Error strings in this file are copied VERBATIM from live board rows on
2026-12-01 (read-only census across all boards' kanban.db) so classification
is proven against the real population, not invented samples.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_healer as heal
from hermes_cli.kanban_worker_error import is_drain_window_error

# ---------------------------------------------------------------------------
# Real error strings, copied verbatim from live blocked cards 2026-12-01.
# ---------------------------------------------------------------------------

# board=firecrawl task=t_1f659a0f (crash, managed worker lost)
ERR_WORKER_LOST = (
    "pid 3743635 exited with code 1 [managed worker lost: managed_worker_failed] "
    "Worker's last output: 'Session: local-d596ecd3 Kanban owner refused: Kanban "
    "execution unknown; retained by owner Session: local-8b1d6728'"
)
# board=gpud task=t_ae75b81b (crash, owner admission interrupted)
ERR_ADMISSION = (
    "pid 3743878 exited with code 1 [owner admission settled interrupted] "
    "Worker's last output: 'Kanban owner refused: Kanban owner silent for 375s: "
    "Gateway starting: deadline'"
)
# board=island-of-misfit-cards task=t_373b9176 (host fault; 8 cards share it)
ERR_SYSTEMD_SCOPE = (
    "cannot create restart-safe systemd scope for gateway child: systemd-run "
    "--user --scope is unavailable (usually no reachable user D-Bus session at "
    "/run/user/1000/bus). On a system-level service install, run "
    "`sudo loginctl enable-linger <gateway-user>` and restart the gateway."
)
# 4 cards across boards (worker ran out of steps)
ERR_BUDGET = (
    "Iteration budget exhausted (100/100) — task could not complete within the "
    "allowed iterations"
)
# `_record_task_failure`'s rate-limit path (quota wall — never retry)
ERR_QUOTA_WALL = (
    "pid 3656542 exited rate-limited (quota wall) — requeued without counting "
    "a failure"
)
# Real-crash stand-in used by crash_park to recreate a PRE-fix park on text
# the post-t_f686a76e breaker books as infrastructure and never parks on.
_LEGACY_TRIP_TEXT = (
    "pid 1 exited with code 1 [legacy park stand-in] — breaker trip driven "
    "to recreate the pre-fix kernel's park shape"
)
# t_fe07a02e live victim, board island-of-misfit-cards task t_69607cbc,
# VERBATIM last_failure_error (read-only, 2026-12-03). The wrapper is a
# plain crash; the tail is the worker's own status prose describing CODE
# ("warning still rate-limited at 300 s"). The healer's substring quota
# test matched that prose: 38/38 passes 19:31–20:29Z UTC logged
# ``heal_quota ... action=left_blocked`` and refused the crash ladder.
ERR_PROSE_RATE_LIMITED = (
    "pid 2226931 exited with code 1 Worker's last output: \" on an "
    "origin/main baseline worktree** (same command, same venv, pass delta "
    "exactly +17 = my new tests); proof posted as a PR comment. - "
    "Constraints honoured: cap=1 default untouched, firecrawl untouched, "
    "warning still rate-limited at 300 s. Now waiting on Levi's review; "
    "will fix and re-request if he sends it back. Kanban owner refused: "
    "Kanban owner silent for 187s: Gateway draining: update_paused\""
)
# The same poison through the OTHER guard: worker prose quoting tokens the
# dispatcher's _RESPAWN_BLOCKER_RE matches (403, forbidden) while describing
# a spec finding, not this run's death.
ERR_PROSE_BLOCKER_TOKENS = (
    "pid 2226999 exited with code 1 Worker's last output: \"the spec says "
    "anonymous callers get 403 and the body word 'forbidden' — my tests "
    "assert exactly that pair; this run died of an assertion, not auth\""
)
# A quota wall with no crash grammar at all: whole text is the diagnosis.
ERR_LEGACY_QUOTA = (
    "429 rate limit exceeded; upstream says try again in 60 s"
)
# Blocked-card pair reviewed live 2026-12-03 (review round-2, finding 1):
# their tails open with ``Session: local-<64 hex>`` — 79 characters, a whole
# fingerprint window — and the real cause only starts after it. The 8-hex
# tokens in the 2026-12-01 census (ERR_WORKER_LOST) hid this completely.
ERR_REAL_SAVE_FAIL = (  # t_a98faace, island-of-misfit-cards, gave_up 04:49 UTC
    "pid 4165190 exited with code 1 [managed worker lost: "
    "managed_worker_failed] Worker's last output: \"Session: local-"
    "0c1d0c8e1972feb048c0550bd115f7e52c8a56b7965b4880c17195acd848136e "
    "\u26a0\ufe0f No reply: Hermes couldn't save this conversation, so it "
    "stopped rather than lose your messages. Possible causes: the drive is "
    "out of room, or another Hermes process is holding the database. Close "
    "other Hermes windows, run `hermes -p code-monkey doctor` to check "
    "storage, then send your message again.\""
)
ERR_REAL_INTERRUPTED = (  # t_c37b6afe, same wrapper, same window, other cause
    "pid 18149 exited with code 1 [managed worker lost: "
    "managed_worker_failed] Worker's last output: 'Session: local-"
    "70236a64ed0775c95d686716119ac5980e3857d71067a6f331198e344a81d9a7 "
    "Operation interrupted: waiting for model response (6.0s elapsed). "
    "Session: local-6824f8ce8bb58bdbcb7fd4a4818b1da0775a321a33054c139caa"
    "404f9b3992de Kanban owner refused: Kanban execution unknown; "
    "retained by owner'"
)

_BOARD = "test-board"


@pytest.fixture
def healer_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # The crash ladder advances a FAKE clock while the respawn guard's
    # cooldowns read the wall clock; a drain-stamped booking re-arms the
    # infrastructure cooldown on every lap, so the ladder would defer
    # forever. Zero it here (the cooldown-defers-retry test mocks the guard
    # directly, so that behaviour keeps its own coverage). t_f686a76e.
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(healer_home: Path):
    connection = kbc.connect()
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture(autouse=True)
def _fresh_healer_log_gates() -> None:
    """The repeat-suppression gates (t_4e83d94a, t_5bc7aa98) are module-level
    and would otherwise leak WARNING memory across tests. Clean slate per
    test. The getattr chain keeps this file runnable against pre-fix
    sources, which is how the RED leg of the dedup fix is proven."""
    for gate_name in ("_ARCHIVED_PARENT_GATE", "_LATCH_HANDBACK_GATE"):
        reset = getattr(getattr(heal, gate_name, None), "reset", None)
        if reset is not None:
            reset()


def _close_run_releasing_claim(conn, task_id: str, outcome: str, **kw):
    """Close the active run through the kernel's own ``_end_run``, then
    release the claim lock — on a real crash/complete the worker path that
    closes the run also releases the claim (``detect_crashed_workers``
    reclaims before parking); ``_end_run`` alone leaves ``claim_lock`` set,
    which would make a later re-claim CAS fail for harness reasons."""
    run_id = kb._end_run(conn, task_id, outcome=outcome, **kw)
    conn.execute(
        "UPDATE tasks SET claim_lock = NULL, claim_expires = NULL WHERE id = ?",
        (task_id,),
    )
    return run_id


def crash_park(conn, task_id: str, error: str) -> None:
    """Park *task_id* exactly the way the real failure breaker does:
    ``_record_task_failure`` with a tripped limit -> ``gave_up`` event +
    ``blocked`` status + ``last_failure_error``.

    Drives the counter to ``DEFAULT_FAILURE_LIMIT`` (2), NOT 1: a park with
    a counter below the default limit is auto-released by the kernel's own
    ``recompute_ready`` on any completion, which no production breaker park
    ever is (the breaker only trips at counter >= limit).

    Drain-window text (t_f686a76e) is booked as infrastructure: a fresh
    breaker will never park a card on it. Passing such text here means the
    test heals a PRE-FIX park — the real population sitting on boards today.
    Simulate that legacy shape: trip on a real-crash stand-in, then stamp
    the recorded park text where the pre-fix kernel wrote it.
    """
    tripped = _drive_breaker(conn, task_id, error)
    if not tripped and is_drain_window_error(error):
        tripped = _drive_breaker(conn, task_id, _LEGACY_TRIP_TEXT)
        assert tripped, "legacy park simulation did not trip"
        conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                     (error[:500], task_id))
        conn.execute(
            "UPDATE task_events SET payload = json_set(payload, '$.error', ?)"
            " WHERE id = (SELECT id FROM task_events WHERE task_id = ?"
            " AND kind = 'gave_up' ORDER BY id DESC LIMIT 1)",
            (error[:500], task_id))
        conn.commit()
        return
    assert tripped, "breaker did not trip"


def _drive_breaker(conn, task_id: str, error: str) -> bool:
    tripped = False
    for _ in range(3):
        tripped = kbd._record_task_failure(
            conn, task_id, error, outcome="crashed",
        )
        if tripped:
            break
    return tripped


def new_task(conn, title="card", assignee="code-monkey", created_by="principal-engineer", **kw):
    return kb.create_task(conn, title=title, assignee=assignee,
                          created_by=created_by, **kw)


def log_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def climb_to_exhausted(conn, task_id: str, t0: float,
                       err: str = ERR_WORKER_LOST) -> float:
    """Drive an already-crash-parked card through all three rungs under a
    fake clock; return ``now`` at the third fire.

    Timing mirrors production (review round-2 defect Q3: a rung's delay
    runs from the re-park, never from the previous fire): after each fire
    the worker crashes again, the next pass sights that re-park one fake
    second later and re-arms the next rung from the sighting, and the
    rung then fires a full delay later. On a real board the re-arm uses
    the park event's own timestamp; under a fake clock that stamp is
    untrustworthy and the sighting stands in for it.

    Precondition: a heal pass already sighted the first park at ``t0``.
    Postcondition: phase ``exhausted``, card ``ready`` — the third fire
    releases it and no park follows, so the caller chooses the next
    transition: a crash-park + pass makes ``heal_failed``, a healthy run
    makes a fresh ladder.
    """
    now = t0
    delays = (180, 540, 1620)
    for i, d in enumerate(delays):
        now += d
        heal.heal_board(conn, board=_BOARD, now=now)          # rung fires
        if i < len(delays) - 1:
            crash_park(conn, task_id, err)                    # worker dies again
            now += 1
            heal.heal_board(conn, board=_BOARD, now=now)      # sighting re-arms
    return now


# ---------------------------------------------------------------------------
# Group 1: deliberate blocks are never touched
# ---------------------------------------------------------------------------

def test_deliberate_blocks_are_classified_and_untouched(conn, caplog) -> None:
    """A worker-initiated block (``blocked`` event, kind needs_input) and a
    kind-less block with no error are both deliberate: logged, never released,
    even long past any backoff."""
    t_explicit = new_task(conn, title="needs a human")
    kb.block_task(conn, t_explicit, reason="waiting on a decision", kind="needs_input")
    t_silent = new_task(conn, title="quiet block")
    kb.block_task(conn, t_silent, reason="thinking")

    with caplog.at_level(logging.INFO, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)

    assert {d["task_id"] for d in res.deliberate} == {t_explicit, t_silent}
    assert kb.get_task(conn, t_explicit).status == "blocked"
    assert kb.get_task(conn, t_silent).status == "blocked"
    assert res.touched == []
    deliberate_lines = [ln for ln in log_lines(caplog) if ln.startswith("heal_deliberate ")]
    assert len(deliberate_lines) == 2


def test_crash_park_then_retyped_needs_input_is_never_touched(conn, caplog) -> None:
    """The measured 85-card pattern: breaker parks the card (crash error),
    then an agent classifies it in place as needs_input. The later explicit
    ``blocked`` event makes it deliberate — the healer must not release it."""
    t = new_task(conn, title="crashed then re-typed")
    crash_park(conn, t, ERR_ADMISSION)
    assert kb.block_task(conn, t, reason="needs env decision", kind="needs_input")

    with caplog.at_level(logging.DEBUG, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)

    assert res.touched == []
    assert res.retried == [] and res.scheduled == []
    assert kb.get_task(conn, t).status == "blocked"


# ---------------------------------------------------------------------------
# Group 2: crash ladder 3m / 9m / 27m then failed
# ---------------------------------------------------------------------------

def test_crash_ladder_retries_at_3_9_27_minutes_then_fails(conn, caplog) -> None:
    """Fake-clock proof of the full ladder, with the exact fixed-format log
    lines asserted: WARNING ``heal_retry`` per retry, ERROR ``heal_failed``
    after the third."""
    t = new_task(conn, title="crashy card")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000

    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        # First sighting: only schedules, touches nothing.
        res = heal.heal_board(conn, board=_BOARD, now=t0)
        assert [s["task_id"] for s in res.scheduled] == [t]
        assert res.touched == []
        assert kb.get_task(conn, t).status == "blocked"

        # 179 s in: still waiting.
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 179)
        assert res.retried == []

        # 180 s in: rung 1 fires — card released back to the dispatcher.
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 180)
        assert [r["task_id"] for r in res.retried] == [t]
        assert kb.get_task(conn, t).status in ("ready", "todo", "review")

    lines = log_lines(caplog)
    retry_lines = [ln for ln in lines if ln.startswith("heal_retry ")]
    assert len(retry_lines) == 1
    assert "task=" + t in retry_lines[0]
    assert "attempt=1" in retry_lines[0]
    assert "delay_s=180" in retry_lines[0]
    assert retry_lines[0].count("fingerprint=") == 1
    assert all(r.levelno == logging.WARNING for r in caplog.records
               if r.getMessage().startswith("heal_retry "))

    # Worker crashes again -> breaker parks it again -> rung 2 at +540 s.
    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)
    assert res.retried == []
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 181 + 540)
    assert [r["task_id"] for r in res.retried] == [t]
    lines = log_lines(caplog)
    rung2 = [ln for ln in lines if ln.startswith("heal_retry ") and "attempt=2" in ln]
    assert len(rung2) == 1 and "delay_s=540" in rung2[0]

    # Rung 3: the re-park is sighted one second after the rung-2 fire and
    # arms the 1620 s delay from THAT instant (defect Q3: never from the
    # fire). Fire a full delay after the sighting.
    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 722)
    assert res.retried == []  # sighting only re-arms
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 722 + 1620)
    assert [r["task_id"] for r in res.retried] == [t]
    rung3 = [ln for ln in log_lines(caplog) if ln.startswith("heal_retry ") and "attempt=3" in ln]
    assert len(rung3) == 1 and "delay_s=1620" in rung3[0]

    # Fourth parking: out of rungs -> failed, ERROR line, card left blocked.
    crash_park(conn, t, ERR_WORKER_LOST)
    with caplog.at_level(logging.ERROR, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 722 + 1620 + 60)
    assert [f["task_id"] for f in res.failed] == [t]
    assert kb.get_task(conn, t).status == "blocked"
    fail_lines = [ln for ln in log_lines(caplog) if ln.startswith("heal_failed ")]
    assert len(fail_lines) == 1 and "task=" + t in fail_lines[0]
    assert any(r.levelno == logging.ERROR and r.getMessage().startswith("heal_failed ")
               for r in caplog.records)
    # A comment tells a human what to do.
    assert any("healer" in (c.body or "").lower() for c in kb.list_comments(conn, t))

    # Failed is terminal for the healer: far-future ticks never touch it.
    res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
    assert res.touched == []
    assert kb.get_task(conn, t).status == "blocked"


def test_ladder_state_survives_restart(conn, healer_home: Path) -> None:
    """Retry state lives in the board DB, not memory: a fresh connection
    (gateway restart) keeps the schedule and still fires rung 1."""
    t = new_task(conn, title="restart proof")
    crash_park(conn, t, ERR_ADMISSION)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    conn.close()

    fresh = kbc.connect()
    try:
        res = heal.heal_board(fresh, board=_BOARD, now=t0 + 180)
        assert [r["task_id"] for r in res.retried] == [t]
    finally:
        fresh.close()


def test_fingerprint_drift_does_not_restart_the_ladder(conn) -> None:
    """Review round-3 defect R1 (unit shape): a DIFFERENT crash message after
    a released retry is still the same crash loop, NOT a new incident. 68 of
    78 live multi-park cards change their message between parks, so a
    fingerprint change must never re-arm rung 1. The ladder escalates to
    rung 2 (540 s, armed from the re-park) exactly as a same-message
    re-park would. Only a healthy run or an external unblock restarts it
    (covered by test_exhausted_ladder_resets_only_on_a_healthy_run and
    test_human_unblock_resets_a_failed_ladder)."""
    t = new_task(conn, title="two different crashes")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    heal.heal_board(conn, board=_BOARD, now=t0 + 180)   # rung 1 fires
    crash_park(conn, t, ERR_ADMISSION)                  # different message

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)  # sighting
    assert res.scheduled == [], "drift must not hand back a rung-1 schedule"
    assert res.retried == [], "far too early to fire"
    st = heal._get_state(conn, t)
    assert st is not None
    assert st["phase"] == "waiting" and st["attempts"] == 1
    assert st["delay_s"] == 540, "rung 2 length, not a rung-1 restart"
    assert st["next_retry_at"] == pytest.approx(t0 + 181 + 540, abs=1.0)
    assert st["fingerprint"] == kbd._error_fingerprint(ERR_ADMISSION), (
        "the stored fingerprint still tracks the newest error (logging)")

    # And rung 2 fires at its armed deadline like any other rung.
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181 + 540)
    assert [r["attempt"] for r in res.retried] == [2]


def test_alternating_fingerprint_crash_loop_fails_after_three_retries(
        conn, caplog) -> None:
    """Review round-3 defect R1 (loop shape): a worker that dies with
    ERR_WORKER_LOST one lap and ERR_ADMISSION the next is a crash loop, not
    three new incidents a minute. Before the fix the fingerprint-change
    reset made this loop retry forever (Levi's probe R1: 29 retries, no
    failure). Doctrine: alternating crash text is not evidence of health —
    exactly 3 WARNING rungs, then the ERROR, then terminal."""
    errs = (ERR_WORKER_LOST, ERR_ADMISSION)
    assert kbd._error_fingerprint(errs[0]) != kbd._error_fingerprint(errs[1])
    t = new_task(conn, title="two-faced burner")
    crash_park(conn, t, errs[0])
    t0 = 1_700_000_000
    now = t0
    retries = failed = 0
    lap = 1
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        for _ in range(10):  # laps 1..: fire (or fail), then a 1-minute run
            res = heal.heal_board(conn, board=_BOARD, now=now)
            retries += len(res.retried)
            failed += len(res.failed)
            if failed:
                break
            st = heal._get_state(conn, t)
            assert st is not None
            if st["phase"] == "waiting" and st["next_retry_at"] is not None:
                now = float(st["next_retry_at"])
                continue
            row = kb.get_task(conn, t)
            if row is not None and row.status == "ready":
                assert kb.claim_task(conn, t, claimer="worker-test") is not None
                _close_run_releasing_claim(
                    conn, t, "crashed", error=errs[lap % 2])
            crash_park(conn, t, errs[lap % 2])  # alternate the message
            lap += 1
            now += 60
            res = heal.heal_board(conn, board=_BOARD, now=now)  # sighting
            retries += len(res.retried)
            failed += len(res.failed)
            if failed:
                break
    assert retries == 3, f"alternating ladder must stop at 3 retries, got {retries}"
    assert failed == 1
    lines = log_lines(caplog)
    assert len([ln for ln in lines if ln.startswith("heal_retry ")]) == 3
    fail_lines = [ln for ln in lines if ln.startswith("heal_failed ")]
    assert len(fail_lines) == 1 and "attempts=3" in fail_lines[0]
    assert all(r.levelno == logging.ERROR for r in caplog.records
               if r.getMessage().startswith("heal_failed "))
    # Terminal: more alternating laps change nothing.
    crash_park(conn, t, errs[lap % 2])
    res = heal.heal_board(conn, board=_BOARD, now=now + 60)
    assert res.retried == [] and res.scheduled == []


def test_config_overrides_shape_the_ladder(conn) -> None:
    cfg = heal.HealerConfig(max_retries=1, base_delay_seconds=60, delay_factor=2)
    t = new_task(conn, title="tiny ladder")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000

    heal.heal_board(conn, board=_BOARD, now=t0, config=cfg)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 60, config=cfg)
    assert [r["task_id"] for r in res.retried] == [t]

    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 120, config=cfg)
    assert [f["task_id"] for f in res.failed] == [t]


def test_human_unblock_resets_a_failed_ladder(conn) -> None:
    """Review round-1 defect P2: after ``heal_failed`` a human unblocks, the
    worker re-claims, crashes, and the breaker parks the card again. By then
    the latest event is ``gave_up``, NOT ``unblocked`` — the old latest-event
    check never fires and the card is stranded forever (zero schedules). The
    event-watermark reset gives it a fresh ladder, exactly as the heal_failed
    comment promises ("a human unblock resets the healer's retry ladder")."""
    t = new_task(conn, title="crashy twice")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    now = climb_to_exhausted(conn, t, t0)
    crash_park(conn, t, ERR_WORKER_LOST)  # the rung-3 worker dies too
    now += 60
    res = heal.heal_board(conn, board=_BOARD, now=now)
    assert [f["task_id"] for f in res.failed] == [t]

    # Human reads the heal_failed comment and unblocks; the worker crashes
    # again with the SAME error and is parked again (latest event: gave_up).
    assert kb.unblock_task(conn, t)
    crash_park(conn, t, ERR_WORKER_LOST)

    res = heal.heal_board(conn, board=_BOARD, now=now + 60)
    assert [s["task_id"] for s in res.scheduled] == [t]
    assert res.scheduled[0]["delay_s"] == 180   # rung 1, not a dead end
    st = heal._get_state(conn, t)
    assert st["phase"] == "waiting" and st["attempts"] == 0
    # The fresh ladder actually fires.
    res = heal.heal_board(conn, board=_BOARD, now=now + 60 + 180)
    assert [r["task_id"] for r in res.retried] == [t]


def test_exhausted_ladder_resets_only_on_a_healthy_run(conn) -> None:
    """Review round-1 defect P3, corrected by round-2 review: the exhausted
    state expires only on EVIDENCE that the card ran healthy, never on
    elapsed time.

    Card A: rung 3 fires, then a crash-park 30 days later with NO healthy
    run in between — still a crash loop, so it stays failed (the round-2
    fix for the 45-minute-loop bug: time alone must not revive a ladder).

    Card B: same ladder, but after rung 3 a worker runs and its run ends
    HEALTHY (``task_runs`` closed with a non-crash outcome, written
    through the kernel's own claim/end path). Its next crash-park is a new
    incident and gets a fresh ladder.
    """
    def climb_to_rung3_fired(task: str) -> float:
        crash_park(conn, task, ERR_WORKER_LOST)
        t0 = 1_700_000_000
        heal.heal_board(conn, board=_BOARD, now=t0)
        now = climb_to_exhausted(conn, task, t0)
        st = heal._get_state(conn, task)
        assert st is not None
        assert st["phase"] == "exhausted"
        assert st["attempts"] == 3  # all three rungs actually fired
        return now

    # A: no healthy run — 30 days change nothing, the park stays failed.
    a = new_task(conn, title="old wound")
    now = climb_to_rung3_fired(a)
    crash_park(conn, a, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=now + 30 * 86400)
    assert res.scheduled == []
    assert [f["task_id"] for f in res.failed] == [a]
    assert heal._get_state(conn, a)["phase"] == "failed"

    # B: after rung 3, a run ENDS HEALTHY, then a crash. Fresh ladder.
    b = new_task(conn, title="wound healed")
    now_b = climb_to_rung3_fired(b)
    assert kb.get_task(conn, b) is not None
    assert kb.get_task(conn, b).status == "ready"
    assert kb.claim_task(conn, b, claimer="worker-test") is not None
    assert _close_run_releasing_claim(
        conn, b, "review_requested", summary="round delivered") is not None
    crash_park(conn, b, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=now_b + 60)
    assert res.failed == []                                  # A stays terminal
    assert [s["task_id"] for s in res.scheduled] == [b]
    assert res.scheduled[0]["delay_s"] == 180
    st = heal._get_state(conn, b)
    assert st["phase"] == "waiting" and st["attempts"] == 0


def test_slow_crash_loop_fails_after_three_retries(conn) -> None:
    """Review round-2 defect Q2: a card whose worker runs LONGER than the
    whole ladder span (45 min here; 84 live crash runs exceed 39 min) used
    to have its elapsed run time read as a healthy gap, resetting the
    ladder every lap — 31 retries and no failure. With evidence-based
    resets a crash loop is bounded no matter how slow it is: exactly 3
    retries, then heal_failed, then stays failed."""
    t = new_task(conn, title="slow burner")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    now = t0
    retries = failed = 0
    for _ in range(12):  # lap: fire (or fail), then a 45-minute run that crashes
        res = heal.heal_board(conn, board=_BOARD, now=now)
        retries += len(res.retried)
        failed += len(res.failed)
        if failed:
            break
        st = heal._get_state(conn, t)
        assert st is not None  # the sighting above always leaves state
        if st["phase"] == "waiting" and st["next_retry_at"] is not None:
            # Jump the fake clock to the armed deadline — which is anchored
            # to the re-park sighting, never to the previous fire (Q3).
            now = float(st["next_retry_at"])
            continue
        # The respawned worker ran 45 minutes and crashed — the kernel's
        # own trail: claim, then the run closes with outcome='crashed'.
        row = kb.get_task(conn, t)
        if row is not None and row.status == "ready":
            assert kb.claim_task(conn, t, claimer="worker-test") is not None
            _close_run_releasing_claim(conn, t, "crashed", error=ERR_WORKER_LOST)
        crash_park(conn, t, ERR_WORKER_LOST)
        now += 45 * 60  # every lap blows past the whole 39-min ladder span
        res = heal.heal_board(conn, board=_BOARD, now=now)  # sighting re-arms
        retries += len(res.retried)
        failed += len(res.failed)
        if failed:
            break
    assert retries == 3, f"ladder must stop at 3 retries, got {retries}"
    assert failed == 1
    # And it stays failed: another slow lap changes nothing.
    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=now + 45 * 60)
    assert res.retried == [] and res.scheduled == []


def test_backoff_is_measured_from_the_re_park(conn) -> None:
    """Review round-2 defect Q3: after a fire, the next rung's delay must
    run from the re-park event, not from the fire. Rung 1 fires; the card
    re-parks 30 s into rung 2's 540 s window; one heal pass must NOT fire
    immediately, and the armed deadline must be exactly park + 540 s."""
    t = new_task(conn, title="late runner")
    t0 = time.time()
    crash_park(conn, t, ERR_WORKER_LOST)
    heal.heal_board(conn, board=_BOARD, now=t0)          # schedule rung 1
    heal.heal_board(conn, board=_BOARD, now=t0 + 180)    # rung 1 fires
    crash_park(conn, t, ERR_WORKER_LOST)                 # re-park ~now (30 s in)
    park_ts = conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind='gave_up'"
        " ORDER BY id DESC LIMIT 1", (t,),
    ).fetchone()["created_at"]

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 210)   # sighting of the re-park
    assert res.retried == [], "a re-park 30 s into the window must not fire instantly"
    st = heal._get_state(conn, t)
    assert st["next_retry_at"] == pytest.approx(park_ts + 540, abs=1.0), (
        "rung 2 must be armed at the re-park instant + 540 s")
    res = heal.heal_board(conn, board=_BOARD, now=park_ts + 540)
    assert [r["task_id"] for r in res.retried] == [t]
    assert [r["attempt"] for r in res.retried] == [2]


def test_ladder_rows_of_completed_cards_are_collected(conn) -> None:
    """A card whose retry succeeded and later completed used to leave its
    ladder row in ``healer_task_state`` forever. The pass now collects rows
    for done/archived cards without ever touching a live ladder (the row for
    a card still climbing must survive)."""
    healed = new_task(conn, title="retry succeeded", body="deliverable: none")
    crash_park(conn, healed, ERR_WORKER_LOST)
    live = new_task(conn, title="still climbing")
    crash_park(conn, live, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    heal.heal_board(conn, board=_BOARD, now=t0 + 180)   # rung 1 releases both
    crash_park(conn, live, ERR_WORKER_LOST)             # live keeps a live ladder
    assert kb.complete_task(conn, healed, summary="shipped")

    heal.heal_board(conn, board=_BOARD, now=t0 + 181)
    rows = {r["task_id"] for r in conn.execute(
        "SELECT task_id FROM healer_task_state")}
    assert healed not in rows
    assert live in rows


# ---------------------------------------------------------------------------
# Group 3: shared failure -> one problem card, group released together
# ---------------------------------------------------------------------------

def test_shared_failure_opens_one_problem_card_and_releases_on_done(conn, caplog) -> None:
    """The real 8-card cluster's error: three cards share one fingerprint.
    The healer pauses the group (does NOT retry each card), opens exactly one
    problem card (ready, unassigned so the dispatcher skips it and an
    operator notices) carrying the eight incident-report fields, and releases
    every member together when that card is done."""
    ids = [new_task(conn, title=f"systemd scope victim {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
    t0 = 1_700_000_000

    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0)

    assert res.retried == [] and res.scheduled == []
    assert len(res.groups_opened) == 1
    opened = res.groups_opened[0]
    assert opened["fingerprint"] == kbd._error_fingerprint(ERR_SYSTEMD_SCOPE)
    assert set(opened["members"]) == set(ids)
    assert all(kb.get_task(conn, tid).status == "blocked" for tid in ids)

    problem = kb.get_task(conn, opened["problem_task_id"])
    assert problem is not None and problem.status == "ready"
    assert problem.assignee is None
    body = problem.body or ""
    for field in ("Problem", "Source", "Impact felt at", "Measurable impact",
                  "Hosts/services", "Time of event", "Blast radius", "Evidence"):
        assert field in body, f"incident field {field!r} missing from problem card"
    for tid in ids:
        assert tid in body

    group_lines = [ln for ln in log_lines(caplog) if ln.startswith("heal_group ")]
    assert len(group_lines) == 1
    assert "problem_task=" + opened["problem_task_id"] in group_lines[0]

    # Second tick changes nothing (no duplicate problem cards).
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 60)
    assert res.groups_opened == []

    # Done: done -- release the whole group together.
    kb.add_comment(conn, opened["problem_task_id"], "ops", "host back up\n\ndeliverable: none")
    assert kb.complete_task(conn, opened["problem_task_id"], summary="linger enabled")
    with caplog.at_level(logging.INFO, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 3600)
    assert [set(r["members"]) for r in res.groups_released] == [set(ids)]
    for tid in ids:
        assert kb.get_task(conn, tid).status in ("ready", "todo")
    assert any(ln.startswith("heal_release ") for ln in log_lines(caplog))


def test_shared_group_members_not_released_individually(conn) -> None:
    """While a group is open its members never receive per-card retries,
    however far the clock runs."""
    ids = [new_task(conn, title=f"paused {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)

    for now in (t0 + 180, t0 + 10_000, t0 + 100_000):
        res = heal.heal_board(conn, board=_BOARD, now=now)
        assert res.retried == []
        assert all(kb.get_task(conn, tid).status == "blocked" for tid in ids)


def test_group_release_spares_deliberately_retyped_members(conn, caplog) -> None:
    """Review round-1 defect P1 — the live island-of-misfit-cards systemd
    cluster's exact shape: three cards share the host-fault fingerprint (the
    group opens on blast radius), then agents re-block two of them as
    ``needs_input`` waiting on a decision. Completing the incident card must
    release ONLY the crash-parked member. A deliberate block is never
    touched, and the incident card tells the human to release the others
    themselves."""
    ids = []
    for i in range(3):
        tid = new_task(conn, title=f"sys victim {i}")
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
        ids.append(tid)
    for tid in ids[:2]:
        assert kb.block_task(conn, tid, reason="needs env decision", kind="needs_input")

    t0 = 1_700_000_000
    res = heal.heal_board(conn, board=_BOARD, now=t0)
    assert len(res.groups_opened) == 1
    pid = res.groups_opened[0]["problem_task_id"]

    kb.add_comment(conn, pid, "ops", "host fixed\n\ndeliverable: none")
    assert kb.complete_task(conn, pid, summary="linger enabled")
    with caplog.at_level(logging.INFO, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 3600)

    assert len(res.groups_released) == 1
    rel = res.groups_released[0]
    assert rel["members"] == [ids[2]]           # only the crash-parked one
    assert rel["held"] == sorted(ids[:2])       # deliberate ones held
    assert kb.get_task(conn, ids[2]).status in ("ready", "todo")
    for tid in ids[:2]:
        assert kb.get_task(conn, tid).status == "blocked"
    assert any(ln.startswith("heal_deliberate ") and "group_release_skipped" in ln
               for ln in log_lines(caplog))


# ---------------------------------------------------------------------------
# Recency gate on shared-failure clustering (card t_d63d98a8). The live
# counter-example (t_3def6189): the healer's FIRST sweep (2026-12-03
# 00:52:53) opened one 16-member incident from crash parks spanning 4 prior
# days — no live shared fault at all; every park predated the healer's own
# boot. An old park is evidence of an OLD fault: it must never count toward
# the shared-failure threshold. Window = kanban.healer
# .shared_failure_window_hours, default 24.
# ---------------------------------------------------------------------------

def test_stale_parks_outside_the_window_do_not_open_a_group(conn) -> None:
    """Four identically-fingerprinted parks aged 4 days (the false
    incident's shape) open NOTHING; the cards ride per-card ladders
    instead. Real clock, because the gate compares parks to wall time."""
    ids = [new_task(conn, title=f"stale park {i}") for i in range(4)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
    aged = time.time() - 4 * 86400
    conn.execute(
        "UPDATE task_events SET created_at = ?"
        " WHERE kind IN ('crashed', 'gave_up')",
        (aged,),
    )
    conn.commit()

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert res.groups_opened == []
    assert conn.execute(
        "SELECT count(*) FROM healer_groups").fetchone()[0] == 0
    # Blast radius is NOT why they wait — age is: each rides its own ladder.
    assert sorted(s["task_id"] for s in res.scheduled) == sorted(ids)


def test_fresh_parks_inside_the_window_open_the_group(conn) -> None:
    """The counter-test: the same population with fresh parks still opens
    the incident — the gate filters age, it does not disable clustering.
    One of four parks is aged out of the window, so the incident counts
    three members and its roster names only the fresh ones; the stale card
    shares the fingerprint and is paused under the open incident (blast
    radius), not driven by a per-card ladder."""
    ids = [new_task(conn, title=f"fresh park {i}") for i in range(4)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
    stale = ids[0]
    conn.execute(
        "UPDATE task_events SET created_at = ? WHERE task_id = ?"
        " AND kind IN ('crashed', 'gave_up')",
        (time.time() - 3 * 86400, stale),
    )
    conn.commit()

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert len(res.groups_opened) == 1
    opened = res.groups_opened[0]
    assert sorted(opened["members"]) == sorted(ids[1:])
    assert stale not in opened["members"]
    assert heal._get_state(conn, stale)["phase"] == "paused"
    for tid in ids[1:]:
        assert heal._get_state(conn, tid)["phase"] == "paused"


def test_recency_window_is_configurable(conn) -> None:
    """The window is config (``kanban.healer.shared_failure_window_hours``):
    three parks aged 3 days open nothing at the 24h default but DO open the
    incident when the operator widens the window to a week."""
    ids = [new_task(conn, title=f"week-old park {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
    aged = time.time() - 3 * 86400
    conn.execute(
        "UPDATE task_events SET created_at = ?"
        " WHERE kind IN ('crashed', 'gave_up')",
        (aged,),
    )
    conn.commit()

    assert heal.heal_board(conn, board=_BOARD, now=time.time()).groups_opened == []
    wide = heal.HealerConfig(shared_failure_window_hours=24 * 7)
    res = heal.heal_board(conn, board=_BOARD, now=time.time(), config=wide)
    assert len(res.groups_opened) == 1
    assert sorted(res.groups_opened[0]["members"]) == sorted(ids)


def _spawn_fail_park(conn, task_id: str, error: str) -> None:
    """Park ``task_id`` the way a host-refused spawn parks it — the live
    t_c09f1c38 shape, and #93's fresh-victim shape: a ``spawn_failed`` run
    closes, then an explicit ``blocked`` follows. This shape books NO
    ``crashed``/``gave_up`` event — round-2 finding 2: a crash-kind-only
    park anchor saw these parks as eternally fresh (no stamp → benefit of
    the doubt) and 6 four-day-old parks counted toward a live incident."""
    assert kb.claim_task(conn, task_id) is not None
    kbd._record_task_failure(conn, task_id, error, outcome="spawn_failed",
                             release_claim=True, end_run=True,
                             infrastructure=True)
    assert kb.block_task(conn, task_id, reason="host still refuses my spawn",
                         kind="needs_input")


def _age_park(conn, task_id: str, age_s: float) -> None:
    """Age a park by ``age_s`` — the WHOLE park: every park-evidence stamp
    (crash/spawn/block events AND closed runs). Aging only
    ``crashed``/``gave_up`` would leave a spawn-refusal park looking fresh,
    which is exactly what this card's fix must prevent."""
    aged = time.time() - age_s
    conn.execute(
        "UPDATE task_events SET created_at = ? WHERE task_id = ?"
        " AND kind IN ('crashed', 'gave_up', 'spawn_failed', 'blocked')",
        (aged, task_id),
    )
    conn.execute(
        "UPDATE task_runs SET ended_at = ? WHERE task_id = ?"
        " AND ended_at IS NOT NULL",
        (aged, task_id),
    )
    conn.commit()


def test_spawn_refusal_parks_age_out_without_crash_events(conn) -> None:
    """Round-2 finding 2, live shape: three systemd-scope spawn-refusal
    parks aged 4 days book no ``crashed``/``gave_up`` event at all — under
    the crash-kind-only anchor they were stamped missing, granted the
    benefit of the doubt, and re-minted a live incident (the reviewer's
    probe over the real 6-card burst). Park evidence includes the spawn
    refusal and the run end; aged, they open NOTHING."""
    ids = [new_task(conn, title=f"aged spawn-refusal park {i}")
           for i in range(3)]
    for tid in ids:
        _spawn_fail_park(conn, tid, ERR_SYSTEMD_SCOPE)
        kinds = {r["kind"] for r in conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ?", (tid,))}
        assert not kinds & {"crashed", "gave_up"}, (
            "premise: a spawn-refusal park books no crash event")
        _age_park(conn, tid, 4 * 86400)

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert res.groups_opened == []
    assert conn.execute(
        "SELECT count(*) FROM healer_groups").fetchone()[0] == 0


def test_fresh_spawn_refusal_parks_open_the_group(conn) -> None:
    """The other side of the anchor fix: brand-new spawn-refusal parks DO
    count and open the incident — fixing finding 2 must not quietly make
    crash-event-less parks unclusterable."""
    ids = [new_task(conn, title=f"fresh spawn-refusal park {i}")
           for i in range(3)]
    for tid in ids:
        _spawn_fail_park(conn, tid, ERR_SYSTEMD_SCOPE)

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert len(res.groups_opened) == 1
    assert sorted(res.groups_opened[0]["members"]) == sorted(ids)


def test_park_older_than_the_event_stream_anchors_on_the_run_end(conn) -> None:
    """A park whose park events predate the event stream (events pruned,
    closed runs remain) anchors on the newest ``task_runs.ended_at``: a run
    that ended 4 days ago is not fresh evidence, even with no park event
    left to read."""
    ids = [new_task(conn, title=f"pre-stream park {i}") for i in range(3)]
    for tid in ids:
        _spawn_fail_park(conn, tid, ERR_SYSTEMD_SCOPE)
        conn.execute(
            "DELETE FROM task_events WHERE task_id = ?"
            " AND kind IN ('spawn_failed', 'blocked')", (tid,))
        conn.execute(
            "UPDATE task_runs SET ended_at = ? WHERE task_id = ?"
            " AND ended_at IS NOT NULL",
            (time.time() - 4 * 86400, tid),
        )
    conn.commit()

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert res.groups_opened == []


def test_park_without_any_timestamped_evidence_keeps_the_benefit_of_the_doubt(conn) -> None:
    """Guardrail for finding 2: NO timestamped evidence is not evidence of
    age. A legacy-shaped card — blocked, crash stamp, its events and runs
    long gone — stays clusterable. The clock-trust rule that keeps
    ``_park_anchor`` honest applies unchanged: absence stamps nothing."""
    ids = [new_task(conn, title=f"stampless park {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
        conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
        conn.execute("DELETE FROM task_runs WHERE task_id = ?", (tid,))
    conn.commit()

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert len(res.groups_opened) == 1
    assert sorted(res.groups_opened[0]["members"]) == sorted(ids)


# ---------------------------------------------------------------------------
# The dead-worker wrapper must never hide what the worker died of (card
# t_d63d98a8). The 80-char fingerprint cut landed INSIDE the crash wrapper
# ("pid N exited ... [owner note] Worker's last output: '<tail>'"), so every
# lost-managed-worker death shared one fingerprint no matter the cause —
# that is what grouped t_3def6189's 16 unrelated parks into one incident.
# Fingerprint = wrapper class + worker tail; same wrapper different tails
# split, same wrapper same tail group.
# ---------------------------------------------------------------------------

def _crash_error(note: str, tail: str, pid: int = 3743635) -> str:
    """One crash park in the verbatim production shape: dispatcher death
    clause, owner note in brackets, worker tail appended as repr()."""
    return (f"pid {pid} exited with code 1 [{note}] "
            f"Worker's last output: {tail!r}")


def test_same_wrapper_different_tails_fingerprint_apart() -> None:
    # The three real distinct causes from the false incident (t_3def6189),
    # all wrapped identically — they must never share a fingerprint again.
    note = "managed worker lost: managed_worker_failed"
    fps = {
        kbd._error_fingerprint(_crash_error(note,
            "Gateway inaccessible: service_identity_unavailable", pid=111)),
        kbd._error_fingerprint(_crash_error(note,
            "Kanban execution unknown; retained by owner", pid=222)),
        kbd._error_fingerprint(_crash_error(note,
            "The drive is out of room", pid=333)),
    }
    assert len(fps) == 3, ("one fingerprint per cause — never one "
                           "fingerprint for every worker death")


def test_same_wrapper_and_tail_group_together() -> None:
    note = "managed worker lost: managed_worker_failed"
    tail = ("Session: local-d596ecd3 Kanban owner refused: Kanban execution "
            "unknown; retained by owner Session: local-8b1d6728")
    assert kbd._error_fingerprint(ERR_WORKER_LOST) == kbd._error_fingerprint(
        _crash_error(note, tail, pid=3799001)), (
        "same wrapper AND same tail is one group (pid normalisation)")


def test_rotating_session_ids_still_group() -> None:
    # Real worker tails embed 'Session: local-<token>' lines that rotate
    # every run (ERR_WORKER_LOST's tail carries two). A run identifier is
    # not a cause: the same fault on two cards must not become two
    # incidents.
    note = "managed worker lost: managed_worker_failed"
    assert kbd._error_fingerprint(_crash_error(note,
        "Session: local-d596ecd3 Kanban execution unknown; retained by owner"
    )) == kbd._error_fingerprint(_crash_error(note,
        "Session: local-8b1d6728 Kanban execution unknown; retained by owner"
    ))


def test_wrapper_class_splits_identical_tails() -> None:
    # The card's decision keeps the wrapper class as a SECONDARY component:
    # a lost-managed-worker booking and an owner-admission booking with the
    # same last words are different recovery paths and group apart.
    tail = "Kanban owner refused: Kanban execution unknown; retained by owner"
    assert kbd._error_fingerprint(_crash_error(
        "managed worker lost: managed_worker_failed", tail,
    )) != kbd._error_fingerprint(_crash_error(
        "owner admission settled interrupted", tail, pid=3743878,
    ))


def test_plain_errors_keep_the_old_fingerprint_rule() -> None:
    # Error text without the crash wrapper grammar (no ``pid N`` head) is
    # untouched by the fix — the systemd-scope cluster depends on the plain
    # first-80 rule, and its string has no wrapper at all.
    assert kbd._error_fingerprint(ERR_SYSTEMD_SCOPE) == ERR_SYSTEMD_SCOPE[:80].lower().strip()
    assert kbd._error_fingerprint(ERR_BUDGET) == ERR_BUDGET[:80].lower().strip()
    # pid/timestamp normalisation still holds outside the wrapper:
    assert kbd._error_fingerprint("spawn failed pid 4242 at 1732345678") == \
        kbd._error_fingerprint("spawn failed pid 99 at 1700000001")


def test_real_sized_session_tokens_do_not_eat_the_tail_window() -> None:
    """Round-2 finding 1, live pair verbatim. Both tails open with
    ``Session: local-<64 hex>`` — 79 characters — and the cause starts
    after the window round-1 cut at. The 14 collapsed live cards (the
    t_3def6189 false incident under a new key) die here: NORMALIZE FIRST,
    truncate second, so the window is spent on the cause."""
    fp_save = kbd._error_fingerprint(ERR_REAL_SAVE_FAIL)
    fp_intr = kbd._error_fingerprint(ERR_REAL_INTERRUPTED)
    assert fp_save != fp_intr, (
        "two causes of death hidden behind a 64-hex session token must "
        "never share a key")
    assert "<session>" in fp_save and "no reply" in fp_save
    assert "<session>" in fp_intr and "waiting for model response" in fp_intr
    assert not fp_save.endswith("session: <session>")
    assert not fp_intr.endswith("session: <session>")


def test_64hex_token_rotation_groups_one_cause() -> None:
    """Rotation guard at the real token size: the same cause behind two
    different 64-hex session tokens stays ONE fingerprint — normalizing
    before truncating must not turn every run into its own incident."""
    note = "managed worker lost: managed_worker_failed"
    tail_a = ("Session: local-" + "a" * 64
              + " Kanban owner refused: Kanban execution unknown; "
                "retained by owner")
    tail_b = ("Session: local-" + "b" * 64
              + " Kanban owner refused: Kanban execution unknown; "
                "retained by owner")
    assert kbd._error_fingerprint(_crash_error(note, tail_a, pid=11)) == \
        kbd._error_fingerprint(_crash_error(note, tail_b, pid=22))


def test_group_member_fingerprint_drift_stays_paused(conn, caplog) -> None:
    """Review round-3, shared-group lens: a member whose crash text drifts
    while its incident is open must NOT escape onto a fresh per-card ladder
    (a rung-1 restart on every drift is the unbounded loop again). It stays
    paused under the open incident. When the incident closes, the release
    path's fingerprint guard still holds it back — its current error no
    longer proves the shared cause — and only then does it ride its OWN
    bounded ladder, once."""
    ids = [new_task(conn, title=f"drift victim {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
    t0 = 1_700_000_000
    res = heal.heal_board(conn, board=_BOARD, now=t0)
    assert len(res.groups_opened) == 1
    pid = res.groups_opened[0]["problem_task_id"]
    victim = ids[0]
    st = heal._get_state(conn, victim)
    assert st is not None and st["phase"] == "paused"

    # The fault mutates mid-incident: an infrastructure retry attempt (the
    # dispatcher's ``infrastructure=True`` path in ``_record_task_failure``
    # updates ``last_failure_error`` on a *blocked* card with no status gate
    # and no new park — exactly the systemd-scope churn that spawned this
    # cluster) stamps a DIFFERENT crash message on the victim. Reproduce
    # that kernel row write directly; ``crash_park``'s trip UPDATE only
    # fires on running/ready/review rows, so it cannot drift a blocked one.
    conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                 (ERR_ADMISSION, victim))
    conn.commit()
    with caplog.at_level(logging.INFO, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 120)
    assert res.scheduled == [] and res.retried == [], (
        "a drifted member must not get a per-card ladder while its "
        "incident is open")
    st = heal._get_state(conn, victim)
    assert st is not None and st["phase"] == "paused"
    row = kb.get_task(conn, victim)
    assert row is not None and row.status == "blocked"
    assert any("member_held_fingerprint_drift" in ln for ln in log_lines(caplog))

    # Incident done: the two matching members release together; the drifted
    # one is held for a human — releasing it on a fixed systemd fault would
    # be a wrong-cause release.
    assert kb.complete_task(conn, pid, summary="linger enabled")
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 3600)
    assert res.groups_released
    assert set(res.groups_released[0]["members"]) == set(ids[1:])
    row = kb.get_task(conn, victim)
    assert row is not None and row.status == "blocked"

    # Incident closed: the drifted member now rides its own ladder — a
    # single rung-1 schedule that can no longer restart on further drift
    # (the alternating-loop test proves the bound).
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 3660)
    assert [s["task_id"] for s in res.scheduled] == [victim]
    assert res.scheduled[0]["delay_s"] == 180


def test_released_group_rearms_only_on_fresh_crash_evidence(conn, caplog) -> None:
    """Card t_e6c1ade0 — the live t_c09f1c38 shape: one short host burst
    stamps the fingerprint, agents then re-type the cards as deliberate
    ``needs_input`` blocks, and the incident opens on that blast radius. An
    operator closes it; the release guard spares every deliberate member, so
    their DEAD ``last_failure_error`` stamps keep feeding the cluster. A
    released fingerprint may therefore never re-arm on pre-release evidence:
    every later pass re-clustered the same stale cards and re-opened an
    identical incident forever. Re-arm requires a fresh infra-failure run
    (``spawn_failed`` etc.) carrying the fingerprint that ENDED AFTER
    ``released_at`` on a currently-blocked card — then the group opens, once.
    """
    ids = []
    for i in range(3):
        tid = new_task(conn, title=f"stale victim {i}")
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
        assert kb.block_task(conn, tid, reason="awaiting human gate",
                             kind="needs_input")
        ids.append(tid)
    t0 = 1_700_000_000

    res = heal.heal_board(conn, board=_BOARD, now=t0)
    assert len(res.groups_opened) == 1
    pid = res.groups_opened[0]["problem_task_id"]

    # Operator closes the incident. Release spares all three deliberate
    # members (nothing releases) but still stamps ``released_at``.
    assert kb.complete_task(conn, pid, summary="burst long over")
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 3600)
    assert len(res.groups_released) == 1
    assert sorted(res.groups_released[0]["held"]) == sorted(ids)
    grp = conn.execute(
        "SELECT released_at FROM healer_groups WHERE fingerprint = ?",
        (kbd._error_fingerprint(ERR_SYSTEMD_SCOPE),),
    ).fetchone()
    assert grp is not None and grp["released_at"] is not None

    # THE DEFECT: days later the same three deliberate cards are still
    # blocked carrying the dead stamps. Passes — live and dry-run — must
    # open NOTHING.
    with caplog.at_level(logging.INFO, logger="hermes.kanban.healer"):
        for now in (t0 + 7200, t0 + 86_400):
            res = heal.heal_board(conn, board=_BOARD, now=now)
            assert res.groups_opened == [], (
                "stale pre-release evidence re-armed a released group")
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 86_500, dry_run=True)
        assert res.groups_opened == []
        refused = [ln for ln in log_lines(caplog)
                   if ln.startswith("heal_group_rearm_refused ")]
    assert refused, "a refused re-arm must be visible in the log"
    assert all(ln.startswith("heal_group_rearm_refused board=") and
               kbd._error_fingerprint(ERR_SYSTEMD_SCOPE) in ln for ln in refused)

    # FRESH evidence: after the release the host refuses a spawn for a 4th
    # card with the SAME fingerprint (the dispatcher's infrastructure path
    # closes a ``spawn_failed`` run and leaves the card retryable), and the
    # card parks blocked on the same stamp. The incident opens again — once.
    fresh = new_task(conn, title="fresh victim")
    assert kb.claim_task(conn, fresh) is not None
    kbd._record_task_failure(conn, fresh, ERR_SYSTEMD_SCOPE,
                             outcome="spawn_failed", release_claim=True,
                             end_run=True, infrastructure=True)
    assert kb.block_task(conn, fresh, reason="host still refuses my spawn",
                         kind="needs_input")
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 90_000)
    assert len(res.groups_opened) == 1
    reopened = res.groups_opened[0]
    assert reopened["fingerprint"] == kbd._error_fingerprint(ERR_SYSTEMD_SCOPE)
    assert reopened["problem_task_id"] != pid
    assert fresh in reopened["members"]

    # Held open: the next tick adds no second incident.
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 90_060)
    assert res.groups_opened == []


def _legacy_fingerprint(error_text: str) -> str:
    """The pre-t_d63d98a8 fingerprint rule (first-80 cut, then normalize) —
    the key EVERY deployed ``healer_groups`` row carries. Duplicated here on
    purpose so the transition tests keep speaking the old language even if
    the healer's frozen copy is ever moved."""
    fp = re.sub(r"\bpid \d+\b", "pid N", error_text[:80])
    fp = re.sub(r"\b\d{10,}\b", "<TS>", fp)
    return fp.lower().strip()


def _seed_group(conn, fingerprint, members, problem_task_id, opened_at,
                released_at) -> None:
    """Write a ``healer_groups`` row directly — the state a PREVIOUS healer
    build left behind, whatever key rule that build used."""
    conn.execute(
        "INSERT INTO healer_groups (fingerprint, board, problem_task_id,"
        " opened_at, members, released_at) VALUES (?, ?, ?, ?, ?, ?)",
        (fingerprint, _BOARD, problem_task_id, opened_at,
         json.dumps(list(members)), released_at),
    )
    conn.commit()


def test_fingerprint_rekey_honours_a_released_legacy_group(conn, caplog) -> None:
    """Round-2 finding 3, live truth: after the deploy, every existing
    ``healer_groups`` row is keyed by the OLD first-80 rule, invisible to a
    new-key cluster. A human has released the incident; its members are
    parked inside the recency window but their parks PREDATE the release —
    dead evidence under #93's rule. The re-key must not resurrect the
    incident; only a crash run that ended after ``released_at`` and
    re-fingerprints to the new key re-arms it, once."""
    t0 = time.time()
    ids = [new_task(conn, title=f"legacy released {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
        _age_park(conn, tid, 2 * 3600.0)  # inside the window, pre-release
    legacy = _legacy_fingerprint(ERR_WORKER_LOST)
    new_fp = kbd._error_fingerprint(ERR_WORKER_LOST)
    assert legacy != new_fp, "premise: the deploy re-keys this cluster"
    _seed_group(conn, legacy, ids, new_task(conn, title="old incident"),
                t0 - 7200, t0 - 3600)

    res = heal.heal_board(conn, board=_BOARD, now=t0)
    assert res.groups_opened == []
    assert [r["fingerprint"] for r in res.groups_rearm_refused] == [new_fp]
    assert res.groups_rearm_refused[0]["members"] == sorted(ids)
    assert res.groups_rearm_refused[0]["released_at"] == t0 - 3600
    assert "heal_group_rearm_refused board=test-board" in "\n".join(
        log_lines(caplog))
    assert conn.execute(
        "SELECT count(*) FROM healer_groups").fetchone()[0] == 1

    # A genuine crash AFTER the release — its run's own error text, #93's
    # evidence rule — re-arms under the NEW key, roster and all.
    fresh = ids[0]
    assert kb.unblock_task(conn, fresh)
    assert kb.claim_task(conn, fresh) is not None
    kbd._record_task_failure(conn, fresh, ERR_WORKER_LOST, outcome="crashed",
                             release_claim=True, end_run=True,
                             infrastructure=True)
    kb.block_task(conn, fresh, reason="crashed again after release",
                  kind="needs_input")
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 60)
    assert len(res.groups_opened) == 1
    opened = res.groups_opened[0]
    assert opened["fingerprint"] == new_fp != legacy
    assert sorted(opened["members"]) == sorted(ids)


def test_fingerprint_rekey_does_not_duplicate_an_open_legacy_group(conn) -> None:
    """The other half of the finding-3 truth table: the OLD incident is
    still OPEN when the deploy lands. Its members (parks fresh, stamps
    unchanged) re-cluster under the new key — that must NOT mint a parallel
    problem card; they stay paused under the open group, which their
    ``healer_task_state`` rows already point at via the legacy key."""
    ids = [new_task(conn, title=f"legacy open {i}") for i in range(3)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
    legacy = _legacy_fingerprint(ERR_WORKER_LOST)
    _seed_group(conn, legacy, ids, new_task(conn, title="incident still open"),
                time.time() - 86400, None)
    # The pre-deploy pass had already paused them under the old key:
    for tid in ids:
        heal._upsert_state(conn, tid, fingerprint=legacy, phase="paused",
                           attempts=0, delay_s=0.0, next_retry_at=None,
                           last_action_at=time.time(), now=time.time())

    res = heal.heal_board(conn, board=_BOARD, now=time.time())
    assert res.groups_opened == []
    assert res.scheduled == []
    assert conn.execute(
        "SELECT count(*) FROM healer_groups WHERE released_at IS NULL"
    ).fetchone()[0] == 1
    for tid in ids:
        state = heal._get_state(conn, tid)
        assert state is not None and state["phase"] == "paused"


def test_legacy_key_group_releases_wrapped_members_on_card_done(conn) -> None:
    """Round-4 blocker — the deploy transition's missing truth-table row.
    Every deployed ``healer_groups`` row carries the LEGACY key, but
    ``_release_groups`` compared the NEW fingerprint rule against it, so
    completing an open legacy incident card post-deploy released ZERO
    wrapped members and stamped ``released_at`` anyway (live: 2 open
    legacy-key wrapped groups with 7 releasable members on
    island-of-misfit-cards — exactly the t_3def6189 population). The fix
    accepts either era's key at the release gate: members still carrying
    the group's key under EITHER rule release together; a member whose
    current error matches neither era keeps its own story and stays held."""
    ids = [new_task(conn, title=f"legacy release {i}") for i in range(2)]
    for tid in ids:
        crash_park(conn, tid, ERR_WORKER_LOST)
    # Roster member that re-crashed with a DIFFERENT cause after the
    # incident opened: it has its own story now and must stay held.
    diverged = new_task(conn, title="legacy release diverged")
    crash_park(conn, diverged, ERR_ADMISSION)
    legacy = _legacy_fingerprint(ERR_WORKER_LOST)
    new_fp = kbd._error_fingerprint(ERR_WORKER_LOST)
    assert legacy != new_fp, "premise: the deploy re-keys this cluster"
    assert _legacy_fingerprint(ERR_ADMISSION) != legacy
    assert kbd._error_fingerprint(ERR_ADMISSION) != legacy
    problem = new_task(conn, title="legacy incident to close")
    _seed_group(conn, legacy, ids + [diverged], problem,
                time.time() - 86400, None)

    kb.add_comment(conn, problem, "ops", "host fixed\n\ndeliverable: none")
    assert kb.complete_task(conn, problem, summary="host fixed")
    res = heal.heal_board(conn, board=_BOARD, now=time.time() + 60)

    assert [sorted(r["members"]) for r in res.groups_released] == [sorted(ids)]
    assert res.groups_released[0]["held"] == [diverged]
    for tid in ids:
        assert kb.get_task(conn, tid).status in ("ready", "todo")
    assert kb.get_task(conn, diverged).status == "blocked"
    # The stamp only lands when the release actually happened — the row's
    # release is real, not the round-3 silent no-op.
    assert conn.execute(
        "SELECT released_at FROM healer_groups WHERE fingerprint = ?",
        (legacy,),
    ).fetchone()[0] is not None


def test_state_table_upgrades_without_last_event_id(conn) -> None:
    """A board database that already carries the pre-watermark
    ``healer_task_state`` table (a pre-review probe created empty tables on
    live boards) gains the column on the next real pass, and a failed card on
    such a board still honours a human unblock (NULL watermark counts any
    ``unblocked`` event — the conservative direction)."""
    t = new_task(conn, title="legacy row")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    now = climb_to_exhausted(conn, t, t0)
    crash_park(conn, t, ERR_WORKER_LOST)  # the rung-3 worker dies too
    now += 60
    assert [f["task_id"] for f in heal.heal_board(conn, board=_BOARD, now=now).failed] == [t]

    # Downgrade the table to the pre-watermark schema, keeping the row.
    conn.execute("ALTER TABLE healer_task_state DROP COLUMN last_event_id")
    conn.commit()
    st = heal._get_state(conn, t)
    assert "last_event_id" not in st and st["phase"] == "failed"

    # Human unblocks + same crash parks it again: the reset must still work.
    assert kb.unblock_task(conn, t)
    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=now + 60)
    assert [s["task_id"] for s in res.scheduled] == [t]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(healer_task_state)")}
    assert "last_event_id" in cols   # schema healed itself


# ---------------------------------------------------------------------------
# Group 4: out of budget -> comment + route to creator, never retry
# ---------------------------------------------------------------------------

def test_budget_exhausted_comments_once_and_routes_to_creator(conn) -> None:
    t = new_task(conn, title="too big", assignee="code-monkey", created_by="principal-engineer")
    crash_park(conn, t, ERR_BUDGET)
    t0 = 1_700_000_000

    res = heal.heal_board(conn, board=_BOARD, now=t0)
    assert [b["task_id"] for b in res.budget_routed] == [t]
    task = kb.get_task(conn, t)
    assert task.status == "blocked"          # never retried
    assert task.assignee == "principal-engineer"  # routed to its creator
    bodies = [c.body for c in kb.list_comments(conn, t)]
    assert sum(1 for b in bodies if "split" in b.lower()) == 1

    # Idempotent: far-future ticks never repeat the comment.
    res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
    assert res.budget_routed == []
    bodies = [c.body for c in kb.list_comments(conn, t)]
    assert sum(1 for b in bodies if "split" in b.lower()) == 1


# ---------------------------------------------------------------------------
# Quota walls and archived parents are never touched
# ---------------------------------------------------------------------------

def test_quota_wall_is_never_retried(conn) -> None:
    t = new_task(conn, title="quota victim")
    crash_park(conn, t, ERR_QUOTA_WALL)
    res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
    assert [q["task_id"] for q in res.quota] == [t]
    assert res.retried == [] and res.scheduled == []
    assert kb.get_task(conn, t).status == "blocked"


def _live(name: str):
    """Return the CURRENTLY-imported module object for *name*.

    A full-suite run must survive module reloads: earlier tests can re-import
    ``hermes_cli.kanban_db_dispatch`` / ``kanban_db_healer`` (the hazard is
    documented in test_kanban_core_functionality.py's ``_drive_worker_exit``),
    and production code resolves both modules with LATE ``from hermes_cli
    import X`` calls — i.e. fresh from ``sys.modules`` on every tick. A
    monkeypatch aimed at this file's collection-time binding would then patch
    a stale copy the healer never calls. Resolve live, patch live.
    """
    import importlib
    return importlib.import_module(name)


def test_active_cooldown_defers_a_due_retry(conn, monkeypatch) -> None:
    """A crash-parked card whose due retry would land inside the dispatcher's
    rate-limit cooldown must NOT be released — the cooldown owns the wall;
    the next tick fires once it clears."""
    t = new_task(conn, title="cooldown race")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    live_kbd = _live("hermes_cli.kanban_db_dispatch")
    monkeypatch.setattr(live_kbd, "check_respawn_guard",
                        lambda *_a, **_k: "rate_limit_cooldown")

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 180)
    assert res.retried == []
    assert [q["task_id"] for q in res.quota] == [t]
    assert kb.get_task(conn, t).status == "blocked"

    monkeypatch.setattr(live_kbd, "check_respawn_guard", lambda *_a, **_k: None)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)
    assert [r["task_id"] for r in res.retried] == [t]


def test_attach_backoff_defers_a_due_retry(conn, monkeypatch) -> None:
    """The healer must not release a card into an active attach backoff (t_3ed53b2b).

    This is the component that keeps handing a crash-parked card whose owner cannot attach back
    to the dispatcher, and each release inside the window spends a bounded ladder rung on a
    worker that never even reaches its owner.
    """
    t = new_task(conn, title="attach-backoff race")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    live_kbd = _live("hermes_cli.kanban_db_dispatch")
    monkeypatch.setattr(live_kbd, "check_respawn_guard",
                        lambda *_a, **_k: "attach_backoff")

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 180)
    assert res.retried == []
    assert [q["task_id"] for q in res.quota] == [t]
    assert kb.get_task(conn, t).status == "blocked"

    monkeypatch.setattr(live_kbd, "check_respawn_guard", lambda *_a, **_k: None)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)
    assert [r["task_id"] for r in res.retried] == [t]


def test_a_non_cooldown_guard_reason_still_releases(conn, monkeypatch) -> None:
    """Control for the defer list: only the cooldown family holds the ladder.

    ``recent_success`` holds a *spawn*, not a wall — releasing into it is the healer doing its
    job, so it must not be swept into the deferral set.
    """
    t = new_task(conn, title="recent success is not a wall")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    live_kbd = _live("hermes_cli.kanban_db_dispatch")
    monkeypatch.setattr(live_kbd, "check_respawn_guard",
                        lambda *_a, **_k: "recent_success")

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 180)
    assert res.quota == []
    assert [r["task_id"] for r in res.retried] == [t]


def test_archived_parent_blocks_release_forever(conn, caplog) -> None:
    """Evan's rule: never unblock a card whose parent is archived (it would
    strand the child). Log it and leave it blocked."""
    parent = new_task(conn, title="parent")
    child = new_task(conn, title="child", parents=[parent])
    kb.add_comment(conn, parent, "ops", "test fixture parent\n\ndeliverable: none")
    kb.complete_task(conn, parent, summary="done")
    assert kb.archive_task(conn, parent)
    crash_park(conn, child, ERR_WORKER_LOST)

    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)

    assert [a["task_id"] for a in res.archived_parent] == [child]
    assert res.retried == [] and res.scheduled == []
    assert kb.get_task(conn, child).status == "blocked"
    assert any(ln.startswith("heal_archived_parent ") and "task=" + child in ln
               for ln in log_lines(caplog))


def _gated_lines(caplog, level: int) -> list[str]:
    """heal_archived_parent lines at exactly *level* (the repeat-suppression
    gate, t_4e83d94a, moves unchanged repeats from WARNING to DEBUG)."""
    return [r.getMessage() for r in caplog.records
            if r.levelno == level
            and r.getMessage().startswith("heal_archived_parent ")]


def test_archived_parent_warns_once_across_ticks(conn, caplog) -> None:
    """t_4e83d94a: a card blocked on an archived parent cannot self-heal, so
    the healer re-sights the identical unchanged state every dispatcher tick.
    The state is news ONCE: 20 unchanged ticks must yield exactly 1 WARNING
    and the remaining 19 at DEBUG. Pre-fix code logs 20 WARNINGs — this test
    fails there, which is what makes it able to catch the defect."""
    parent = new_task(conn, title="parent")
    child = new_task(conn, title="child", parents=[parent])
    kb.add_comment(conn, parent, "ops", "test fixture parent\n\ndeliverable: none")
    kb.complete_task(conn, parent, summary="done")
    assert kb.archive_task(conn, parent)
    crash_park(conn, child, ERR_WORKER_LOST)

    with caplog.at_level(logging.DEBUG, logger="hermes.kanban.healer"):
        for i in range(20):
            res = heal.heal_board(conn, board=_BOARD, now=10 ** 12 + i)
            assert [a["task_id"] for a in res.archived_parent] == [child]
        warns = _gated_lines(caplog, logging.WARNING)
        debugs = _gated_lines(caplog, logging.DEBUG)

    assert len(warns) == 1, f"unchanged state warned {len(warns)}x, want 1"
    assert len(debugs) == 19, f"unchanged repeats logged {len(debugs)}x at DEBUG, want 19"
    child_row = kb.get_task(conn, child)
    assert child_row is not None and child_row.status == "blocked"  # decision unchanged


def test_archived_parent_state_change_warns_again(conn, caplog) -> None:
    """Acceptance rule: WARNING once when the state first appears OR CHANGES.
    Setup identical to test_archived_parent_blocks_release_forever: the link
    exists first, the parent archives (its recompute_ready promotes the
    to-do child to ready), then the child crash-parks behind the archived
    parent — exactly the production stuck card. Flipping the parent back to
    'done' changes the state: the card leaves the archived_parent class (the
    crash ladder picks it up instead — its own lines, and every heal here
    runs at one fixed instant, 180 s short of the first rung, so the ladder
    never fires inside a logging test). Flipping the parent to 'archived'
    again is news: a fresh WARNING."""
    parent = new_task(conn, title="parent")
    child = new_task(conn, title="child", parents=[parent])
    kb.add_comment(conn, parent, "ops", "test fixture parent\n\ndeliverable: none")
    kb.complete_task(conn, parent, summary="done")
    assert kb.archive_task(conn, parent)
    crash_park(conn, child, ERR_WORKER_LOST)

    def set_parent_status(status: str) -> None:
        # The healer's rule reads exactly one thing: p.status. Flip that
        # (raw UPDATE: no recompute_ready, so the child stays put).
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, parent))

    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        # Appears: WARNING 1 (two ticks, one warning).
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
        assert [a["task_id"] for a in res.archived_parent] == [child]
        assert len(_gated_lines(caplog, logging.WARNING)) == 1

        # Changes: parent unarchived -> no longer sighted, nothing announced
        # (the ladder only sights the park at this instant; 180 s until rung 1).
        set_parent_status("done")
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
        assert res.archived_parent == []
        assert res.retried == []
        assert len(_gated_lines(caplog, logging.WARNING)) == 1

        # Re-appears: news again -> WARNING 2.
        set_parent_status("archived")
        res = heal.heal_board(conn, board=_BOARD, now=10 ** 12)
        assert [a["task_id"] for a in res.archived_parent] == [child]
        assert len(_gated_lines(caplog, logging.WARNING)) == 2

    child_row = kb.get_task(conn, child)
    assert child_row is not None and child_row.status == "blocked"  # never touched


def test_group_close_hands_back_held_member_latches(conn, caplog) -> None:
    """t_5bc7aa98 measured incident (board island-of-misfit-cards, 2026-12-10):
    members ride an open shared-failure group (their state rows go
    ``paused`` at the group fingerprint); the parent archives WHILE the
    incident is open; completing the incident card then holds every member
    into ``not_released`` (Evan's archived-parent rule) but stamps
    ``released_at`` anyway. With the group closed no future pass ever
    reaches the paused rows: 25h38m stranded until a human unblocked them.

    Required behaviour: the close is a LATCH HAND-BACK for held members —
    their state rows are deleted and each hand-back announced once at
    WARNING — while the cards STAY blocked (archived-parent cards are
    human-owned by design). Pre-fix RED leg: the state rows survive."""
    cfg = heal.HealerConfig(shared_failure_threshold=2)
    parent = new_task(conn, title="shared parent")
    ids = [new_task(conn, title=f"archived-parent victim {i}", parents=[parent])
           for i in range(2)]
    # The parent completes BEFORE the incident (production dispatch: the
    # members were running workers), so both children are ready to park.
    kb.add_comment(conn, parent, "ops", "fixture parent\n\ndeliverable: none")
    assert kb.complete_task(conn, parent, summary="parent done")
    kb.recompute_ready(conn)
    for tid in ids:
        row = kb.get_task(conn, tid)
        assert row is not None and row.status == "ready"
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
    t0 = 1_700_000_000

    res = heal.heal_board(conn, board=_BOARD, now=t0, config=cfg)
    assert len(res.groups_opened) == 1
    pid = res.groups_opened[0]["problem_task_id"]
    assert sorted(res.groups_opened[0]["members"]) == sorted(ids)
    for tid in ids:  # premise: both members paused at the group fingerprint
        st = heal._get_state(conn, tid)
        assert st is not None and st["phase"] == "paused"
        assert st["fingerprint"] == kbd._error_fingerprint(ERR_SYSTEMD_SCOPE)

    # The shared parent archives WHILE the incident is open — the measured
    # ordering (parent archived 11h36m before the close pass).
    assert kb.archive_task(conn, parent)
    assert kb.complete_task(conn, pid, summary="host back up")

    # A DRY-RUN close pass reports the holds but writes nothing: no stamp,
    # no latch touched, no hand-back WARNING (the once-key must stay armed
    # for the real pass).
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        heal.heal_board(conn, board=_BOARD, now=t0 + 1800, config=cfg,
                        dry_run=True)
    grp = conn.execute(
        "SELECT released_at FROM healer_groups WHERE fingerprint = ?",
        (kbd._error_fingerprint(ERR_SYSTEMD_SCOPE),),
    ).fetchone()
    assert grp is not None and grp["released_at"] is None
    for tid in ids:
        st = heal._get_state(conn, tid)
        assert st is not None and st["phase"] == "paused"
    assert not [ln for ln in log_lines(caplog)
                if ln.startswith("heal_latch_handback ")]

    # Human closes the incident; the REAL close pass holds both members
    # (archived parent) and must hand their latches back, not strand them.
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 3600, config=cfg)

    grp = conn.execute(
        "SELECT released_at FROM healer_groups WHERE fingerprint = ?",
        (kbd._error_fingerprint(ERR_SYSTEMD_SCOPE),),
    ).fetchone()
    assert grp is not None and grp["released_at"] is not None
    rel = res.groups_released[0]
    assert rel["members"] == [] and sorted(rel["held"]) == sorted(ids)
    for tid in ids:
        assert kb.get_task(conn, tid).status == "blocked"  # hand-back, not release
        assert heal._get_state(conn, tid) is None, (
            "paused latch survived the group close — card stranded forever")
        warns = [ln for ln in log_lines(caplog)
                 if ln.startswith("heal_latch_handback ") and "task=" + tid in ln]
        assert len(warns) == 1, f"expected one hand-back WARNING for {tid}"
        assert "reason=archived_parent" in warns[0]


# ---------------------------------------------------------------------------
# Dry run: reports intent, writes nothing
# ---------------------------------------------------------------------------

def test_dry_run_changes_nothing_on_the_board(conn) -> None:
    crash = new_task(conn, title="will be scheduled")
    crash_park(conn, crash, ERR_WORKER_LOST)
    shared = [new_task(conn, title=f"shared {i}") for i in range(3)]
    for tid in shared:
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
    big = new_task(conn, title="too big")
    crash_park(conn, big, ERR_BUDGET)
    before_tasks = {r["id"]: r["status"] for r in conn.execute("SELECT id,status FROM tasks")}

    res = heal.heal_board(conn, board=_BOARD, dry_run=True, now=1_700_000_000)

    # Reports the intent...
    assert [s["task_id"] for s in res.scheduled] == [crash]
    assert len(res.groups_opened) == 1
    assert [b["task_id"] for b in res.budget_routed] == [big]
    # ...but changes nothing at all.
    after_tasks = {r["id"]: r["status"] for r in conn.execute("SELECT id,status FROM tasks")}
    assert after_tasks == before_tasks
    assert res.touched == []
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM healer_groups").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM task_comments WHERE author = ?", (heal.HEALER_AUTHOR,)
    ).fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Dispatcher integration: the tick runs the healer
# ---------------------------------------------------------------------------

def test_dispatch_tick_schedules_a_crash_parked_card(conn) -> None:
    """No new daemon: ``dispatch_once`` itself runs the heal pass, so the
    gateway, the daemon and the CLI all drive the ladder on their 60 s tick."""
    t = new_task(conn, title="tick heals")
    crash_park(conn, t, ERR_WORKER_LOST)
    result = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: None, dry_run=True)
    assert t in result.healed
    # Dry-run dispatch must not have written healer state.
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 0

    result = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: None)
    assert t in result.healed
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 1


def test_healer_disabled_by_config(conn, monkeypatch) -> None:
    # Patch the LIVE module object: dispatch_once imports the healer late
    # (fresh from sys.modules), so a collection-time binding may be stale in
    # a full-suite run — see _live() above.
    monkeypatch.setattr(_live("hermes_cli.kanban_db_healer"), "healer_config",
                        lambda: heal.HealerConfig(enabled=False))
    t = new_task(conn, title="board with healer off")
    crash_park(conn, t, ERR_WORKER_LOST)
    result = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: None)
    assert result.healed == []
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Census population (real board rows, 2026-12-01): classifier-level proof
# ---------------------------------------------------------------------------

def test_census_population_classifies_every_group(conn) -> None:
    """Real population (2026-12-01 census: 211 blocked / 8 boards: 126
    deliberate, 73 crashes, 8x systemd-scope, 4x budget): every recorded
    error string classifies as the card says it must.

    Purely classifier-level: ``classify_blocked`` is the whole decision and
    writes nothing. A full ``heal_board`` over this population would
    legitimately open a shared-failure group (four cards share the systemd
    fingerprint — three of them typed needs_input by workers the host
    refused to even run), which is proven by the group tests above; this
    test pins the classification and the fingerprint that drives it.
    """
    sys_ids = []
    for i in range(3):
        tid = new_task(conn, title=f"sys victim {i}")
        crash_park(conn, tid, ERR_SYSTEMD_SCOPE)
        kb.block_task(conn, tid, reason="needs input", kind="needs_input")
        sys_ids.append(tid)
    t_crash_parked = new_task(conn, title="crash parked")
    crash_park(conn, t_crash_parked, ERR_SYSTEMD_SCOPE)
    t_crash_lost = new_task(conn, title="worker lost")
    crash_park(conn, t_crash_lost, ERR_WORKER_LOST)
    t_quota = new_task(conn, title="quota wall")
    crash_park(conn, t_quota, ERR_QUOTA_WALL)
    t_budget = new_task(conn, title="out of steps")
    crash_park(conn, t_budget, ERR_BUDGET)
    t_deliberate = new_task(conn, title="deliberate")
    kb.block_task(conn, t_deliberate, reason="waiting", kind="needs_input")

    groups = {}
    for row in conn.execute(heal._BLOCKED_SCAN_SQL):
        groups[row["id"]] = heal.classify_blocked(conn, dict(row))

    sys_fp = heal._error_fingerprint(ERR_SYSTEMD_SCOPE)
    # The needs_input-typed trio: classifier-correct is deliberate, but the
    # fingerprint must still be computed so the shared-failure pass sees the
    # blast radius (this is what makes the real 8-card systemd cluster fire).
    for tid in sys_ids:
        assert groups[tid][0] == "deliberate"
        assert groups[tid][1] == sys_fp
    assert groups[t_crash_parked][:2] == ("crash", sys_fp)
    # Blast radius on the real string reaches the threshold: the group WOULD
    # open. (Quota/budget strings are excluded from blast radius.)
    assert len([t for t, g in groups.items() if g[1] == sys_fp]) >= 3
    assert groups[t_crash_lost][0] == "crash"
    assert groups[t_quota][0] == "quota"
    assert groups[t_budget][0] == "budget"
    assert groups[t_deliberate] == ("deliberate", None, "blocked")

    # And the classifier wrote nothing, as it must.
    assert conn.execute("SELECT count(*) FROM healer_task_state").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM healer_groups").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# t_fe07a02e: the quota guard reads the dispatcher's diagnosis, never the
# worker's quoted words. Live victim: t_69607cbc refused its crash ladder
# 38/38 passes because the worker's own status prose said "rate-limited".
# ---------------------------------------------------------------------------

def _classify_one(conn, tid: str) -> tuple:
    groups = {row["id"]: heal.classify_blocked(conn, dict(row))
              for row in conn.execute(heal._BLOCKED_SCAN_SQL)}
    return groups[tid]


def test_prose_rate_limit_wording_in_tail_is_crash_not_quota(conn) -> None:
    """The exact t_69607cbc poison: a plain crash whose WORKER TAIL quotes
    quota-ish prose is a crash. The tail is evidence for humans and for
    grouping, never a diagnosis (same doctrine as the respawn guard's
    ``_RESPAWN_STAMP_SUPERSEDED``: a crash's stamped text is not a quota
    wall, whatever words it contains)."""
    tid = new_task(conn, title="prose-poisoned crash")
    crash_park(conn, tid, ERR_PROSE_RATE_LIMITED)
    group, fp, latest = _classify_one(conn, tid)
    assert group == "crash"
    assert latest == "gave_up"
    assert fp == heal._error_fingerprint(ERR_PROSE_RATE_LIMITED)


def test_prose_blocker_tokens_in_tail_is_crash_not_quota(conn) -> None:
    """Same rule for the shared ``_RESPAWN_BLOCKER_RE`` path: 403/forbidden
    quoted in worker prose must not park the card in the quota lane."""
    tid = new_task(conn, title="prose 403 poison")
    crash_park(conn, tid, ERR_PROSE_BLOCKER_TOKENS)
    assert _classify_one(conn, tid)[0] == "crash"


def test_guard_boundary_wrapper_and_legacy_still_classify(conn) -> None:
    """The fix narrows the guard's region; it must not lose real walls.
    A dispatcher-booked wall (canonical wrapper wording) and a legacy
    non-crash-grammar stamp (whole text IS the diagnosis) both stay quota."""
    t_wall = new_task(conn, title="real wall")
    crash_park(conn, t_wall, ERR_QUOTA_WALL)
    assert _classify_one(conn, t_wall)[0] == "quota"
    t_legacy = new_task(conn, title="legacy stamp")
    crash_park(conn, t_legacy, ERR_LEGACY_QUOTA)
    assert _classify_one(conn, t_legacy)[0] == "quota"


def test_prose_poisoned_card_orders_no_quota_and_ladders(conn) -> None:
    """End-to-end for the victim shape: a real heal pass arms the crash
    ladder for the prose-poisoned card and never orders the quota lane."""
    tid = new_task(conn, title="victim shape")
    crash_park(conn, tid, ERR_PROSE_RATE_LIMITED)
    res = heal.heal_board(conn)
    assert any(s["task_id"] == tid for s in res.scheduled)
    assert not any(q["task_id"] == tid for q in res.quota)


def test_prose_poisoned_card_with_explicit_block_is_deliberate(conn) -> None:
    """The ordering trap: the quota branch runs BEFORE the deliberate
    branch, so the prose poison used to outrank the worker's explicit
    needs_input block. With the tail off the guard's region, the explicit
    block wins, as it does for every other crash-shaped text."""
    tid = new_task(conn, title="prose poison then deliberate block")
    crash_park(conn, tid, ERR_PROSE_RATE_LIMITED)
    kb.block_task(conn, tid, reason="needs input", kind="needs_input")
    group, _, latest = _classify_one(conn, tid)
    assert group == "deliberate"
    assert latest == "blocked"


def test_dry_run_on_legacy_board_without_healer_tables_changes_nothing(conn):
    """A dry run on a board that predates the healer (its database has no
    healer_task_state/healer_groups tables — the kanban board database the
    fleet runs on gains additive tables only when a real pass writes) must
    neither crash nor create the tables: DDL is a write, and "changes
    nothing" means nothing."""
    tid = kb.create_task(conn, title="crash-parked on a legacy board",
                         assignee="worker")
    crash_park(conn, tid, ERR_WORKER_LOST)
    # Simulate a pre-healer schema: drop the additive tables.
    conn.execute("DROP TABLE healer_task_state")
    conn.execute("DROP TABLE healer_groups")
    conn.commit()
    res = heal.heal_board(conn, dry_run=True)
    conn.commit()
    # The card is crash-parked, so the pass engaged with it as intent...
    assert res.scheduled and res.scheduled[0]["task_id"] == tid
    # ...and no tables sprang into existence.
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "healer_task_state" not in names
    assert "healer_groups" not in names


# ---------------------------------------------------------------------------
# CLI surface: `hermes kanban heal --all-boards` (the manual entry point)
# ---------------------------------------------------------------------------

def test_cli_heal_all_boards_beats_the_worker_env_pin(
        healer_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression found by the 2026-12-01 live dry run: ``HERMES_KANBAN_DB``
    (injected into every dispatched worker) OUTRANKS an explicit ``board=``
    argument for machine flows, so a handler that resolved each board via
    ``connect(board=slug)`` scanned the worker's own pinned board once per
    board name and every other board never. The handler must pass an
    explicit ``db_path`` per board, which outranks the pin."""
    import argparse
    import contextlib
    import io

    from hermes_cli import kanban_ops

    # Park one card on the default board and one on a second board, BEFORE
    # the pin exists (board creation itself must not be pinned).
    with kbc.connect() as default_conn:
        t_default = new_task(default_conn, title="crash on the default board")
        crash_park(default_conn, t_default, ERR_WORKER_LOST)
    kb.create_board("alpha")
    with kbc.connect(board="alpha") as alpha_conn:
        t_alpha = new_task(alpha_conn, title="crash on the alpha board")
        crash_park(alpha_conn, t_alpha, ERR_WORKER_LOST)

    # Act as a dispatched worker: the env pin points at the DEFAULT board db.
    monkeypatch.setenv("HERMES_KANBAN_DB", str(healer_home / "kanban.db"))

    ns = argparse.Namespace(all_boards=True, dry_run=True, json=False)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = kanban_ops._cmd_heal(ns)
    out = buf.getvalue()

    assert rc == 0
    assert "board=alpha" in out, f"alpha board not scanned: {out!r}"
    # The alpha section must report ALPHA's card. Under the pin bug the alpha
    # scan silently read the pinned default db instead, so t_alpha never
    # appeared anywhere in the output.
    assert t_alpha in out, f"alpha's parked card not reported: {out!r}"
    assert out.index("board=alpha") < out.index(t_alpha)
