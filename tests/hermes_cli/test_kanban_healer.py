"""Tests for the kanban healer (card t_4765f873).

The healer is plain code (no AI model) that runs on the dispatcher tick and
self-heals cards the failure breaker parked in ``blocked`` after worker
crashes, while never touching deliberate blocks.

Error strings in this file are copied VERBATIM from live board rows on
2026-12-01 (read-only census across all boards' kanban.db) so classification
is proven against the real population, not invented samples.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_healer as heal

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

_BOARD = "test-board"


@pytest.fixture
def healer_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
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


def crash_park(conn, task_id: str, error: str) -> None:
    """Park *task_id* exactly the way the real failure breaker does:
    ``_record_task_failure`` with a tripped limit -> ``gave_up`` event +
    ``blocked`` status + ``last_failure_error``.

    Drives the counter to ``DEFAULT_FAILURE_LIMIT`` (2), NOT 1: a park with
    a counter below the default limit is auto-released by the kernel's own
    ``recompute_ready`` on any completion, which no production breaker park
    ever is (the breaker only trips at counter >= limit)."""
    tripped = False
    for _ in range(3):
        tripped = kbd._record_task_failure(
            conn, task_id, error, outcome="crashed",
        )
        if tripped:
            break
    assert tripped, "breaker did not trip"


def new_task(conn, title="card", assignee="code-monkey", created_by="principal-engineer", **kw):
    return kb.create_task(conn, title=title, assignee=assignee,
                          created_by=created_by, **kw)


def log_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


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

    # Rung 3 at +1620 s.
    crash_park(conn, t, ERR_WORKER_LOST)
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 721 + 1620)
    assert [r["task_id"] for r in res.retried] == [t]
    rung3 = [ln for ln in log_lines(caplog) if ln.startswith("heal_retry ") and "attempt=3" in ln]
    assert len(rung3) == 1 and "delay_s=1620" in rung3[0]

    # Fourth parking: out of rungs -> failed, ERROR line, card left blocked.
    crash_park(conn, t, ERR_WORKER_LOST)
    with caplog.at_level(logging.ERROR, logger="hermes.kanban.healer"):
        res = heal.heal_board(conn, board=_BOARD, now=t0 + 2341 + 60)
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


def test_new_fingerprint_restart_the_ladder(conn) -> None:
    """A *different* crash after a released retry is a new problem: the ladder
    restarts at rung 1 spacing instead of escalating to 540 s."""
    t = new_task(conn, title="two different crashes")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    heal.heal_board(conn, board=_BOARD, now=t0 + 180)   # rung 1 fires
    crash_park(conn, t, ERR_ADMISSION)                  # different error

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)
    assert [s["task_id"] for s in res.scheduled] == [t]
    assert res.scheduled[0]["delay_s"] == 180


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
    now = t0
    for d in (180, 540, 1620):
        now += d
        heal.heal_board(conn, board=_BOARD, now=now)
        crash_park(conn, t, ERR_WORKER_LOST)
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


def test_exhausted_ladder_expires_after_a_healthy_gap(conn) -> None:
    """Review round-1 defect P3: rung 3 fires, the card runs HEALTHY for 30
    days, then crashes once. A park 30 days later is a new incident, not a
    crash loop — the exhausted state must expire on the same healthy-gap
    rule as the waiting state. (Without the gap, a quick re-park still fails
    instantly: ``test_crash_ladder_retries_at_3_9_27_minutes_then_fails``
    parks 60 s after the last rung and asserts the immediate ``heal_failed``.)"""
    t = new_task(conn, title="old wound")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    now = t0
    for d in (180, 540, 1620):
        now += d
        res = heal.heal_board(conn, board=_BOARD, now=now)
        if d != 1620:
            crash_park(conn, t, ERR_WORKER_LOST)
    assert [r["task_id"] for r in res.retried] == [t]   # rung 3 just fired
    assert heal._get_state(conn, t)["phase"] == "exhausted"

    # 30 healthy days, then one crash.
    crash_park(conn, t, ERR_WORKER_LOST)
    res = heal.heal_board(conn, board=_BOARD, now=now + 30 * 86400)
    assert res.failed == []
    assert [s["task_id"] for s in res.scheduled] == [t]
    assert res.scheduled[0]["delay_s"] == 180
    st = heal._get_state(conn, t)
    assert st["phase"] == "waiting" and st["attempts"] == 0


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
    now = t0
    for d in (180, 540, 1620):
        now += d
        heal.heal_board(conn, board=_BOARD, now=now)
        crash_park(conn, t, ERR_WORKER_LOST)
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


def test_active_cooldown_defers_a_due_retry(conn, monkeypatch) -> None:
    """A crash-parked card whose due retry would land inside the dispatcher's
    rate-limit cooldown must NOT be released — the cooldown owns the wall;
    the next tick fires once it clears."""
    t = new_task(conn, title="cooldown race")
    crash_park(conn, t, ERR_WORKER_LOST)
    t0 = 1_700_000_000
    heal.heal_board(conn, board=_BOARD, now=t0)
    monkeypatch.setattr(kbd, "check_respawn_guard",
                        lambda *_a, **_k: "rate_limit_cooldown")

    res = heal.heal_board(conn, board=_BOARD, now=t0 + 180)
    assert res.retried == []
    assert [q["task_id"] for q in res.quota] == [t]
    assert kb.get_task(conn, t).status == "blocked"

    monkeypatch.setattr(kbd, "check_respawn_guard", lambda *_a, **_k: None)
    res = heal.heal_board(conn, board=_BOARD, now=t0 + 181)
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
    monkeypatch.setattr(heal, "healer_config",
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
