"""Fan-out dispatch integration tests (t_1f2a243c, review round 1 must-fixes).

Everything here runs through the REAL dispatcher tick
(``kbd.dispatch_once``), because every round-1 defect lived in the seam
between the dispatcher and the fan-out modules, not inside either module:

- MF1: a saturated ready-lane spawn budget must NOT freeze the review
  queue or the auditor tick — the fan-out cap is the review-side cap, and
  the spec forbids reviews starving behind implementers (or the reverse);
- MF2: attempt-1 seats launched through the actual queue path receive the
  card's ``workspace_path`` (it reaches the process ``cwd``);
- MF3: ``--dry-run`` records launch intent only — it never spawns a
  process;
- should-fix: the ``budget_gate`` matrix (dark / busy board / critical
  memory pressure) is pinned directly, as the freeze-priority rule.

No real processes: ``subprocess.Popen`` inside ``review_fanout`` is a fake
that records argv and kwargs (pattern: test_review_fanout.py).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import review_fanout as rf
from hermes_cli.kanban_db_dispatch import review_fanout_lane
from hermes_cli.review_launch_log import format_launch_line

CFG_ON = dict(rf.DEFAULTS, enabled=True)
SEATS = {
    "architect1": "architect-a",
    "architect2": "architect-b",
    "correctness": "correctness",
    "test": "test-viewer",
}


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    rf._live_procs.clear()
    return home


@pytest.fixture
def dispatch_on(monkeypatch: pytest.MonkeyPatch):
    """Review lane opt-in + fan-out on + memory probe pinned (the same
    knobs the queue-merge suite pins, plus the fan-out flag)."""
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config",
                        lambda *a, **k: {"kanban": {"review_dispatch": True}})
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda *a, **k: "unknown")
    monkeypatch.setattr(rf, "fanout_enabled", lambda *a, **k: True)
    monkeypatch.setattr(rf, "fanout_config", lambda *a, **k: CFG_ON)


class FakePopen:
    """Stand-in seat process: records argv AND kwargs (cwd is the MF2
    assertion surface)."""

    pids = iter(range(50_000, 60_000))
    calls: list[tuple[list[str], dict]] = []

    def __init__(self, argv, **kwargs):
        type(self).calls.append((list(argv), kwargs))
        self.pid = next(type(self).pids)
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def fake_spawn(monkeypatch: pytest.MonkeyPatch):
    FakePopen.pids = iter(range(50_000, 60_000))
    FakePopen.calls = []
    monkeypatch.setattr(rf.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(rf, "_restart_safe_seat_argv", lambda t, r, a, argv: argv)
    monkeypatch.setattr(rf, "build_seat_env",
                        lambda **kw: {k: v for k, v in os.environ.items() if k == "PATH"})
    monkeypatch.setattr(rf, "prompt_version_ref", lambda root, rel: "a" * 40)
    rf._live_procs.clear()
    return FakePopen


def _review_card(conn, title, *, assignee="reviewer", workspace=None):
    tid = kb.create_task(conn, title=title, assignee=assignee)
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
    if workspace:
        conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (workspace, tid))
    conn.commit()
    return tid


def _log_lines() -> list[str]:
    p = rf.fanout_log_path()
    return p.read_text().splitlines() if p.exists() else []


# --- MF1: budget saturation must not freeze reviews or the auditor ---------

def test_saturated_ready_lane_still_launches_seats_and_ticks_auditor(
    kanban_home, dispatch_on, fake_spawn, all_assignees_spawnable
):
    """The exact MF1 scenario: board at ``max_in_progress`` (may_spawn
    False), a fan-out round waiting to launch, and a dead seat waiting to
    be reaped. Before the fix, ``if not may_spawn: return`` sat above both
    and the whole review machinery froze."""
    with kbc.connect() as conn:
        # Saturate the ready lane: one properly-claimed running worker at
        # the cap of 1 (a claim-less 'running' row is orphan-bookkeeping
        # and gets reconciled by the tick itself).
        busy = kb.create_task(conn, title="busy worker", assignee="alice")
        assert kb.claim_task(conn, busy) is not None
        # A: fresh review card whose four seats must launch anyway.
        card_a = _review_card(conn, "needs review")
        # B: round already open, correctness seat process died -> auditor
        # must record the exit and schedule a retry on this very tick.
        card_b = _review_card(conn, "round open")
        rf.append_fanout_line(None, format_launch_line(
            task=card_b, role="correctness", profile="correctness", attempt=1,
            pid=41_000, prompt_relpath="docs/x.md", prompt_sha="c" * 40,
            ts=int(time.time()),
        ))

        class _Dead:  # watched proc that just exited 1
            pid = 41_000
            def poll(self): return 1
            def kill(self): pass
        rf._live_procs[(card_b, "correctness", 1)] = _Dead()

        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 42, max_in_progress=1)

    assert res.spawned == []  # ready lane genuinely frozen
    # Seats launched despite the frozen ready lane (fan-out cap governs).
    assert len(FakePopen.calls) == 4
    launched = [l for l in _log_lines() if f"task={card_a}" in l and l.startswith("review_launch")]
    assert {l.split(" role=")[1].split()[0] for l in launched} == set(SEATS)
    # Auditor acted on the same tick: B's dead seat recorded + retried.
    lines = _log_lines()
    assert any(l.startswith(f"review_exit task={card_b} role=correctness")
               and "code=1" in l for l in lines)
    assert any(l.startswith(f"review_retry task={card_b} role=correctness")
               and "reason=crash" in l for l in lines)


# --- MF2: attempt-1 seats carry the card workspace through the real path ---

def test_seats_receive_card_workspace_via_queue(kanban_home, dispatch_on, fake_spawn,
                                                all_assignees_spawnable, tmp_path):
    """_lane_rows -> queue -> review_row_action -> consider_review_row ->
    launch_review -> Popen(cwd=...). The MF1-era code dropped
    workspace_path from the SELECT, so this asserts the WHOLE path."""
    ws = tmp_path / "card-ws"
    ws.mkdir()
    with kbc.connect() as conn:
        _review_card(conn, "workspace card", workspace=str(ws))
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 42, max_in_progress=10)
    assert len(FakePopen.calls) == 4
    for argv, kwargs in FakePopen.calls:
        assert kwargs.get("cwd") == str(ws), (
            f"seat launched without the card workspace: {kwargs}")


# --- MF3: --dry-run must never spawn ----------------------------------------

def test_dry_run_spawns_nothing_and_writes_no_lines(kanban_home, dispatch_on,
                                                    fake_spawn, all_assignees_spawnable):
    """MF3: ``--dry-run`` must start zero reviewer processes. It must also
    write ZERO launch lines: the fan-out log is the auditor's ground truth,
    and an intent line there would parse as a real launch (ghost seats the
    auditor would then retry forever). Intent is reported via the logger."""
    with kbc.connect() as conn:
        _review_card(conn, "dry review")
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 42,
                                max_in_progress=10, dry_run=True)
    assert FakePopen.calls == []           # zero real spawn calls (the MF3 defect)
    assert rf._live_procs == {}            # nothing tracked as running
    assert res.spawned == []
    assert not [l for l in _log_lines() if l.startswith("review_launch")]


# --- should-fix: budget_gate matrix (freeze priority) -----------------------

class _Res:
    def __init__(self, pressure=None):
        self.memory_pressure = pressure


def test_budget_gate_matrix():
    """Dark: legacy early-return shape. Busy + fan-out: proceed, ready lane
    frozen at 0. Critical memory: the whole tick freezes even fan-out."""
    assert review_fanout_lane.budget_gate(_Res(), False, 5, False) == (False, 5)
    assert review_fanout_lane.budget_gate(_Res(), True, 3, True) == (True, 3)
    proceed, budget = review_fanout_lane.budget_gate(_Res("warning"), False, 5, True)
    assert (proceed, budget) == (True, 0)
    assert review_fanout_lane.budget_gate(_Res("critical"), False, 5, True) == (False, 5)
