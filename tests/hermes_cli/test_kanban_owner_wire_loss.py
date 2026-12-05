"""A worker that lost its owner wire is infrastructure: requeued, uncounted, never parked.

Regression for the 2026-12-04 gateway-stall wave on the hermes-agent board. The gateway's event
loop stalled, five managed workers could not hand their receipts back, and the dispatcher booked
all five as card failures. Three cards froze on the spot because the deaths shared one error
fingerprint and the systemic rule (three identical fingerprints in one tick) parks them with
``sticky=True`` — a human has to unblock each one. The other two escaped only because their crash
text happened to read differently. Same host fault, two fates.

The worker now names this death with its own exit code
(``KANBAN_OWNER_WIRE_LOSS_EXIT_CODE``), which travels the same channels the quota wall (75) and
the terminal provider (78) already use: the reaped wait status, the authority's ``worker_result``
event, or the exit trailer in the worker's log. The dispatcher books what it sees there as
infrastructure — ``consecutive_failures`` untouched, breaker never tripped, respawn spaced by the
respawn guard's cooldown — and never reaches for prose, because the worker's last output is the
worker's own words and an error string that quotes them proves nothing.

Prose keeps zero classification power here on purpose. The census that killed the
string-matching design (t_de9e74d4, review round 2): 43 real deaths carried ``retained by owner``
only inside the worker's own tail, and the head that DOES name the fault
(``[managed worker lost: managed_worker_failed]``) appears on 5 ordinary card bugs too.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

OWNER_WIRE_LOSS = 79

# What one of the stalled owners' workers actually put in its log tail on 2026-12-04. Used as a
# decoy: a death that QUOTES these strings is still an ordinary death.
WIRE_LOSS_PROSE = ("Kanban owner refused: Kanban execution unknown; retained by owner\n"
                   "WorkerPersistenceError: worker_receipt_timeout\n"
                   "WorkerPersistenceError: owner_unavailable")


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


def _dead_worker_with_log(conn, tid: str, pid: int, rc: int | None, tail: str = "the model said something\n") -> None:
    """Claim ``tid`` for a worker that already exited, wrote ``tail``, and is not reaped here.

    ``rc=None`` writes no exit trailer, which is the cross-restart case: the only witness left is
    the ``worker_result`` event the authority wrote for this run.
    """
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute("UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
                 (pid, int(time.time()) - 120, tid))
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    trailer = f"\n{KANBAN_WORKER_EXIT_TRAILER}{rc}\n" if rc is not None else "\n"
    log.write_text(f"{tail}{trailer}", encoding="utf-8")


def _task_row(conn, tid: str):
    return conn.execute(
        "SELECT status, block_kind, block_recurrences, consecutive_failures, last_failure_error "
        "FROM tasks WHERE id = ?", (tid,)).fetchone()


def _latest_run(conn, tid: str):
    return conn.execute(
        "SELECT outcome, error, metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (tid,)).fetchone()


def _gave_up(conn, tid: str):
    """The breaker's verdict for this card, or None when nothing parked it.

    The sticky marker lives in the ``gave_up`` event payload (``_record_task_failure``), not in a
    ``tasks`` column: a systemic park is ``status='blocked'`` plus ``sticky: true`` here.
    """
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'gave_up' ORDER BY id DESC LIMIT 1",
        (tid,)).fetchone()
    return kb._json_dict(row["payload"]) if row is not None else None


# --- the exit kind itself ------------------------------------------------------------------

def test_owner_wire_loss_has_its_own_exit_code():
    """79: sysexits.h ends at 78 (EX_CONFIG) and the code was unused repo-wide before this card.

    The worker's death reaches the dispatcher through ``_exit_code_kind`` exactly like 75 and 78,
    so the classification is one table entry and no text is read.
    """
    assert kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE == OWNER_WIRE_LOSS
    assert kbd._exit_code_kind(OWNER_WIRE_LOSS) == ("owner_wire_loss", OWNER_WIRE_LOSS)
    # The neighbours keep their meanings.
    assert kbd._exit_code_kind(kb.KANBAN_RATE_LIMIT_EXIT_CODE)[0] == "rate_limited"
    assert kbd._exit_code_kind(kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE)[0] == "terminal_provider"
    assert kbd._exit_code_kind(1)[0] == "nonzero_exit"  # an unclassified code is never a pardon


# --- acceptance 1: the wave, booked as what it was ------------------------------------------

def test_owner_wire_loss_death_requeues_the_card_without_charging_it(kanban_home):
    """One 79 death: back to ready, no failure spent, no park, and the board still says why."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="stalled owner", assignee="a")
        _dead_worker_with_log(conn, tid, 700001, OWNER_WIRE_LOSS)

        kbd.detect_crashed_workers(conn)

        row = _task_row(conn, tid)
        assert row["status"] == "ready"
        assert row["block_kind"] is None
        assert row["consecutive_failures"] == 0
        assert row["last_failure_error"], "the board note must stay visible for whoever reads the card"

        run = _latest_run(conn, tid)
        assert run["outcome"] == "crashed", "history says the worker died; only the accounting changed"
        meta = kb._json_dict(run["metadata"])
        assert meta["infrastructure"] is True
        assert meta["exit_code"] == OWNER_WIRE_LOSS
        assert meta["exit_kind"] == "owner_wire_loss"


