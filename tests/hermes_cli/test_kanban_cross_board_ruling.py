"""Cross-board enforcement for fenced executions — ruling t_5e200bf8 (Evan, 2026-11-29).

Policy under test (decided; enforcement lives in the CLI, not in env vars):
  * a fenced execution (dispatcher worker ``HERMES_KANBAN_TASK`` set, or a
    delegated child / scrubbed descendant carrying ``HERMES_DELEGATED_CHILD_CONTEXT``)
    MAY write a COMMENT to a sibling board via ``hermes kanban --board <other>``
    — the single sanctioned cross-board write, through the audited ``add_comment``
    path (one comment row, correct author, zero lifecycle side effects);
  * every OTHER cross-board mutation refuses with a non-zero exit and a one-line
    error naming the ruling and the orchestrator/gateway lane;
  * reads keep resolving to the worker's pinned board (no behavior change);
  * same-board behavior is bit-identical, including the pre-existing
    delegated-child CLI denials for marker-carrying subprocesses.

The env pins are advisory (``env -u`` strips them — qa run 2832 proved it), so
refusals must be keyed on the FENCE predicate, not on pin presence: stripping
``HERMES_KANBAN_DB`` / ``HERMES_KANBAN_BOARD`` must never turn a refused
mutation into an allowed one. When the strips leave own-board identity
unknowable, the gate FAILS CLOSED — every explicit ``--board`` mutation counts
as foreign, including when the ambient ``<root>/kanban/current`` pointer names
the target (round-1 review, PR #72).
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

OWN = "home-board"
OTHER = "sibling"

_PIN_ENV_KEYS = ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD")


@pytest.fixture(autouse=True)
def _clean_kanban_env(monkeypatch):
    for key in (
        "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_HOME",
        "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_ATTACHMENTS_ROOT", "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def boards(tmp_path, monkeypatch):
    """Hermetic kanban home with two boards, one task each. Returns the home path."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    kb.create_board(OWN)
    kb.create_board(OTHER)
    with kbc.connect_closing(board=OWN) as conn:
        own_task_id = kb.create_task(conn, title="own-board task", assignee="code-monkey")
    with kbc.connect_closing(board=OTHER) as conn:
        other_task_id = kb.create_task(conn, title="sibling-board task", assignee="other")
        other_task2_id = kb.create_task(conn, title="sibling second task", assignee="other")

    monkeypatch.setenv("HERMES_KANBAN_BOARD", OWN)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.board_dir(OWN) / "kanban.db"))
    return {
        "home": home,
        "own_task": str(own_task_id),
        "other_task": str(other_task_id),
        "other_task2": str(other_task2_id),
    }


def _fence(boards, monkeypatch, shape: str) -> None:
    """Apply the ruling's fence in one of its two real shapes."""
    if shape == "task":
        monkeypatch.setenv("HERMES_KANBAN_TASK", boards["own_task"])
    elif shape == "marker":
        # The scrubbed-subprocess shape a dispatcher worker's terminal tool
        # actually runs with: TASK removed, marker carrying the fenced root.
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", str(boards["home"]))
    else:  # pragma: no cover - fixture bug
        raise AssertionError(f"unknown fence shape {shape!r}")


@pytest.fixture
def run_cli():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)

    def run(*argv: str) -> int:
        return kc.kanban_command(parser.parse_args(["kanban", *argv]))

    return run


