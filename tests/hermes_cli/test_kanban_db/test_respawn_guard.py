"""Rate-limit requeue, terminal-provider blocking, respawn guard deferral,
infrastructure-spawn refusal (split of tests/hermes_cli/test_kanban_db.py,
t_cf477acc)."""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


# ---------------------------------------------------------------------------
# Rate-limit requeue: a worker that bails on a provider quota wall must be
# released back to ``ready`` WITHOUT counting a failure, so a long (e.g.
# 5-hour) quota window can't trip the circuit breaker and permanently block
# the card. The respawn guard then defers it on a cooldown until quota
# returns. Regression coverage for the kanban-rate-limit-failure report.
# ---------------------------------------------------------------------------


def _exited_status(code: int) -> int:
    """Raw wait-status for a WIFEXITED child with the given exit code."""
    return code << 8


def test_rate_limit_exit_requeues_without_counting_failure(
    kanban_home, monkeypatch,
):
    """A rate-limit sentinel exit releases the task to ``ready`` and leaves
    ``consecutive_failures`` untouched — the breaker must never trip on a
    transient throttle, even across many quota-wall hits."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as _kbd

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="rl", assignee="a")

        # Simulate FAR more quota-wall hits than DEFAULT_FAILURE_LIMIT (2).
        # If any of these counted as a failure the task would be blocked.
        for i in range(6):
            pid = 70000 + i
            # Claim to open a real run (so detect_crashed_workers can close
            # it with a rate_limited outcome), then point the claim at this
            # host + a dead pid so the crash path acts on it.
            kb.claim_task(conn, tid, claimer=f"{host}:w{i}")
            conn.execute(
                "UPDATE tasks SET worker_pid=?, consecutive_failures=? "
                "WHERE id=?",
                (pid, 0, tid),
            )
            conn.commit()
            _kbd._record_worker_exit(
                pid, _exited_status(_kb.KANBAN_RATE_LIMIT_EXIT_CODE)
            )

            crashed = kbd.detect_crashed_workers(conn)
            # Rate-limited requeues are NOT crashes.
            assert tid not in crashed
            rl = getattr(_kbd.detect_crashed_workers, "_last_rate_limited", [])
            assert tid in rl

            task = kb.get_task(conn, tid)
            assert task.status == "ready", (
                f"hit {i}: should requeue ready, got {task.status}"
            )
            assert task.consecutive_failures == 0, (
                f"hit {i}: rate-limit must not count a failure, "
                f"got {task.consecutive_failures}"
            )

        # Last failure error stamped so the respawn guard recognizes the
        # quota wall.
        assert task.last_failure_error and "rate-limited" in task.last_failure_error

        # A ``rate_limited`` run outcome was recorded (not ``crashed``).
        outcomes = [
            r["outcome"] for r in conn.execute(
                "SELECT outcome FROM task_runs WHERE task_id=?", (tid,),
            ).fetchall()
        ]
        assert "rate_limited" in outcomes
        assert "crashed" not in outcomes


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_terminal_provider_exit_blocks_after_one_attempt_in_either_lane(kanban_home, monkeypatch, lane):
    """A worker that exits ``KANBAN_TERMINAL_PROVIDER_EXIT_CODE`` (credential revoked, model
    gone) parks the card ``blocked`` on the FIRST death — well below ``failure_limit`` and the
    per-task ``max_retries`` — with the provider error as the reason, sticky against
    ``recompute_ready``. Same booking for the implementation and the review lane (#114587)."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as _kbd

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="terminal", assignee="a", max_retries=5)
        claimed = kb.claim_task(conn, tid, claimer=f"{host}:w0")
        if lane == "review":
            kb.add_comment(conn, tid, "worker", "deliverable: none")  # crash-lane fixture ships nothing
            assert kb.request_review(conn, tid, summary="done", reviewer="r",
                                     expected_run_id=claimed.current_run_id)
            assert kb.claim_review_task(conn, tid, claimer=f"{host}:r0") is not None
        pid = 71000
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        conn.commit()
        _kbd._record_worker_exit(pid, _exited_status(_kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE))

        crashed = kbd.detect_crashed_workers(conn)
        assert tid in crashed
        assert tid in getattr(_kbd.detect_crashed_workers, "_last_auto_blocked", [])

        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 1  # one spawn, not failure_limit / max_retries of them
        assert "terminal provider error" in (task.last_failure_error or "")
        gave_up = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,),
        ).fetchone()
        assert json.loads(gave_up["payload"])["terminal_provider"] is True

        # Sticky: the breaker did not reach its counter limit, yet the card must stay parked
        # until an operator fixes the provider and unblocks it.
        kb.recompute_ready(conn)
        assert kb.get_task(conn, tid).status == "blocked"


def test_respawn_guard_defers_rate_limited_within_cooldown(
    kanban_home, monkeypatch,
):
    """Within the cooldown after a rate-limit requeue, the guard defers the
    respawn; after the cooldown it allows a probe — and crucially does NOT
    fall into ``blocker_auth`` (which would defer forever)."""
    import hermes_cli.kanban_db as _kb

    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl-guard", assignee="a")
        # Seed a rate_limited run that just ended + the stamped error.
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', "
            "ended_at=? WHERE id=?",
            (now, run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            ("pid 1 exited rate-limited (quota wall) — requeued", tid),
        )
        conn.commit()

        # Inside cooldown → defer with the rate-limit-specific reason.
        monkeypatch.setattr(_kb.time, "time", lambda: now + 100)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"

        # Past cooldown → allowed (None), NOT trapped by blocker_auth even
        # though last_failure_error contains "rate-limited".
        monkeypatch.setattr(_kb.time, "time", lambda: now + 400)
        assert kbd.check_respawn_guard(conn, tid) is None


