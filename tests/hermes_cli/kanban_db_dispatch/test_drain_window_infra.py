"""Gateway update/drain-window deaths are infrastructure, not card failures.

Island board M1 (t_f686a76e): while the gateway drains or restarts for a
``hermes update``, workers either die in flight (rc=130, owner note
``[owner admission settled interrupted]``) or their admission is refused
(``Kanban owner refused: Kanban owner silent for 190s: Gateway draining:
not_ready`` / ``Gateway starting: deadline``). The dispatcher booked every one
of these against the card's unified breaker: on the Dec-4 06:10–06:20 window
three cards hit ``gave_up`` at ``failures: 2`` with the default
``failure_limit: 2``, and any card already sitting at 1 died on the next
window. Nothing about the card failed — the platform closed the road.

Precedent 88a1c1f4b1 (config-plane outage → ``infrastructure``): an
infrastructure failure records the run but leaves ``consecutive_failures``
alone. These tests pin the same treatment for the drain class, on every path
that books it (crash sweep, systemic-same-error grouping, stale reclaim) and
in the respawn guard that spaces the retry.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_respawn_guard as kbrg
from hermes_cli.kanban_worker_error import is_drain_window_error
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

# Live texts from island-of-misfit-cards task_events, Dec 3-4 2026 (verbatim
# shapes; pid/digits vary and the fingerprint normalizes them).
DRAIN_TAILS = [
    "Kanban owner refused: Kanban owner silent for 190s: Gateway draining: not_ready",
    "Kanban owner refused: Kanban owner silent for 378s: Gateway starting: deadline",
    "Kanban owner refused: Kanban owner silent for 202s: Gateway draining: update_paused",
]


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _dead_worker_with_log(conn, tid: str, pid: int, tail: str, rc: int = 1) -> None:
    """Claim ``tid`` for a worker that already exited ``rc`` printing ``tail``."""
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        f.write(
            f"{tail}\n\nResume this session with:\n  hermes --resume x\n\n"
            f"{KANBAN_WORKER_EXIT_TRAILER}{rc}\n"
        )


# --- grammar ----------------------------------------------------------------------

@pytest.mark.parametrize("tail", DRAIN_TAILS)
def test_refused_admission_crash_reads_as_drain_window(tail):
    stitched = f"pid 4151549 exited with code 1 Worker's last output: '{tail}'"
    assert is_drain_window_error(stitched)


def test_owner_restart_receipt_reads_as_drain_window():
    stitched = (
        "pid 4105803 exited with code 130 [owner admission settled interrupted] "
        "Worker's last output: 'working on it'"
    )
    assert is_drain_window_error(stitched)


@pytest.mark.parametrize("bare", [
    "Gateway draining: update_paused",
    "Gateway admission refused: Kanban owner silent for 190s: Gateway draining: not_ready",
])
def test_headless_admission_refusal_reads_as_drain_window(bare):
    assert is_drain_window_error(bare)


@pytest.mark.parametrize("text", [
    # A real crash must never be laundered.
    "pid 9 exited with code 1 Worker's last output: 'RuntimeError: HTTP 500: bad tools'"
    " pid 9 died",
    # A card whose WORK is drain-log forensics quotes the phrases without being
    # one: only the client's refusal verbs qualify a worker tail.
    "pid 9 exited with code 1 Worker's last output: 'the gateway.log line says "
    "\\\"Gateway draining: update_paused\\\" — that is what we are investigating'",
    # Spawn-path infrastructure has its own classifier; grammar stays honest.
    "cannot create restart-safe systemd scope unit: Transaction is cancelled",
    "no usable model: profile config backend unavailable",
])
def test_ordinary_failures_are_not_drain_window(text):
    assert not is_drain_window_error(text)


# --- crash sweep booking ------------------------------------------------------------

def test_drain_death_does_not_burn_the_card(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70001, DRAIN_TAILS[0])

        kbd.detect_crashed_workers(conn)

        task = kb.get_task(conn, tid)
        run = conn.execute(
            "SELECT outcome, error FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert task.status == "ready"
        assert task.consecutive_failures == 0
        assert run["outcome"] == "crashed"  # the death stays visible, honestly booked
        assert "Gateway draining" in run["error"]
        assert not conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()


def test_repeated_drain_deaths_never_trip_the_breaker(kanban_home):
    """failure_limit=2 (the shipped default): three drain windows, still alive."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        for i, tail in enumerate(DRAIN_TAILS):
            _dead_worker_with_log(conn, tid, 70100 + i, tail)
            kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 0


def test_drain_death_does_not_reset_a_real_failure(kanban_home):
    """Infrastructure leaves the counter ALONE — it neither burns nor forgives."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70201, "RuntimeError: HTTP 500: bad tools")
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, tid).consecutive_failures == 1
        _dead_worker_with_log(conn, tid, 70202, DRAIN_TAILS[1])
        kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1


def test_drain_storm_does_not_trip_systemic_hold(kanban_home):
    """Three cards die the SAME drain text in one tick. The systemic same-error
    hold (≥3 identical fingerprints → sticky ``force_trip``) is for poison that
    reproduces on any host; a fleet-wide window is not. None may block."""
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"storm-{i}", assignee="a") for i in range(3)]
        for i, tid in enumerate(tids):
            _dead_worker_with_log(conn, tid, 70300 + i, DRAIN_TAILS[0])
        kbd.detect_crashed_workers(conn)
        for tid in tids:
            task = kb.get_task(conn, tid)
            assert task.status == "ready", tid
            assert task.consecutive_failures == 0, tid


# --- stale reclaim path ---------------------------------------------------------------

def test_stale_reclaim_after_owner_restart_does_not_burn(kanban_home):
    """The reclaim error carries the owner's receipt splice (apply_attempt_note):
    ``stale_lock=... [owner admission settled interrupted]``. Drain class too."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        burned = kbd._record_task_failure(
            conn, tid,
            error="stale_lock=host:41 pid 41 gone [owner admission settled interrupted]",
            outcome="reclaimed", failure_limit=2, release_claim=False, end_run=False,
        )
        assert burned is False
        assert kb.get_task(conn, tid).consecutive_failures == 0


# --- respawn guard pacing -----------------------------------------------------------

def test_drain_crash_gets_the_infrastructure_cooldown(kanban_home, monkeypatch):
    # The card is retryable — but paced, like every other infrastructure
    # refusal. The fixture zeroed the cooldown for deterministic sweeps;
    # this test exercises the real spacing window.
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70401, DRAIN_TAILS[0])
        kbd.detect_crashed_workers(conn)
        assert kbrg.check_respawn_guard(conn, tid) == "infrastructure_cooldown"


def test_real_crash_gets_no_cooldown(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70501, "RuntimeError: HTTP 500: bad tools")
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, tid).consecutive_failures == 1
        assert kbrg.check_respawn_guard(conn, tid) is None