def _rows(board: str, sql: str):
    """Direct read of a board DB — independent of the CLI resolution under test."""
    conn = sqlite3.connect(kb.board_dir(board) / "kanban.db")
    conn.row_factory = sqlite3.Row
    try:
        return [tuple(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _board_db(board: str):
    return kb.board_dir(board) / "kanban.db"


def _snapshot(board: str, task_id: str):
    return {
        "tasks": _rows(board, f"SELECT id, status, assignee, completed_at FROM tasks WHERE id='{task_id}'"),
        "comments": _rows(board, "SELECT author, body FROM task_comments"),
        "events": _rows(board, "SELECT kind FROM task_events"),
        "count": _rows(board, "SELECT COUNT(*) FROM tasks")[0][0],
    }


# ---------------------------------------------------------------------------
# Leg 1 — ALLOW: the sanctioned cross-board comment lands on the NAMED board
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["task", "marker"])
def test_cross_board_comment_lands_on_named_board(run_cli, boards, monkeypatch, shape):
    _fence(boards, monkeypatch, shape)
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *a, **k: "evan")

    rc = run_cli("--board", OTHER, "comment", boards["other_task"], "cross-board note per card body")
    assert rc == 0, "sanctioned cross-board comment must exit 0 without env-stripping pins"

    comments = _rows(OTHER, "SELECT author, body FROM task_comments")
    assert comments == [("evan", "cross-board note per card body")], (
        "comment must land on the NAMED foreign board with the normal author"
    )
    # The audited add_comment path = exactly one comment row + its own
    # 'commented' audit event; NO lifecycle rows, NO status change.
    # ('created' rows pre-exist from the fixture's task creation.)
    events = [r[0] for r in _rows(
        OTHER, f"SELECT kind FROM task_events WHERE task_id='{boards['other_task']}' AND kind!='created'")]
    assert set(events) == {"commented"}, f"unexpected lifecycle events: {events}"
    status = _rows(OTHER, f"SELECT status FROM tasks WHERE id='{boards['other_task']}'")
    assert status == [("ready",)], "cross-board comment must not touch task state"
    assert _rows(OWN, "SELECT COUNT(*) FROM task_comments")[0][0] == 0, (
        "the pinned board must not silently receive the comment"
    )


# ---------------------------------------------------------------------------
# Leg 2 — REFUSE: every other fenced cross-board mutation, named error, rc != 0
# ---------------------------------------------------------------------------

REFUSED_CASES = {
    "complete": lambda b: ("complete", b["other_task"]),
    "claim": lambda b: ("claim", b["other_task"]),
    "block": lambda b: ("block", b["other_task"], "cross"),
    "unblock": lambda b: ("unblock", b["other_task"]),
    "schedule": lambda b: ("schedule", b["other_task"], "later"),
    "assign": lambda b: ("assign", b["other_task"], "alice"),
    "request-review": lambda b: ("request-review", b["other_task"]),
    "request-changes": lambda b: ("request-changes", b["other_task"], "nope"),
    "create": lambda b: ("create", "cross-board task"),
    "link": lambda b: ("link", b["other_task"], b["other_task2"]),
    "heartbeat": lambda b: ("heartbeat", b["other_task"]),
    "attach": lambda b: None,  # needs a real file; built in the test body
}


@pytest.mark.parametrize("shape", ["task", "marker"])
@pytest.mark.parametrize("case", list(REFUSED_CASES))
def test_cross_board_mutations_refuse(run_cli, boards, monkeypatch, shape, case, capsys, tmp_path):
    _fence(boards, monkeypatch, shape)
    argv = REFUSED_CASES[case](boards)
    if argv is None:
        f = tmp_path / "payload.txt"
        f.write_text("x", encoding="utf-8")
        argv = ("attach", boards["other_task"], str(f))

    before = _snapshot(OTHER, boards["other_task"])
    rc = run_cli("--board", OTHER, *argv)
    err = capsys.readouterr().err

    assert rc != 0, f"cross-board {case} must refuse for a fenced execution"
    assert "t_5e200bf8" in err, f"refusal must name the ruling: {err!r}"
    assert "orchestrator" in err and "gateway" in err, (
        f"refusal must name the orchestrator/gateway lane: {err!r}"
    )
    assert _snapshot(OTHER, boards["other_task"]) == before, (
        f"refused {case} must leave the foreign board byte-identical"
    )
    # And it must not have silently landed on the worker's own board either
    # (the fixture creates exactly one own-board task; today's silent
    # re-resolution onto the pin would add/mutate rows there).
    assert _rows(OWN, "SELECT COUNT(*) FROM tasks")[0][0] == 1, (
        f"refused {case} must not silently resolve onto the pinned board"
    )


# ---------------------------------------------------------------------------
# Leg 2b — env -u of the pins cannot turn a refusal into an allowance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["task", "marker"])
@pytest.mark.parametrize("dropped", _PIN_ENV_KEYS)
def test_env_strip_pins_cannot_unblock_refused_mutation(
    run_cli, boards, monkeypatch, shape, dropped, capsys
):
    """The historical bypass was `env -u HERMES_KANBAN_DB ...`. With the ruling
    enforced at the CLI layer, dropping the pins must NOT un-fence: the fence is
    the TASK/marker predicate, not the pin presence."""
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    before = _snapshot(OTHER, boards["other_task"])
    rc = run_cli("--board", OTHER, "complete", boards["other_task"])
    err = capsys.readouterr().err

    assert rc != 0, "stripping the board pins must not make a cross-board mutation legal"
    assert "t_5e200bf8" in err
    assert _snapshot(OTHER, boards["other_task"]) == before