def test_five_owner_wire_losses_in_one_tick_never_park_a_single_card(kanban_home):
    """The 2026-12-04 shape: five workers die in the same tick on the same fault.

    Under the systemic rule that text alone would be three sticky parks. Under this card every
    one of them requeues, spends nothing, and stays dispatchable.
    """
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"wave {i}", assignee="a") for i in range(5)]
        for i, tid in enumerate(tids):
            _dead_worker_with_log(conn, tid, 700100 + i, OWNER_WIRE_LOSS, tail=f"{WIRE_LOSS_PROSE}\n")

        kbd.detect_crashed_workers(conn)

        for tid in tids:
            row = _task_row(conn, tid)
            assert (row["status"], row["block_kind"], row["consecutive_failures"]) == ("ready", None, 0)
        assert conn.execute("SELECT count(*) FROM task_runs WHERE metadata LIKE '%\"infrastructure\": true%'").fetchone()[0] == 5


def test_the_same_wave_before_this_fix_stays_a_card_failure(kanban_home):
    """No retroactive rescue: rc=1 + ``managed_worker_failed`` still books exactly as today.

    That reason is shared by ordinary card bugs, so classifying it would blame the card for a
    worker exception it cannot see. Documented in the card body's out-of-scope list.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="legacy death", assignee="a")
        _dead_worker_with_log(conn, tid, 700201, 1, tail=f"{WIRE_LOSS_PROSE}\n")

        kbd.detect_crashed_workers(conn)

        row = _task_row(conn, tid)
        assert row["consecutive_failures"] == 1
        assert kb._json_dict(_latest_run(conn, tid)["metadata"]).get("infrastructure") is None


# --- acceptance 2 (B1): the respawn guard keys on a crash-path infra death -------------------

def test_two_owner_wire_losses_are_spaced_by_the_cooldown(kanban_home, monkeypatch):
    """``infrastructure_cooldown`` read only ``spawn_failed``, so a crash-path infra death respawned
    at full tick rate: ready, claim, die in 20 s, repeat. Two of them now trip the same spacing
    the spawn-refusal path already had."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="owner still down", assignee="a")
        for attempt, pid in enumerate([700301, 700302]):
            _dead_worker_with_log(conn, tid, pid, OWNER_WIRE_LOSS)
            kbd.detect_crashed_workers(conn)
            assert _task_row(conn, tid)["consecutive_failures"] == 0
            assert kbd.check_respawn_guard(conn, tid) == "infrastructure_cooldown", f"attempt {attempt}"
        assert conn.execute("SELECT count(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0] == 2


def test_an_ordinary_crash_still_needs_no_infrastructure_cooldown(kanban_home, monkeypatch):
    """Control on the widened keying: a plain crash must not be mistaken for a host fault."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="genuine crash", assignee="a")
        _dead_worker_with_log(conn, tid, 700401, 1, tail="KeyError: workspace\n")
        kbd.detect_crashed_workers(conn)
        assert _task_row(conn, tid)["consecutive_failures"] == 1
        assert kbd.check_respawn_guard(conn, tid) is None


# --- acceptance 4 (+3): prose is not evidence, and infra deaths do not join a real bug --------

def test_infra_deaths_never_pad_a_real_bugs_fingerprint_count(kanban_home):
    """Three deaths share one error text: two host faults and one card bug.

    Counting the infra pair would push the fingerprint to the systemic threshold and sticky-park
    the card that genuinely broke. The card bug pays for itself: one failure, requeued.
    """
    shared = "pid 4242 exited with code 1 [worker died] Worker's last output: 'boom'"
    with kbc.connect() as conn:
        infra_a = kb.create_task(conn, title="infra a", assignee="a")
        infra_b = kb.create_task(conn, title="infra b", assignee="a")
        buggy = kb.create_task(conn, title="card bug", assignee="a")
        details = [
            (infra_a, 11, "host:w11", _infra_dead(shared, 11)),
            (infra_b, 12, "host:w12", _infra_dead(shared, 12)),
            (buggy, 13, "host:w13", kbd._DeadWorker("exit_1", 1, shared, "crashed", {"pid": 13})),
        ]
        sweep = kbd._CrashSweep(crash_details=details)

        kbd._account_crashes(conn, sweep.crash_details)

        assert _task_row(conn, infra_a)["consecutive_failures"] == 0
        assert _task_row(conn, infra_b)["consecutive_failures"] == 0
        bug = _task_row(conn, buggy)
        assert bug["consecutive_failures"] == 1
        assert bug["status"] != "blocked", \
            "co-occurrence with a host fault must not park a real bug"
        assert _gave_up(conn, buggy) is None


def _infra_dead(error_text: str, pid: int) -> kbd._DeadWorker:
    return kbd._DeadWorker("owner_wire_loss", OWNER_WIRE_LOSS, error_text, "crashed",
                           {"pid": pid, "exit_code": OWNER_WIRE_LOSS, "infrastructure": True},
                           infrastructure=True)


def test_three_identical_card_bugs_still_trip_the_sticky_rule(kanban_home):
    """The systemic park the fix must not weaken: three identical ordinary deaths, one tick."""
    tids = []
    with kbc.connect() as conn:
        for i, pid in enumerate([700501, 700502, 700503]):
            tid = kb.create_task(conn, title=f"bug {i}", assignee="a")
            tids.append(tid)
            _dead_worker_with_log(conn, tid, pid, 1, tail="KeyError: workspace\n")
        kbd.detect_crashed_workers(conn)
        for tid in tids:
            row = _task_row(conn, tid)
            assert row["status"] == "blocked"
            assert row["consecutive_failures"] == 1, "sticky parks at the first occurrence"
            verdict = _gave_up(conn, tid)
            assert verdict is not None and verdict["sticky"] is True


def test_a_quoted_exit_trailer_cannot_forgive_a_crash(kanban_home, monkeypatch):
    """Wait-status outranks the log trailer (existing priority), so a worker whose output PRINTS
    ``[kanban-worker-exit] rc=79`` while it really exited 1 is still a card failure — and three of
    them still sticky-park."""
    pids = [700601, 700602, 700603]
    tids = []
    with kbc.connect() as conn:
        for pid in pids:
            tid = kb.create_task(conn, title=f"impostor {pid}", assignee="a")
            tids.append(tid)
            _dead_worker_with_log(conn, tid, pid, OWNER_WIRE_LOSS,
                                  tail=f"{WIRE_LOSS_PROSE}\n{KANBAN_WORKER_EXIT_TRAILER}{OWNER_WIRE_LOSS}\n")
            # The reaper saw this child exit 1; the trailer in the log is a lie the worker printed.
            kbd._recent_worker_exits[pid] = (1 << 8, time.time())

        kbd.detect_crashed_workers(conn)

        for tid in tids:
            row = _task_row(conn, tid)
            assert row["consecutive_failures"] == 1
            assert row["status"] == "blocked"
            verdict = _gave_up(conn, tid)
            assert verdict is not None and verdict["sticky"] is True
            assert kb._json_dict(_latest_run(conn, tid)["metadata"]).get("infrastructure") is None
    kbd._recent_worker_exits.clear()


# --- acceptance 5: the authority's recorded exit code survives a dispatcher restart -----------

def test_authority_exit_code_books_infra_with_no_log_and_no_reap(kanban_home):
    """Managed workers are the OWNER's children: the per-tick dispatcher cannot reap them and the
    log trailer may be missing. The run's ``worker_result`` event is the durable witness, and an
    infra death must still be recognised from it after a dispatcher restart."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="managed loss", assignee="a")
        host = kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, tid, claimer=f"{host}:w700701")
        task = conn.execute("SELECT current_run_id, claim_lock FROM tasks WHERE id = ?", (tid,)).fetchone()
        conn.execute("UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
                     (700701, int(time.time()) - 120, tid))
        kb._append_event(conn, tid, "worker_bound", {"pid": 700701, "claim_lock": task["claim_lock"]},
                         run_id=task["current_run_id"])
        kb._append_event(conn, tid, "worker_result",
                         {"pid": 700701, "claim_lock": task["claim_lock"], "exit_code": OWNER_WIRE_LOSS,
                          "last_output": ""},
                         run_id=task["current_run_id"])
        conn.commit()

        kbd.detect_crashed_workers(conn)

        row = _task_row(conn, tid)
        assert (row["status"], row["block_kind"], row["consecutive_failures"]) == ("ready", None, 0)
        meta = kb._json_dict(_latest_run(conn, tid)["metadata"])
        assert meta["infrastructure"] is True
        assert meta["exit_code"] == OWNER_WIRE_LOSS
