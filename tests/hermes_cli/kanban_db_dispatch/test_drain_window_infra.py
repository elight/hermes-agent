"""Gateway update/drain-window deaths: who books them, and how they are spaced.

Island board M1 (t_f686a76e): while the gateway drains or restarts for an
``hermes update``, workers either die in flight (rc=130, owner receipt
``[owner admission settled interrupted]``) or their admission is refused
(``Kanban owner refused: Kanban owner silent for 190s: Gateway draining:
not_ready`` / ``Gateway starting: deadline``). None of it is the card's fault.

Disposition (t_517e3b60 review round 3, preserved contracts): booking paths
never read prose — a worker's quoted output is the worker's own words and any
card bug can quote it (t_de9e74d4 census). Whether a drain death COUNTS is
decided structurally, and the class splits in two:

* An attempt that never reached its owner (no ``owner_admitted`` receipt) is
  the attach class of t_45b78d06: charged like any crash, paced per card by the
  respawn guard's ``attach_backoff``, and — the t_de9e74d4 contract preserved —
  subject to the systemic same-error park like any other death. What it can
  never become is ``blocker_auth``: an admission stamp outranks the auth regex
  (test_admission_respawn_guard), and the park names a systemic hold a human
  lifts, not a credentials wall that never clears.
* A death the OWNER'S LEDGER proves the host ended — an ``interrupted``
  admission settle behind rc=130 — and a kernel reclaim booking whose receipt
  says the same, are infrastructure (precedent 88a1c1f4b1): recorded, uncounted,
  breaker untouched, census-invisible, respawn spaced on the shared cooldown.
  A restart-wave of these never parks a single card.

These tests pin the receipted shapes at that precedent — and pin that the same
WORDS without the receipt stay ordinary charged card failures.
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
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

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


def _receipted_worker(conn, root: Path, tid: str, pid: int, *, tail: str, rc: int,
                      outcome: str = "interrupted") -> None:
    """A dead worker whose PROFILE OWNER recorded how the attempt ended.

    Same shape as :func:`_dead_worker_with_log` plus the two things only the
    owner's serve can leave: the ``owner_admitted`` receipt event and the
    admission row, in the owner ledger the receipt points at, settled
    ``outcome``. This pair is the structural evidence the booking paths read;
    prose quoting the same words carries no power (module docstring).
    """
    host = kb._claimer_id().split(":", 1)[0]
    assert kb.claim_task(conn, tid, claimer=f"{host}:w{pid}") is not None
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=?, claim_expires=?"
        " WHERE id=?",
        (pid, int(time.time()) - 120, int(time.time()) - 60, tid),
    )
    run_id = kb.get_task(conn, tid).current_run_id
    request_id = f'kanban:["default","{tid}",1]'
    root.mkdir(parents=True, exist_ok=True)
    store = open_persistence(profile_scope(home=root), eager=True)
    try:
        seed_session(store, "sess-1", "cli")
        seed_admission(store, "sess-1", request_id, "terminal", outcome)
    finally:
        store.close()
    kb._append_event(conn, tid, "owner_admitted",
                     {"db": str(root / "state.db"), "session_id": "sess-1",
                      "pid": 999_999, "request_id": request_id}, run_id=run_id)
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"{tail}\n{KANBAN_WORKER_EXIT_TRAILER}{rc}\n", encoding="utf-8")


# --- grammar (guard-level authority only; see module docstring) ----------------------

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


def test_grammar_is_not_a_booking_authority():
    """The booking package must never import the prose classifier again.

    t_517e3b60 disposition: prose decides GUARD questions only (blocker_auth
    precedence, kernel-written reclaim spacing). If ``kanban_db_dispatch``
    re-imports the grammar, the census and anti-forgery tests in this family
    must be re-decided by a human — do not relax them to satisfy the import.
    """
    import pathlib

    root = pathlib.Path(kbd.__file__).parent
    offenders = [p.name for p in sorted(root.rglob("*.py"))
                 if "is_drain_window_error" in p.read_text(encoding="utf-8")]
    assert not offenders, f"booking package re-imported the prose classifier: {offenders}"


# --- crash sweep booking: the attach class (never admitted), structural -------------

def test_refused_admission_crash_is_a_counted_attach_death(kanban_home):
    """rc=1 + client refusal, no owner receipt: the attach class charges (t_45b78d06),
    stays visible, is not parked (budget left), and never becomes blocker_auth."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70001, DRAIN_TAILS[0])

        kbd.detect_crashed_workers(conn)

        task = kb.get_task(conn, tid)
        run = conn.execute(
            "SELECT outcome, error FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert task.status == "ready"
        assert task.consecutive_failures == 1, "attach class charges (t_45b78d06)"
        assert run["outcome"] == "crashed"  # the death stays visible, honestly booked
        assert "Gateway draining" in run["error"]
        assert not conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()
        assert kbrg.check_respawn_guard(conn, tid) != "blocker_auth", \
            "an admission stamp never becomes a credentials wall (the incident)"


def test_attach_deaths_are_spaced_by_the_backoff_not_the_cooldown(kanban_home, monkeypatch):
    """The respawn guard answers ``attach_backoff`` for repeated attach deaths —
    ``infrastructure_cooldown`` pre-empting it is the round-2 defect. The wide
    cooldown stays armed here so a regression cannot hide."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70401, DRAIN_TAILS[0])
        kbd.detect_crashed_workers(conn)
        assert kbrg.check_respawn_guard(conn, tid) is None, "one death never delays anything"
        _dead_worker_with_log(conn, tid, 70402, DRAIN_TAILS[0])
        kbd.detect_crashed_workers(conn)
        assert kbrg.check_respawn_guard(conn, tid) == "attach_backoff"


def test_attach_storm_parks_systemically_never_as_auth(kanban_home):
    """Three cards die the SAME drain text in one tick, none admitted. The systemic
    same-error hold (>= 3 identical fingerprints -> sticky) is main's, preserved:
    three cards dying identically IS the "a human should look" shape (t_de9e74d4 —
    "the systemic park the fix must not weaken"). What this PR changes is the
    LABEL: each card pays one counted death, and the hold reads as a systemic
    park, never as the never-clearing credentials wall (the 2026-11-20 incident).
    The receipted shape below — what an update/drain wave actually books — parks
    nothing."""
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"storm-{i}", assignee="a") for i in range(3)]
        for i, tid in enumerate(tids):
            _dead_worker_with_log(conn, tid, 70300 + i, DRAIN_TAILS[0])
        kbd.detect_crashed_workers(conn)
        for tid in tids:
            task = kb.get_task(conn, tid)
            assert task.status == "blocked", tid
            assert task.consecutive_failures == 1, tid
            assert kbrg.check_respawn_guard(conn, tid) != "blocker_auth", \
                "an admission stamp never becomes a credentials wall (the incident)"


def test_receipted_wave_parks_nothing(kanban_home):
    """The update/drain wave as it really books: three receipted interrupted
    deaths in one tick. Infrastructure is out of the census by flag, so the
    systemic hold never fires and the breaker never moves."""
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=f"wave-{i}", assignee="a") for i in range(3)]
        for i, tid in enumerate(tids):
            _receipted_worker(conn, kanban_home.parent / f"owner-w{i}", tid, 70800 + i,
                              tail="working", rc=130)
        kbd.detect_crashed_workers(conn)
        for tid in tids:
            task = kb.get_task(conn, tid)
            assert task.status == "ready", tid
            assert task.consecutive_failures == 0, tid
            assert not conn.execute(
                "SELECT 1 FROM task_events WHERE task_id=? AND kind='gave_up'",
                (tid,)).fetchone()


def test_real_crash_gets_no_cooldown(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70501, "RuntimeError: HTTP 500: bad tools")
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, tid).consecutive_failures == 1
        assert kbrg.check_respawn_guard(conn, tid) is None


# --- crash sweep booking: the receipted shape, structural ---------------------------

def test_receipted_restart_death_is_infrastructure(kanban_home, monkeypatch):
    """rc=130 whose admission the OWNER'S ledger settled ``interrupted``: the
    gateway restart ended the attempt (t_f686a76e). Uncounted, breaker
    untouched, run flagged ``infrastructure`` — and spaced by the guard on that
    flag."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _receipted_worker(conn, kanban_home.parent / "owner-a", tid, 70101,
                          tail="working on it", rc=130)

        kbd.detect_crashed_workers(conn)

        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 0
        run = conn.execute(
            "SELECT outcome, metadata, error FROM task_runs WHERE task_id=?"
            " ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        assert run["outcome"] == "crashed", "the worker died; only the accounting changed"
        assert kb._json_dict(run["metadata"]).get("infrastructure") is True
        assert "owner admission settled interrupted" in run["error"]
        assert not conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()
        assert kbrg.check_respawn_guard(conn, tid) == "infrastructure_cooldown"


def test_receipt_words_without_the_receipt_stay_charged(kanban_home):
    """Anti-forgery: quoting the receipt line, or any owner settle that is not
    ``interrupted``, books an ordinary charged crash. The booking reads the
    owner's admission row, never the note's prose."""
    with kbc.connect() as conn:
        forged = kb.create_task(conn, title="m2", assignee="a")
        _dead_worker_with_log(conn, forged, 70202,
                              "[owner admission settled interrupted] crash", rc=130)
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, forged).consecutive_failures == 1, \
            "quoting the receipt is not the receipt"

        settled = kb.create_task(conn, title="m3", assignee="a")
        _receipted_worker(conn, kanban_home.parent / "owner-b", settled, 70203,
                          rc=130, tail="done", outcome="completed")
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, settled).consecutive_failures == 1, \
            "a completed admission settles as the card's own death"