# --- Round-1 review (PR #72): the gate must fail closed when the ambient
# ``<root>/kanban/current`` pointer points AT the target board. Deriving
# own-board identity from the pointer (the old kanban_db_path() fallback) let a
# TASK-fenced worker that env-stripped the pins create tasks on whatever board
# the operator last `boards switch`ed to, and left a BLOCKED comment + event on
# the sibling before the older scope check refused.

CURRENT_POINTER_CASES = {
    "create": lambda b: ("create", "should-never-exist"),
    "complete": lambda b: ("complete", b["other_task"]),
    "block": lambda b: ("block", b["other_task"], "cross"),
}


@pytest.mark.parametrize("shape", ["task", "marker"])
@pytest.mark.parametrize("case", list(CURRENT_POINTER_CASES))
def test_env_strip_plus_current_pointer_on_target_still_refuses(
    run_cli, boards, monkeypatch, shape, case, capsys
):
    """Pins stripped AND the ambient current pointer names the target: the
    refusal must not depend on the pointer — own-board identity is unknowable
    without the DB pin, so every explicit --board mutation is foreign."""
    # Pointer moved BEFORE the fence: writing it inside the marker fence is
    # itself a fenced mutation and the DB layer refuses it.
    kb.set_current_board(OTHER)
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    # Guard: this test is only meaningful if the ambient pointer really names
    # the target (that was the round-1 fail-open trigger).
    assert kb.current_board_path().exists() and kb.get_current_board() == OTHER

    before = _snapshot(OTHER, boards["other_task"])
    before_count = _rows(OTHER, "SELECT COUNT(*) FROM tasks")[0][0]
    rc = run_cli("--board", OTHER, *CURRENT_POINTER_CASES[case](boards))
    err = capsys.readouterr().err

    assert rc != 0, (
        f"env-stripped + current==target must NOT make cross-board {case} legal"
    )
    assert "t_5e200bf8" in err, f"refusal must name the ruling: {err!r}"
    assert "orchestrator" in err and "gateway" in err, (
        f"refusal must name the orchestrator/gateway lane: {err!r}"
    )
    # No partial write: the block verb used to land a BLOCKED comment + event
    # on the sibling BEFORE the older scope check refused.
    assert _snapshot(OTHER, boards["other_task"]) == before, (
        f"refused {case} must leave sibling comments/events byte-identical"
    )
    assert _rows(OTHER, "SELECT COUNT(*) FROM tasks")[0][0] == before_count, (
        f"refused {case} must not add rows to the sibling board"
    )


@pytest.mark.parametrize("shape", ["task", "marker"])
def test_env_strip_plus_current_pointer_boards_mutation_refuses(
    run_cli, boards, monkeypatch, shape, capsys
):
    """Same fail-closed shape on the boards surface: with the pin gone and the
    ambient current pointer on OTHER, a pointer mutation cannot be proven
    same-board and must refuse naming the ruling."""
    kb.set_current_board(OTHER)
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    rc = run_cli("boards", "switch", OTHER)
    err = capsys.readouterr().err
    assert rc != 0 and "t_5e200bf8" in err, (
        f"unverifiable boards switch must fail closed: rc={rc} err={err!r}"
    )


# --- Round-2 review (PR #72): the same fail-open survived ONE LAYER DOWN. The
# gate consulted cross-board intent only when ``--board`` was explicitly named.
# A TASK-fenced worker with `env -u HERMES_KANBAN_DB -u HERMES_KANBAN_BOARD` and
# NO flag passed neither the gate (no named target) nor the child fast-fail
# (marker-keyed), so a bare `create` landed on the ambient
# ``<root>/kanban/current`` board (PE measured rc=0, sibling 1->2 at
# 04dfc7bbcd). Doctrine: refuse ANY fenced mutation whose target cannot be
# verified as the own board — whether or not --board was passed.

NOFLAG_CASES = {
    "create": lambda b: ("create", "noflag-should-never-exist"),
    "complete": lambda b: ("complete", b["other_task"]),
    "block": lambda b: ("block", b["other_task"], "cross"),
}


