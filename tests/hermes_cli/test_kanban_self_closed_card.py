"""A card blocked by its own worker stays resolvable by that worker's session.

Incident t_6a1b47ea (hermes-agent board, 2026-12-05): attempt 2's
``kanban_block`` ended its own run; the worker then flipped its verdict to
KEEP and every exit refused — ``kanban_complete`` answered with the PREVIOUS
attempt's crash receipt (``current_run_id`` was NULL, so the CAS matched
nothing and the tool echoed ``last_failure_error``), review has no ``blocked``
exit, and a second ``block_task`` could not amend the reason it had just
written. The fully-decided card was forced to stay parked as
blocked-needs-human — the exact open state the verdict doctrine prevents.
"""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _self_blocked(conn, tid: str, reason: str = "FIX-hold pending evidence") -> int:
    """claim -> block (which ends the run) -> sentinel clears the gate floor."""
    assert kb.claim_task(conn, tid) is not None
    run_id = kb._current_run_id(conn, tid)
    assert kb.block_task(conn, tid, reason=reason, kind="needs_input",
                         expected_run_id=run_id) is True
    kb.add_comment(conn, tid, "worker", "Verdict recorded on-card.\ndeliverable: none")
    return run_id


def _payload(event) -> dict:
    return json.loads(event.payload) if isinstance(event.payload, str) else event.payload


def test_owning_run_completes_its_self_blocked_card(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="verdict card", assignee="ops")
        run_id = _self_blocked(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"

        assert kb.complete_task(conn, tid, summary="KEEP: verdict filed on-card",
                                metadata={"verdict": "KEEP"},
                                expected_run_id=run_id) is True

        after = kb.get_task(conn, tid)
        assert after.status == "done"
        assert after.current_run_id is None
        runs = kb.list_runs(conn, tid)
        # The blocked run survives as history; the handoff rides a synthesized
        # completed run (same mechanism the never-claimed CLI completion uses).
        assert [r.outcome for r in runs] == ["blocked", "completed"]
        assert runs[-1].summary == "KEEP: verdict filed on-card"
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert kinds.count("blocked") == 1
        assert kinds.count("completed") == 1


def test_successor_run_owns_the_card_not_the_blocked_worker(kanban_home):
    """The own-block authority dies the moment a human unblocks and anyone
    re-claims: the stale run id must never close the card from behind."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="redispatched", assignee="ops")
        blocked_run = _self_blocked(conn, tid)
        assert kb.unblock_task(conn, tid) is True
        assert kb.claim_task(conn, tid) is not None
        new_run = kb._current_run_id(conn, tid)
        assert new_run is not None and new_run != blocked_run

        assert kb.complete_task(conn, tid, summary="stale hand",
                                expected_run_id=blocked_run) is False
        assert kb.get_task(conn, tid).status == "running"
        assert kb.complete_task(conn, tid, summary="fresh close",
                                expected_run_id=new_run) is True
        assert kb.get_task(conn, tid).status == "done"


def test_breaker_park_still_refuses_the_dead_run(kanban_home):
    """A crash-parked card is NOT an own-block: outcome must be ``blocked``
    (the worker's own verb), so the failure breaker's park stays a human door
    (the invariant test_kanban_block_classify pins for #117363)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="breaker park", assignee="ops")
        assert kb.claim_task(conn, tid) is not None
        run_id = kb._current_run_id(conn, tid)
        kb.add_comment(conn, tid, "worker", "deliverable: none")
        with kb.write_txn(conn):
            kb._end_run(conn, tid, outcome="crashed", error="pid 9001 exited 130")
            conn.execute(
                "UPDATE tasks SET status = 'blocked', worker_pid = NULL, "
                "claim_lock = NULL, claim_expires = NULL WHERE id = ?", (tid,))

        assert kb.complete_task(conn, tid, summary="zombie claims done",
                                expected_run_id=run_id) is False
        assert kb.get_task(conn, tid).status == "blocked"
        # ...and it cannot amend the breaker's park either (kind-less classify
        # with an expected run id was, and stays, refused).
        assert kb.block_task(conn, tid, reason="not mine anymore",
                             expected_run_id=run_id) is False


def test_owning_run_amends_its_block_reason(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="amend me", assignee="ops")
        run_id = _self_blocked(conn, tid, reason="FIX-hold")
        before = kb.get_task(conn, tid)

        assert kb.block_task(conn, tid, reason="KEEP; parked only for lack of an exit",
                             expected_run_id=run_id) is True

        after = kb.get_task(conn, tid)
        assert after.status == "blocked"
        assert after.block_kind == before.block_kind == "needs_input"
        assert after.block_recurrences == before.block_recurrences
        events = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
        assert len(events) == 2
        payload = _payload(events[-1])
        assert payload["amended"] is True
        assert payload["kind"] == "needs_input"
        assert payload["reason"] == "KEEP; parked only for lack of an exit"


def test_amend_requires_own_run_and_a_reason(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no free amendments", assignee="ops")
        run_id = _self_blocked(conn, tid)

        assert kb.block_task(conn, tid, reason="no run proof") is False
        assert kb.block_task(conn, tid, reason="wrong run",
                             expected_run_id=run_id + 999) is False
        assert kb.block_task(conn, tid, reason=None, expected_run_id=run_id) is False
        assert kb.block_task(conn, tid, reason="retyped", kind="capability",
                             expected_run_id=run_id) is False
        assert kb.block_task(conn, tid, reason="same kind accepted", kind="needs_input",
                             expected_run_id=run_id) is True
        assert kb.get_task(conn, tid).block_kind == "needs_input"
        events = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
        assert len(events) == 2  # original + one amendment
        assert _payload(events[-1])["reason"] == "same kind accepted"