@pytest.mark.parametrize(
    "error_text, expected",
    [
        # Worker progress prose talking about *writing*, not an auth failure
        # (#117009): must NOT trip the guard.
        ("Workstream C items C-3 and C-4: author t  (90.59s)", None),
        ("docs authored by the previous cycle", None),
        ("relying on an authoritative source", None),
        # Genuine auth failures must still trip the guard, one row per
        # curated stem family (bare, -ate, -ize, -ise).
        ("401 auth failed", "blocker_auth"),
        ("authentication error from provider", "blocker_auth"),
        ("still authorizing the request", "blocker_auth"),
        ("still authorising the request", "blocker_auth"),
    ],
)
def test_respawn_guard_blocker_auth_curated_not_open_stem(
    kanban_home, monkeypatch, error_text, expected,
):
    """``_RESPAWN_BLOCKER_RE`` used to use an open ``auth\\w*`` stem that matched
    ordinary English words like "author"/"authored"/"authoring"/"authoritative"
    in worker progress prose, parking a healthy ``ready`` card forever (#117009).
    The auth family must be a curated set of real auth-failure tokens."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="prose", assignee="a")
        conn.execute(
            "UPDATE tasks SET last_failure_error=? WHERE id=?",
            (error_text, tid),
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, tid) == expected


def test_respawn_guard_ignores_auth_words_in_crashed_worker_output(kanban_home):
    """A plain crash's captured stdout is context, not a diagnosis.

    ``_classify_dead_worker`` appends the worker's last output to the persisted
    failure text.  A benign command such as ``claude auth status`` must not turn
    an unrelated crash into a permanent auth guard on the next dispatch.
    """
    with kbc.connect() as conn:
        crashed_id = kb.create_task(conn, title="crashed", assignee="a")
        kb.claim_task(conn, crashed_id)
        crashed_run_id = kb.get_task(conn, crashed_id).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='crashed', status='failed', ended_at=? "
            "WHERE id=?",
            (5_000_000, crashed_run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            (
                "pid 1 killed by signal 9. Worker's last output: "
                "'env -u ANTHROPIC_API_KEY claude auth status --text'",
                crashed_id,
            ),
        )

        spawn_failed_id = kb.create_task(conn, title="spawn failed", assignee="a")
        kb.claim_task(conn, spawn_failed_id)
        spawn_run_id = kb.get_task(conn, spawn_failed_id).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='spawn_failed', status='failed', ended_at=? "
            "WHERE id=?",
            (5_000_000, spawn_run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            ("provider authentication failed", spawn_failed_id),
        )
        conn.commit()

        assert kbd.check_respawn_guard(conn, crashed_id) is None
        assert kbd.check_respawn_guard(conn, spawn_failed_id) == "blocker_auth"


def test_infrastructure_spawn_refusal_never_charges_the_card(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    """The host refusing to place a worker (managed gateway, user bus gone —
    #114720) is not a card failure: through the REAL spawn boundary and the
    real dispatcher accounting, ``consecutive_failures`` stays put, the breaker
    never parks the card as a bare ``blocked``, the run is tagged
    ``infrastructure`` and the guard spaces the retries. A control spawn
    failure on the same card still counts."""
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway")
    monkeypatch.setattr(process_registry, "_systemd_run_user_scope_available", lambda: False)
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")

    def spawn_via_real_boundary(task, workspace, board=None):
        kbd._restart_safe_worker_argv(task, ["hermes", "chat"])  # raises: real probe verdict, real _degrade()
        raise AssertionError("unreachable")

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bus is down", assignee="a")
        for _ in range(3):
            res = kbd.dispatch_once(conn, spawn_fn=spawn_via_real_boundary, failure_limit=2)
            assert res.auto_blocked == []
        row = conn.execute(
            "SELECT status, block_kind, consecutive_failures, last_failure_error FROM tasks WHERE id = ?", (tid,),
        ).fetchone()
        assert (row["status"], row["block_kind"], row["consecutive_failures"]) == ("ready", None, 0)
        assert "enable-linger" in row["last_failure_error"]
        runs = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE task_id = ? ORDER BY id", (tid,),
        ).fetchall()
        assert [r["outcome"] for r in runs] == ["spawn_failed"] * 3
        assert all(json.loads(r["metadata"])["infrastructure"] is True for r in runs)

        monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
        assert kbd.check_respawn_guard(conn, tid) == "infrastructure_cooldown"

        # Control: an ordinary spawn failure on the same card still spends budget.
        monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")

        def spawn_broken(task, workspace, board=None):
            raise RuntimeError("profile launcher exploded")

        kbd.dispatch_once(conn, spawn_fn=spawn_broken, failure_limit=2)
        assert conn.execute(
            "SELECT consecutive_failures FROM tasks WHERE id = ?", (tid,),
        ).fetchone()[0] == 1