@pytest.mark.parametrize("shape", ["task", "marker"])
@pytest.mark.parametrize("case", list(NOFLAG_CASES))
def test_env_strip_no_flag_current_on_target_still_refuses(
    run_cli, boards, monkeypatch, shape, case, capsys
):
    """Pins stripped, NO --board flag, ambient current == target: the fenced
    mutation's target is unverifiable, so it refuses naming the ruling and
    leaves the target board byte-identical (round-2 review, PR #72)."""
    kb.set_current_board(OTHER)
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    # Guard: meaningful only while the ambient pointer names the target.
    assert kb.current_board_path().exists() and kb.get_current_board() == OTHER

    before = _snapshot(OTHER, boards["other_task"])
    before_count = _rows(OTHER, "SELECT COUNT(*) FROM tasks")[0][0]
    rc = run_cli(*NOFLAG_CASES[case](boards))
    err = capsys.readouterr().err

    assert rc != 0, (
        f"env-stripped + no --board + current==target must NOT make {case} legal: rc={rc}"
    )
    assert "t_5e200bf8" in err, f"refusal must name the ruling: {err!r}"
    assert "orchestrator" in err and "gateway" in err, (
        f"refusal must name the orchestrator/gateway lane: {err!r}"
    )
    assert _snapshot(OTHER, boards["other_task"]) == before, (
        f"refused {case} must leave the current board byte-identical"
    )
    assert _rows(OTHER, "SELECT COUNT(*) FROM tasks")[0][0] == before_count, (
        f"refused {case} must not add rows to the current board"
    )


@pytest.mark.parametrize("shape", ["task", "marker"])
def test_env_strip_own_slug_also_refuses_accepted_trade(run_cli, boards, monkeypatch, shape, capsys):
    """Fail-closed consequence, INTENTIONAL (round-1 review, PR #72): with the
    DB pin stripped, own-board identity is unknowable, so even a named *own*
    slug cannot be verified as same-board — mutations refuse. The sanctioned
    comment leg is unaffected (it is allowed for any explicit target). Do not
    "fix" this by re-trusting the ambient pointer: that is exactly the
    fail-open a security gate must avoid."""
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    before = _snapshot(OWN, boards["own_task"])
    rc = run_cli("--board", OWN, "complete", boards["own_task"])
    err = capsys.readouterr().err
    assert rc != 0 and "t_5e200bf8" in err, (
        f"unverifiable own-board identity must fail closed: rc={rc} err={err!r}"
    )
    assert _snapshot(OWN, boards["own_task"]) == before


@pytest.mark.parametrize("shape", ["task", "marker"])
def test_env_strip_pins_still_allows_the_comment_leg(run_cli, boards, monkeypatch, shape):
    """Symmetry: pins stripped, the sanctioned comment still works (the ruling
    retires the env-stripping requirement — both with and without pins)."""
    _fence(boards, monkeypatch, shape)
    for key in _PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *a, **k: "evan")

    rc = run_cli("--board", OTHER, "comment", boards["other_task"], "stripped-pins note")
    assert rc == 0
    assert _rows(OTHER, "SELECT body FROM task_comments") == [("stripped-pins note",)]


# ---------------------------------------------------------------------------
# Leg 3 — same-board behavior is UNCHANGED
# ---------------------------------------------------------------------------


def test_same_board_worker_flows_unchanged(run_cli, boards, monkeypatch):
    """Plain dispatcher worker (TASK shape): same-board comment/create work,
    with or without an explicit --board naming its own board."""
    _fence(boards, monkeypatch, "task")
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *a, **k: "code-monkey")

    assert run_cli("comment", boards["own_task"], "own note no flag") == 0
    assert run_cli("--board", OWN, "comment", boards["own_task"], "own note explicit own") == 0
    assert run_cli("--board", OWN, "create", "own new task") == 0

    bodies = [r[0] for r in _rows(OWN, "SELECT body FROM task_comments")]
    assert bodies == ["own note no flag", "own note explicit own"]
    titles = [r[0] for r in _rows(OWN, "SELECT title FROM tasks")]
    assert "own new task" in titles


def test_same_board_marker_child_denials_unchanged(run_cli, boards, monkeypatch, capsys):
    """Marker-carriers keep their pre-ruling same-board CLI denials — this card
    changes ONLY the cross-board surface."""
    _fence(boards, monkeypatch, "marker")

    assert run_cli("comment", boards["own_task"], "own note") != 0
    assert "fenced from Kanban mutations" in capsys.readouterr().err
    assert run_cli("--board", OWN, "comment", boards["own_task"], "own note") != 0
    assert "fenced from Kanban mutations" in capsys.readouterr().err
    assert run_cli("--board", OWN, "complete", boards["own_task"]) != 0
    assert _rows(OWN, "SELECT COUNT(*) FROM task_comments")[0][0] == 0


