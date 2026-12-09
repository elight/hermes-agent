"""Review-auditor tests (kanban card t_1f2a243c).

The auditor is 100% code. Proven here, one test per spec line:

- crash / bad-format / wrong-author-tag / missing comment each trigger a
  retry at 3, 9, 27 minutes (WARNING lines), then review_failed (ERROR) and
  the card blocks;
- unattributable comments are NOT deleted and are NOT counted;
- a comment counts only when its tag matches its recorded author (E_AUTHOR);
- exactly one decider run starts on all four counted reports; its VERDICT
  line decides go/no-go (approve = go, request changes = no-go);
- a third consecutive no-go round blocks the card and pages Evan;
- a card that left review has its seats killed and its slot freed.

No real processes: fake handles in ``review_fanout._live_procs``.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import review_auditor as ra
from hermes_cli import review_fanout as rf
from hermes_cli.review_launch_log import format_launch_line

CFG = dict(rf.DEFAULTS, enabled=True)

SEATS = {
    "architect1": "architect-a",
    "architect2": "architect-b",
    "correctness": "correctness",
    "test": "test-viewer",
}
DECIDER_PROFILE = "principal-engineer"


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    rf._live_procs.clear()
    ra._seat_first_seen.clear()
    return home


@pytest.fixture
def conn(kanban_home: Path):
    c = kbc.connect()
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _relaunch_patched(monkeypatch: pytest.MonkeyPatch):
    """Relaunches record a fake live handle instead of spawning."""
    calls: list[tuple[str, int]] = []

    def fake_relaunch(*, task_id, role, seat, board, workspace, attempt):
        calls.append((role, attempt))
        proc = _FakeProc(pid=70_000 + attempt)
        rf._live_procs[(task_id, role, attempt)] = proc
        rf.append_fanout_line(board, format_launch_line(
            task=task_id, role=role, profile=seat["profile"], attempt=attempt,
            pid=proc.pid, prompt_relpath="docs/x.md", prompt_sha="c" * 40,
            ts=int(time.time()),
        ))
        return {"pid": proc.pid, "profile": seat["profile"], "prompt": "docs/x.md",
                "sha": "c" * 40, "ts": int(time.time())}

    monkeypatch.setattr(rf, "relaunch_seat", fake_relaunch)
    return calls


class _FakeProc:
    def __init__(self, pid: int, code=None):
        self.pid = pid
        self.returncode = code

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def _t0() -> int:
    # Windows compare against comment created_at (wall clock); run in the
    # future so seeded windows always contain the test's own comments.
    return int(time.time()) + 10_000


def _review_card(conn, title="under review"):
    tid = kb.create_task(conn, title=title, assignee="code-monkey")
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
    conn.commit()
    return tid


def _seed_launch(tid, role, profile, attempt=1, pid=None, board=None):
    pid = pid or (40_000 + hash((tid, role, attempt)) % 1000)
    rf.append_fanout_line(board, format_launch_line(
        task=tid, role=role, profile=profile, attempt=attempt, pid=pid,
        prompt_relpath="docs/x.md", prompt_sha="c" * 40, ts=int(time.time()),
    ))
    proc = _FakeProc(pid)
    rf._live_procs[(tid, role, attempt)] = proc
    return proc


def _seed_exit(tid, role, attempt, code, ts, pid=40_000):
    rf.append_fanout_line(None, f"review_exit task={tid} role={role} "
                                f"attempt={attempt} pid={pid} code={code} ts={ts}")


def _log_lines():
    return rf.fanout_log_path().read_text().splitlines()


def _valid_report(profile):
    return (f"[{profile}] review of the change\n"
            "FINDING: src/a.py#L1-L2 off-by-one on empty input must-fix")


# ---------------------------------------------------------------------------
# Crash + retry ladder
# ---------------------------------------------------------------------------

def test_crash_retries_with_warning_log(conn, caplog):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "correctness", "correctness")
    proc.returncode = 1
    now = _t0()
    with caplog.at_level(logging.INFO, logger="hermes_cli.review_fanout"):
        out = ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert out[tid] == "retrying"
    lines = _log_lines()
    assert f"review_exit task={tid} role=correctness attempt=1 pid={proc.pid} code=1 ts={now}" in lines
    retry = f"review_retry task={tid} role=correctness attempt=1 delay_s=180 reason=crash ts={now}"
    assert retry in lines
    rec = [r for r in caplog.records if retry in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING


def test_retry_ladder_3_9_27_then_fail(conn, _relaunch_patched, caplog):
    tid = _review_card(conn)
    now = _t0()
    # attempt 1 dies immediately → retry in 180s
    proc = _seed_launch(tid, "correctness", "correctness")
    proc.returncode = 1
    ra.audit_tick(conn, None, cfg=CFG, now=now)
    # 3 minutes: relaunch attempt 2, which then dies
    ra.audit_tick(conn, None, cfg=CFG, now=now + 180)
    assert ("correctness", 2) in _relaunch_patched
    rf._live_procs[(tid, "correctness", 2)].returncode = 1
    ra.audit_tick(conn, None, cfg=CFG, now=now + 720)     # detect → retry in 540s
    # 9 minutes: relaunch attempt 3, which then dies
    ra.audit_tick(conn, None, cfg=CFG, now=now + 1260)
    assert ("correctness", 3) in _relaunch_patched
    rf._live_procs[(tid, "correctness", 3)].returncode = 1
    ra.audit_tick(conn, None, cfg=CFG, now=now + 2340)    # detect → retry in 1620s
    # 27 minutes: relaunch attempt 4 (3 retries spent), which then dies
    ra.audit_tick(conn, None, cfg=CFG, now=now + 3960)
    assert ("correctness", 4) in _relaunch_patched
    rf._live_procs[(tid, "correctness", 4)].returncode = 1
    # Done-when 5 (MF6): review_failed is logged at ERROR.
    with caplog.at_level(logging.INFO, logger="hermes_cli.review_fanout"):
        ra.audit_tick(conn, None, cfg=CFG, now=now + 3961)
    lines = _log_lines()
    # NB: never split these lines on "ts=" — "attempts=" and "delay_s=" carry
    # it too; match the full fixed-format field sequence instead.
    delays = [l for l in lines if f"task={tid} role=correctness" in l and "review_retry" in l]
    assert [l.split("delay_s=")[1].split()[0] for l in delays] == ["180", "540", "1620"]
    assert all(r.levelno == logging.WARNING for r in caplog.records
               if "review_retry" in r.getMessage())
    failed = [l for l in lines if l.startswith(
        f"review_failed task={tid} role=correctness attempts=4 last_reason=crash")]
    assert failed
    rec = [r for r in caplog.records if failed[0] in r.getMessage()]
    assert rec and rec[0].levelno == logging.ERROR
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "blocked"
    comments = kb.list_comments(conn, tid)
    assert any(c.author == ra.AUDITOR_AUTHOR for c in comments)


# ---------------------------------------------------------------------------
# Format and author-tag rules
# ---------------------------------------------------------------------------

def test_bad_format_retries(conn, caplog):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "correctness", "correctness")
    proc.returncode = 0
    kb.add_comment(conn, tid, "correctness", "looks fine to me, ship it")  # no tag/findings
    now = _t0()
    with caplog.at_level(logging.INFO, logger="hermes_cli.review_fanout"):
        ra.audit_tick(conn, None, cfg=CFG, now=now)
    retry = f"review_retry task={tid} role=correctness attempt=1 delay_s=180 reason=format ts={now}"
    assert any(retry in l for l in _log_lines())
    # Done-when 5 (MF6): format retries are logged at WARNING.
    rec = [r for r in caplog.records if retry in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING


def test_wrong_author_tag_retries(conn):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "architect1", "architect-a")
    proc.returncode = 0
    # author is the DB row's author (recorded from the posting process); the
    # body signs as someone else -> E_AUTHOR -> the report is not counted.
    kb.add_comment(conn, tid, "architect-a", _valid_report("correctness"))
    now = _t0()
    out = ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert any(f"role=architect1 attempt=1 delay_s=180 reason=format ts={now}" in l
               for l in _log_lines())
    assert out[tid] == "retrying"


def test_missing_comment_retries(conn, caplog):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "test", "test-viewer")
    proc.returncode = 0
    now = _t0()
    with caplog.at_level(logging.INFO, logger="hermes_cli.review_fanout"):
        ra.audit_tick(conn, None, cfg=CFG, now=now)
    retry = f"review_retry task={tid} role=test attempt=1 delay_s=180 reason=missing ts={now}"
    assert any(retry in l for l in _log_lines())
    # Done-when 5 (MF6): missing-comment retries are logged at WARNING.
    rec = [r for r in caplog.records if retry in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING


def test_unattributable_comments_kept_but_not_counted(conn):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "test", "test-viewer")
    proc.returncode = 0
    kb.add_comment(conn, tid, "operator", "[operator] helpful extra review notes")
    now = _t0()
    ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert any("reason=missing" in l for l in _log_lines())
    # The auditor never deletes: the comment is still on the card.
    bodies = [c.body for c in kb.list_comments(conn, tid)]
    assert "[operator] helpful extra review notes" in bodies


# ---------------------------------------------------------------------------
# Decider gate + verdicts
# ---------------------------------------------------------------------------

def _all_seats_valid(conn, tid, exit_ts):
    """Four valid reports; comments exist BEFORE exit_ts so they fall inside
    the attempt window (start, exit_ts]. Exits are pre-seeded in the log, so
    no live handles are needed for these seats."""
    for role, profile in SEATS.items():
        rf.append_fanout_line(None, format_launch_line(
            task=tid, role=role, profile=profile, attempt=1, pid=30_001,
            prompt_relpath="docs/x.md", prompt_sha="c" * 40, ts=int(time.time()),
        ))
        kb.add_comment(conn, tid, profile, _valid_report(profile))
    for role in SEATS:
        _seed_exit(tid, role, 1, 0, exit_ts)


def test_decider_launches_once_on_four_reports(conn):
    tid = _review_card(conn)
    now = _t0()
    _all_seats_valid(conn, tid, now + 5)
    out = ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert out[tid] == "decider_launched"
    dec_lines = [l for l in _log_lines() if f"task={tid} role=decider" in l]
    assert len(dec_lines) == 1
    # second tick must NOT launch a second decider
    out = ra.audit_tick(conn, None, cfg=CFG, now=now + 1)
    assert out[tid] == "decider_running"
    assert len([l for l in _log_lines() if f"task={tid} role=decider" in l]) == 1


def test_decider_no_reports_no_decider(conn):
    tid = _review_card(conn)
    now = _t0()
    proc = _seed_launch(tid, "correctness", "correctness")
    proc.returncode = 0  # exits silently: missing -> retry, nothing satisfied
    ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert not [l for l in _log_lines() if "role=decider" in l]


def _drive_verdict(conn, tid, now, verdict_line):
    _all_seats_valid(conn, tid, now + 5)
    ra.audit_tick(conn, None, cfg=CFG, now=now)          # decider launches (fake)
    kb.add_comment(conn, tid, DECIDER_PROFILE, verdict_line)
    rf._live_procs[(tid, "decider", 1)].returncode = 0
    return ra.audit_tick(conn, None, cfg=CFG, now=now + 60)


def test_verdict_go_recorded(conn, _relaunch_patched):
    tid = _review_card(conn)
    now = _t0()
    out = _drive_verdict(conn, tid, now,
                         "[principal-engineer] VERDICT: go\nPR: https://git/x/131 sha abc rollback: revert")
    assert out[tid] == "verdict_go"
    assert f"review_verdict task={tid} decision=go ts={now + 60}" in _log_lines()


def test_verdict_approve_is_go_and_request_changes_is_no_go(conn, _relaunch_patched):
    tid = _review_card(conn)
    now = _t0()
    out = _drive_verdict(conn, tid, now, "[principal-engineer] VERDICT: approve")
    assert out[tid] == "verdict_go"
    tid2 = _review_card(conn, "second card")
    now2 = _t0()
    out2 = _drive_verdict(conn, tid2, now2, "[principal-engineer] VERDICT: request changes")
    assert out2[tid2] == "verdict_no_go"
    assert any(f"task={tid2} decision=no-go" in l for l in _log_lines())


def test_three_no_go_rounds_block_and_page_evan(conn):
    """Real clock across rounds: each round's comment window opens at the
    previous round's terminal line, which a test-time clock cannot straddle."""
    tid = _review_card(conn)
    for i in range(3):
        if i:
            time.sleep(1.1)  # health: allow HX013 -- clock crossing is the behaviour
        base = int(time.time())
        _all_seats_valid(conn, tid, base + 1)
        ra.audit_tick(conn, None, cfg=CFG, now=base + 1)  # decider launches (fake)
        kb.add_comment(conn, tid, DECIDER_PROFILE, "[principal-engineer] VERDICT: no-go")
        rf._live_procs[(tid, "decider", 1)].returncode = 0
        ra.audit_tick(conn, None, cfg=CFG, now=int(time.time()) + 1)
    lines = _log_lines()
    assert any(l.startswith(f"review_blocked task={tid} no_go_rounds=3") for l in lines)
    comments = kb.list_comments(conn, tid)
    page = [c for c in comments if c.author == ra.AUDITOR_AUTHOR]
    assert page, "escalation comment missing"
    assert page[-1].body.startswith(ra.ESCALATION_MENTION)
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "blocked"
    # The 4th entry into review does not launch anything.
    assert rf.consider_review_row(
        conn, conn.execute("SELECT id, status, workspace_path FROM tasks WHERE id = ?",
                           (tid,)).fetchone(), None, cfg=CFG) is False


