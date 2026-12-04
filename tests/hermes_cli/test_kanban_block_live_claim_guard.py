"""Invariant: ``block_task``/``schedule_task`` never close a live worker's run
for a caller that neither owns the run nor asked for an operator override, and
every accepted park carries an authorship stamp (§3(a), t_a6219277 design freeze).

The 2026-12-04 cluster proved the hole: ``block_task`` authorised by task
status alone, so any claim-less caller — the CLI is one (kernel path map H3),
a stale worker is another — could park a ``running`` card, close the live
worker's run row with a healthy-class ``blocked`` outcome, and blind every
``running``-only detection lane. The fence mirrors ``complete_task``'s
``LiveClaimError`` guard: a ``running`` task under a live claim needs
``expected_run_id`` or ``force=True``. Accepted payloads stamp
``owner_run_id`` + ``ownership`` (matched|mismatched|none) so a later orphan
detector can tell an author's park from an override without text forensics.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _claimed_running_task(conn, *, live_worker: bool = True) -> tuple[str, int]:
    tid = kb.create_task(conn, title="live", assignee="coder")
    kb.add_comment(conn, tid, "fixture", "deliverable: none")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    if live_worker:
        # This process stands in for the spawned worker: alive, fingerprinted.
        kbd._set_worker_pid(conn, tid, os.getpid())
    return tid, kb._current_run_id(conn, tid)


def _payloads(conn, tid: str, kind: str) -> list[dict]:
    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind))]


# --- the fence: block_task -------------------------------------------------

def test_claimless_block_refuses_live_run_until_forced(conn):
    tid, run_id = _claimed_running_task(conn)

    with pytest.raises(kb.BlockLiveClaimError):
        kb.block_task(conn, tid, reason="someone else says stuck", kind="needs_input")

    # Nothing moved: the worker's run is still open and it can still park itself.
    run = conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["ended_at"] is None
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"] == "running"
    assert kb.block_task(conn, tid, reason="need input", kind="needs_input",
                         expected_run_id=run_id) is True

    # Explicit operator override still parks a live run.
    tid2, run2 = _claimed_running_task(conn)
    assert kb.block_task(conn, tid2, reason="operator override", force=True) is True
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid2,)).fetchone()["status"] == "blocked"
    run = conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run2,)).fetchone()
    assert run["ended_at"] is not None


def test_block_fence_error_is_a_live_claim_error(conn):
    """Callers that catch ``LiveClaimError`` (the CLI's complete-arm handler)
    catch this fence too, with a block-accurate message."""
    tid, _ = _claimed_running_task(conn)
    with pytest.raises(kb.LiveClaimError) as exc:
        kb.block_task(conn, tid, reason="steal")
    assert "live worker claim" in str(exc.value)
    assert "expected_run_id" in str(exc.value) and "force=True" in str(exc.value)


def test_claimless_block_of_claim_without_live_worker_unchanged(conn):
    """A claim whose worker never spawned (or is gone) protects no live run:
    the library / CLI flow that claims and then blocks keeps working."""
    tid, run_id = _claimed_running_task(conn, live_worker=False)
    assert kb.block_task(conn, tid, reason="stuck", kind="needs_input") is True
    run = conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["ended_at"] is not None


def test_unowned_run_id_still_fails_the_cas(conn):
    """A stale worker naming a run that is no longer current cannot park the
    card even under the fence's radar — the run-guard CAS stands unchanged."""
    tid, run_id = _claimed_running_task(conn)
    assert kb.block_task(conn, tid, reason="stale worker", expected_run_id=run_id + 999) is False
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"] == "running"


# --- the fence: schedule_task ----------------------------------------------

def test_claimless_schedule_refuses_live_run_until_forced(conn):
    tid, run_id = _claimed_running_task(conn)

    with pytest.raises(kb.BlockLiveClaimError):
        kb.schedule_task(conn, tid, reason="someone else parks it")

    run = conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["ended_at"] is None
    assert kb.schedule_task(conn, tid, reason="own park", expected_run_id=run_id) is True

    tid2, _ = _claimed_running_task(conn)
    assert kb.schedule_task(conn, tid2, reason="operator park", force=True) is True
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid2,)).fetchone()["status"] == "scheduled"


def test_claimless_schedule_of_claim_without_live_worker_unchanged(conn):
    tid, _ = _claimed_running_task(conn, live_worker=False)
    assert kb.schedule_task(conn, tid, reason="park") is True


# --- the authorship stamp ---------------------------------------------------

def test_matched_owner_stamp_on_worker_block(conn):
    tid, run_id = _claimed_running_task(conn)
    assert kb.block_task(conn, tid, reason="need input", kind="needs_input",
                         expected_run_id=run_id) is True
    payload = _payloads(conn, tid, "blocked")[-1]
    assert payload["owner_run_id"] == run_id
    assert payload["ownership"] == "matched"


def test_none_stamp_for_operator_override_and_claimless_park(conn):
    # force over a live claim: operator, no claimed run.
    tid, _ = _claimed_running_task(conn)
    assert kb.block_task(conn, tid, reason="ops override", force=True) is True
    payload = _payloads(conn, tid, "blocked")[-1]
    assert payload["owner_run_id"] is None
    assert payload["ownership"] == "none"

    # claim-less park of a dead-claim card: honest today, still unattributed.
    tid2, _ = _claimed_running_task(conn, live_worker=False)
    assert kb.schedule_task(conn, tid2, reason="park") is True
    payload = _payloads(conn, tid2, "scheduled")[-1]
    assert payload["owner_run_id"] is None
    assert payload["ownership"] == "none"


def test_mismatched_stamp_when_force_names_a_foreign_run(conn):
    """An override that names a run which is not the card's current run is
    accepted (operator intent wins) but stamped ``mismatched`` — exactly the
    provenance the orphan-detector v2 predicate needs."""
    tid, run_id = _claimed_running_task(conn)
    assert kb.block_task(conn, tid, reason="ops", force=True, expected_run_id=run_id + 999) is True
    payload = _payloads(conn, tid, "blocked")[-1]
    assert payload["owner_run_id"] == run_id + 999
    assert payload["ownership"] == "mismatched"
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"] == "blocked"


def test_matched_stamp_on_schedule_and_block_survives_rekind(conn):
    """The stamp rides the payload through the dependency re-kind rewrite
    (the payload dict is mutated after routing, not rebuilt)."""
    tid, run_id = _claimed_running_task(conn)
    assert kb.block_task(conn, tid, reason="waiting on nothing", kind="dependency",
                         expected_run_id=run_id) is True
    payload = _payloads(conn, tid, "blocked")[-1]
    assert payload["kind"] == "needs_input"      # re-kinded (no open parent)
    assert payload["ownership"] == "matched"
    assert payload["owner_run_id"] == run_id
