"""Claim gate: time-delay parking and stale-claim reclaim (split of
tests/hermes_cli/test_kanban_db.py, t_cf477acc)."""

from __future__ import annotations

import time


from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


# ---------------------------------------------------------------------------
# Atomic claim (CAS)
# ---------------------------------------------------------------------------



def test_schedule_task_parks_time_delay_without_dispatching(kanban_home):
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="delayed recheck", assignee="ops")
        assert kb.schedule_task(conn, t, reason="run next week") is True
        task = kb.get_task(conn, t)
        assert task.status == "scheduled"
        assert kb.claim_task(conn, t) is None

        events = kb.list_events(conn, t)
        assert any(e.kind == "scheduled" and e.payload == {"reason": "run next week"} for e in events)


def test_stale_claim_reclaim_event_records_diagnostic_payload(
    kanban_home, monkeypatch,
):
    """``reclaimed`` events should carry claim_expires, last_heartbeat_at,
    and worker_pid so operators can diagnose why a claim went stale
    (#23025: previous payload only had ``stale_lock`` which gives no
    timing context)."""
    import json
    import hermes_cli.kanban_db as _kb

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="a")
        host = _kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, t, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, t, 12345)
        old_expires = int(time.time()) - 3600
        hb_at = int(time.time()) - 1800
        conn.execute(
            "UPDATE tasks SET claim_expires = ?, last_heartbeat_at = ? "
            "WHERE id = ?",
            (old_expires, hb_at, t),
        )

        monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
        kb.release_stale_claims(conn, signal_fn=lambda _p, _s: None)
        row = conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'reclaimed'",
            (t,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload"])
        assert payload["claim_expires"] == old_expires
        assert payload["last_heartbeat_at"] == hb_at
        assert payload["worker_pid"] == 12345
        assert payload["host_local"] is True


def test_stale_claim_reclaim_without_spawn_counts_toward_breaker(kanban_home):
    """A claim that expires without a worker ever spawning is a non-success
    attempt (#111306): each automatic reclaim advances ``consecutive_failures``
    and the breaker trips at ``failure_limit`` instead of the card spinning
    claim -> reclaim -> claim forever."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="never spawned", assignee="a")
        host = kb._claimer_id().split(":", 1)[0]
        for expected in (1, 2):
            kb.claim_task(conn, t, claimer=f"{host}:worker")
            # No _set_worker_pid: the claimer never spawned a worker.
            conn.execute(
                "UPDATE tasks SET claim_expires = ? WHERE id = ?",
                (int(time.time()) - 3600, t),
            )
            assert kb.release_stale_claims(
                conn, signal_fn=lambda _p, _s: None, failure_limit=2,
            ) == 1
            row = conn.execute(
                "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (t,),
            ).fetchone()
            assert row["consecutive_failures"] == expected
        assert row["status"] == "blocked"
        kinds = [e.kind for e in kb.list_events(conn, t)]
        assert kinds[-2:] == ["reclaimed", "gave_up"]


def test_stale_claim_extend_live_worker_does_not_count_failure(
    kanban_home, monkeypatch,
):
    """The live-worker extend path must NOT increment ``consecutive_failures``
    (#111306): extending a still-alive worker's claim is not a failure."""
    import hermes_cli.kanban_db as _kb

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="live worker", assignee="a")
        host = _kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, t, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, t, 12345)
        old_expires = int(time.time()) - 3600
        conn.execute(
            "UPDATE tasks SET claim_expires = ? WHERE id = ?",
            (old_expires, t),
        )
        monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: True)
        # Nothing reclaimed — the live claim is extended instead.
        assert kb.release_stale_claims(conn, signal_fn=lambda _p, _s: None) == 0
        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?",
            (t,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["consecutive_failures"] == 0