# ---------------------------------------------------------------------------
# Abandonment
# ---------------------------------------------------------------------------

def test_card_leaving_review_frees_slot(conn):
    tid = _review_card(conn)
    proc = _seed_launch(tid, "correctness", "correctness")
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
    conn.commit()
    now = _t0()
    out = ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert out[tid] == "left_review"
    assert proc.returncode is not None  # seat killed
    rounds = rf.parse_fanout_log()
    assert rf.active_review_count(rounds) == 0  # slot freed
    assert any("last_reason=left_review" in l for l in _log_lines())


# ---------------------------------------------------------------------------
# Review round 1 must-fix regressions (2026-12-07)
# ---------------------------------------------------------------------------

def test_decider_relaunch_fires_exactly_once_per_tick(conn, _relaunch_patched):
    """MF4: _relaunch_due used to fire without recording the launch and the
    dispatcher called it twice per tick — one due decider relaunch became
    two processes. One due = one launch, across repeated ticks."""
    tid = _review_card(conn)
    now = _t0()
    _all_seats_valid(conn, tid, now + 5)
    ra.audit_tick(conn, None, cfg=CFG, now=now)               # decider attempt 1
    rf._live_procs[(tid, "decider", 1)].returncode = 1        # it crashes
    ra.audit_tick(conn, None, cfg=CFG, now=now + 1)           # death -> retry at +181
    ra.audit_tick(conn, None, cfg=CFG, now=now + 181)         # due: fire exactly once
    ra.audit_tick(conn, None, cfg=CFG, now=now + 182)         # not due again
    assert _relaunch_patched.count(("decider", 2)) == 1
    launches = [l for l in _log_lines()
                if l.startswith("review_launch") and f"task={tid} role=decider" in l]
    assert len(launches) == 2  # attempt 1 + attempt 2; never a third