def test_infrastructure_leaves_a_real_failure_alone(kanban_home):
    """Infrastructure neither burns nor forgives: the counter sits where the
    card bug put it."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70204, "RuntimeError: HTTP 500: bad tools")
        kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, tid).consecutive_failures == 1
        _receipted_worker(conn, kanban_home.parent / "owner-c", tid, 70205,
                          tail="working", rc=130)
        kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1


# --- stale reclaim path --------------------------------------------------------------

def test_stale_reclaim_after_owner_restart_does_not_burn(kanban_home, monkeypatch):
    """The reclaim of a receipted interrupted attempt books uncounted — from the
    receipt lookup, not the note — and the guard spaces the retry on the
    kernel-written reclaim text."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _receipted_worker(conn, kanban_home.parent / "owner-d", tid, 70601,
                          tail="working", rc=130)
        # Let the stale-claim reclaim (not the crash sweep) book this one.
        assert kb.release_stale_claims(conn) == 1
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 0
        run = conn.execute(
            "SELECT outcome, error FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert run["outcome"] == "reclaimed"
        assert "owner admission settled interrupted" in run["error"]
        assert kbrg.check_respawn_guard(conn, tid) == "infrastructure_cooldown"


def test_unreceipted_reclaim_still_burns(kanban_home):
    """Without the owner's interrupted settle, a stale reclaim stays an ordinary
    counted reclaim (missing evidence is never proof)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="m1", assignee="a")
        _dead_worker_with_log(conn, tid, 70701, "half-written turn")
        conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?",
                     (int(time.time()) - 60, tid))
        conn.commit()
        assert kb.release_stale_claims(conn) == 1
        assert kb.get_task(conn, tid).consecutive_failures == 1