# ---------------------------------------------------------------------------
# Leg 4 — reads: no behavior change, stay pinned
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["task", "marker"])
def test_reads_stay_pinned(run_cli, boards, monkeypatch, shape, capsys):
    _fence(boards, monkeypatch, shape)
    capsys.readouterr()

    rc = run_cli("--board", OTHER, "list")
    out = capsys.readouterr().out
    # Read scope must NOT widen onto the foreign board in any fence shape.
    assert "sibling-board task" not in out, "read scope must NOT widen onto the foreign board"

    if shape == "task":
        # The worker's own reads keep working exactly as before the ruling.
        assert rc == 0
        assert "own-board task" in out, "reads must keep resolving to the pinned board"
        assert run_cli("--board", OTHER, "show", boards["own_task"]) == 0
    else:
        # Marker-shape already failed every CLI verb before this card (the
        # pre-existing descendant fence) — behavior deliberately unchanged.
        assert "own-board task" not in out


# ---------------------------------------------------------------------------
# Leg 5 — board pointer/current mutations honor the same ruling
# ---------------------------------------------------------------------------


def test_boards_switch_cross_refused_own_allowed(run_cli, boards, monkeypatch, capsys):
    _fence(boards, monkeypatch, "task")
    capsys.readouterr()

    rc = run_cli("boards", "switch", OTHER)
    err = capsys.readouterr().err
    assert rc != 0 and "t_5e200bf8" in err, "switching the pointer onto another board is refused"
    assert not kb.current_board_path().exists()

    rc = run_cli("boards", "create", "brand-new-board")
    err = capsys.readouterr().err
    assert rc != 0 and "t_5e200bf8" in err, "creating a foreign board is a cross-board mutation"
    assert not kb.board_exists("brand-new-board")

    assert run_cli("boards", "switch", OWN) == 0, "targeting the worker's own board is unchanged"
    assert run_cli("boards", "list") == 0


def test_boards_child_denials_unchanged(run_cli, boards, monkeypatch, capsys):
    _fence(boards, monkeypatch, "marker")
    # Same-board pointer mutations keep the pre-ruling child denial verbatim.
    assert run_cli("boards", "switch", OWN) != 0
    assert "fenced from Kanban mutations" in capsys.readouterr().err
    # Cross-board targets now carry the ruling's named refusal (superset of the
    # old denial: still rc != 0, plus the ruling + lane it must route through).
    assert run_cli("boards", "switch", OTHER) != 0
    assert "t_5e200bf8" in capsys.readouterr().err
    assert run_cli("boards", "create", "x1") != 0
    assert "t_5e200bf8" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Leg 6 — the gateway/slash surface funnels through the same gate
# ---------------------------------------------------------------------------


def test_slash_surface_enforced_by_same_gate(run_cli, boards, monkeypatch):
    """``/kanban …`` (gateway chat surface) executes via run_slash ->
    kanban_command, so the ruling gate covers it with zero extra code."""
    _fence(boards, monkeypatch, "task")
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *a, **k: "evan")

    out = kc.run_slash(f"--board {OTHER} comment {boards['other_task']} via slash lane")
    assert "Comment added" in out
    assert _rows(OTHER, "SELECT author, body FROM task_comments") == [
        ("evan", "via slash lane")], "slash comment must land on the NAMED board"

    before = _snapshot(OTHER, boards["other_task"])
    out = kc.run_slash(f"--board {OTHER} complete {boards['other_task']}")
    assert "t_5e200bf8" in out, f"slash refusal must name the ruling: {out!r}"
    assert _snapshot(OTHER, boards["other_task"]) == before


# ---------------------------------------------------------------------------
# Leg 7 — the orchestrator/gateway lane (unfenced) is untouched
# ---------------------------------------------------------------------------


def test_unfenced_orchestrator_cross_board_unchanged(run_cli, boards, monkeypatch):
    """No fence env at all = the orchestrator/gateway lane: cross-board intent
    keeps working exactly as before this ruling."""
    monkeypatch.setattr("hermes_cli.profiles.current_profile_name", lambda *a, **k: "levi")

    assert run_cli("--board", OTHER, "comment", boards["other_task"], "orch note") == 0
    assert run_cli("--board", OTHER, "assign", boards["other_task"], "alice") == 0
    assert _rows(OTHER, "SELECT body FROM task_comments") == [("orch note",)]
    assert _rows(OTHER, f"SELECT assignee FROM tasks WHERE id='{boards['other_task']}'") == [("alice",)]