def test_preplanted_comment_outside_attempt_window_not_counted(conn):
    """MF5: comment windows used to open at ts=0, so a stale comment from
    an earlier round (or one planted before the launch) satisfied the
    four-counted gate. Windows now open at the attempt's launch line."""
    tid = _review_card(conn)
    proc = _seed_launch(tid, "test", "test-viewer")
    proc.returncode = 0
    kb.add_comment(conn, tid, "test-viewer", _valid_report("test-viewer"))
    aged = int(time.time()) - 60   # predates this attempt's launch
    conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ?",
                 (aged, tid))
    conn.commit()
    now = _t0()
    out = ra.audit_tick(conn, None, cfg=CFG, now=now)
    assert any(f"task={tid} role=test attempt=1" in l and "reason=missing" in l
               for l in _log_lines())
    assert out[tid] == "retrying"
    assert not [l for l in _log_lines() if "role=decider" in l]  # gate stayed shut
    # Still not deleted — uncounted comments stay on the card.
    assert [c for c in kb.list_comments(conn, tid) if c.author == "test-viewer"]


def test_deleted_card_mid_review_ends_round_and_frees_slot(conn):
    """Should-fix (auditor #3): a deleted card must not make the auditor
    resurrect it via set_task_status. The round ends with a review_failed
    line (``last_reason=card_gone``) and the slot frees."""
    tid = _review_card(conn)
    proc = _seed_launch(tid, "correctness", "correctness")   # seat still alive
    conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    conn.commit()
    out = ra.audit_tick(conn, None, cfg=CFG, now=_t0())
    assert out[tid] == "gone"
    assert any("last_reason=card_gone" in l for l in _log_lines())
    assert rf.active_round(rf.parse_fanout_log()[tid]) is None  # slot freed
    assert proc.returncode is not None                          # seat not orphaned


def test_resume_escalation_rewrites_a_lost_block(conn):
    """Should-fix (auditor #2): escalation is TWO durable lines
    (review_verdict then review_blocked). If the dispatcher died between
    them, the fan-out would open a 4th round and Evan would never be
    paged. The guard re-derives the block from state alone — and stays
    idempotent once it is present."""
    tid = _review_card(conn)
    base = int(time.time()) - 500
    for i in range(3):
        ts = base + i * 10
        for role, profile in SEATS.items():
            rf.append_fanout_line(None, format_launch_line(
                task=tid, role=role, profile=profile, attempt=1, pid=30_001,
                prompt_relpath="docs/x.md", prompt_sha="c" * 40, ts=ts))
        rf.append_fanout_line(None, format_launch_line(
            task=tid, role="decider", profile=DECIDER_PROFILE, attempt=1, pid=30_002,
            prompt_relpath="docs/x.md", prompt_sha="c" * 40, ts=ts))
        # Verdict written; the block line is LOST (simulated crash).
        rf.append_fanout_line(
            None, f"review_verdict task={tid} decision=no-go ts={ts + 1}")
    out = ra.audit_tick(conn, None, cfg=CFG, now=base + 100)
    assert out[tid] == "escalated"
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "blocked"
    page = [c for c in kb.list_comments(conn, tid) if c.author == ra.AUDITOR_AUTHOR]
    assert len(page) == 1 and page[0].body.startswith(ra.ESCALATION_MENTION)
    assert any(l.startswith(f"review_blocked task={tid} no_go_rounds=3")
               for l in _log_lines())
    # Idempotent: a later tick must not re-page or double-block.
    out = ra.audit_tick(conn, None, cfg=CFG, now=base + 200)
    assert out[tid] == "terminal"
    page = [c for c in kb.list_comments(conn, tid) if c.author == ra.AUDITOR_AUTHOR]
    assert len(page) == 1
    assert len([l for l in _log_lines()
                if l.startswith(f"review_blocked task={tid}")]) == 1
