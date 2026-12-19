"""Episode-2 wedge class (card t_2c353f83): claims that never started are ``missed``, not ``unknown``.

A cron dispatch claim is written before the run begins, and ``started_at`` is stamped only by
the ``claimed -> running`` CAS (in-process runs) or by the external worker's adoption — both
strictly before any user script or agent side effect. So a row still ``claimed`` with
``started_at`` NULL when its owner dies provably ran nothing. The old recovery filed those as
``unknown`` ("whether side effects ran is unknown"), which lied about what the ledger can see:
the five episode-2 victims (update-fence deferred restart SIGKILL sweep; PVE ``qmstop``
power-pull) all died in exactly this state, leaving blind windows and false side-effect doubt
in ``executions.db``.

Contract now:
1. dead-owner recovery files a never-started claim terminal as ``missed`` (truthful cause,
    error_class None, alarm-free) — the job simply fires again on its next tick;
2. a row that DID start (``started_at`` set) still resolves ``unknown`` — side effects are
    genuinely possible there;
3. gateway stop terminalizes this process's own never-started claims the same way
    (``settle_inflight_unacked_claims``), so a deferred self-restart never strands a claimed
    row regardless of how the next boot is timed;
4. the live-owner wedged branch (#115692) is untouched — a wedged run reached execution.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest

import cron.executions as executions_mod
from cron.executions import _hermes_now, _transaction, recover_interrupted_executions

GONE_PHRASE = "whether side effects ran is unknown"
RAN_NOT_PHRASE = "no user code ran"


@pytest.fixture(autouse=True)
def _ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(executions_mod, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")


def _seed_claim(job_id, *, started_at=None, status="claimed", handoff_pending=0,
                handoff_started_at=None, process_id="dead-gateway", pid=999991, age=3600):
    claimed_at = (_hermes_now() - timedelta(seconds=age)).isoformat()
    with _transaction() as conn:
        eid = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO executions
               (id, job_id, status, source, process_id, pid, process_started_at,
                claimed_at, started_at, handoff_pending, handoff_started_at)
               VALUES (?, ?, ?, 'builtin', ?, ?, ?, ?, ?, ?, ?)""",
            (eid, job_id, status, process_id, pid, 111, claimed_at, started_at,
             handoff_pending, handoff_started_at),
        )
    return eid


def _row(eid):
    return executions_mod.get_execution(eid)


def _dead_owner(monkeypatch):
    monkeypatch.setattr(executions_mod, "_PROCESS_ID", "replacement-scheduler")
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: False)


# ------------------------------------------------------------------ recovery

def test_dead_owner_never_started_claim_is_missed(monkeypatch):
    """The episode-2 victim shape: claimed, started_at NULL, owner provably gone."""
    _dead_owner(monkeypatch)
    eid = _seed_claim("watcher-a")

    assert recover_interrupted_executions() == 1
    record = _row(eid)
    assert record["status"] == "missed"
    assert RAN_NOT_PHRASE in record["error"]
    assert GONE_PHRASE not in record["error"]
    assert record["finished_at"]

    # Terminal and immutable: a second sweep does not touch it and manufactures no retry row.
    assert recover_interrupted_executions() == 0
    assert _row(eid)["status"] == "missed"
    assert len(executions_mod.list_executions(job_id="watcher-a")) == 1

    # A missed row is not ownership: it neither counts as live-inflight nor blocks/cancels.
    assert executions_mod.live_inflight_execution("watcher-a") is None
    assert executions_mod.cancellable_execution("watcher-a") is None

    # The next tick's claim proceeds unbothered (this is the 're-book the next tick' ask).
    nxt = executions_mod.create_execution("watcher-a", source="builtin")
    assert executions_mod.mark_execution_running(nxt["id"]) is not None


def test_dead_owner_started_row_stays_unknown(monkeypatch):
    """started_at set = user code ran; side effects are genuinely possible. No downgrade."""
    _dead_owner(monkeypatch)
    started = _hermes_now().isoformat()
    eid = _seed_claim("watcher-b", status="running", started_at=started)

    assert recover_interrupted_executions() == 1
    record = _row(eid)
    assert record["status"] == "unknown"
    assert GONE_PHRASE in record["error"]


def test_dead_owner_claimed_with_started_at_is_unknown(monkeypatch):
    """The predicate keys on started_at, not just status: a claimed snapshot that already
    stamped started (adoption-in-progress) must stay ``unknown``."""
    _dead_owner(monkeypatch)
    started = _hermes_now().isoformat()
    eid = _seed_claim("watcher-c", status="claimed", started_at=started)

    assert recover_interrupted_executions() == 1
    record = _row(eid)
    assert record["status"] == "unknown"
    assert GONE_PHRASE in record["error"]


def test_dead_owner_never_adopted_handoff_is_missed(monkeypatch):
    """Spawned worker never adopted (grace expired, started_at NULL): the adoption fence means
    it could not have run user code — missed, and the handoff flags are cleared."""
    _dead_owner(monkeypatch)
    eid = _seed_claim("watcher-d", handoff_pending=1,
                      handoff_started_at=_hermes_now().timestamp() - 3600)

    assert recover_interrupted_executions() == 1
    record = _row(eid)
    assert record["status"] == "missed"
    assert RAN_NOT_PHRASE in record["error"]
    assert record["handoff_pending"] == 0


def test_handoff_adoption_grace_still_protects(monkeypatch):
    """A worker still inside the adoption grace window must not be terminalized by either
    outcome — it may adopt at any instant."""
    _dead_owner(monkeypatch)
    eid = _seed_claim("watcher-e", handoff_pending=1,
                      handoff_started_at=_hermes_now().timestamp() - 1)

    assert recover_interrupted_executions() == 0
    assert _row(eid)["status"] == "claimed"


def test_live_owner_wedge_still_unknown(monkeypatch):
    """#115692 discipline: a live-but-silent owner is wedged, not never-started. This row is
    running with started_at NULL (a seed shortcut) — the never-started branch must not fire
    on the wedged reason or the running status."""
    monkeypatch.setenv("HERMES_CRON_TIMEOUT", "600")
    monkeypatch.setattr(executions_mod, "_PROCESS_ID", "replacement-scheduler")
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: True)
    bound = executions_mod._live_owner_stale_after_seconds()
    eid = _seed_claim("watcher-f", status="running", age=bound + 60)

    assert recover_interrupted_executions() == 1
    record = _row(eid)
    assert record["status"] == "unknown"
    assert "wedged" in record["error"]


# ------------------------------------------------------------------ shutdown settle

def _own_claim(job_id, **seed):
    """A claim created by THIS process (what an in-process gateway fire writes)."""
    record = executions_mod.create_execution(job_id, source="builtin")
    if seed.get("running"):
        executions_mod.mark_execution_running(record["id"])
    if seed.get("handoff"):
        executions_mod.mark_execution_handoff_pending(record["id"])
    return record["id"]


def test_settle_files_own_never_started_claims(tmp_path, monkeypatch):
    from cron import scheduler

    eid = _own_claim("inflight-a")
    settled = scheduler.settle_inflight_unacked_claims()
    assert "inflight-a" in settled
    record = _row(eid)
    assert record["status"] == "missed"
    assert RAN_NOT_PHRASE in record["error"]
    assert record["finished_at"]
    # Idempotent: the double shutdown call (post-interrupt + final-cleanup) is a no-op.
    assert scheduler.settle_inflight_unacked_claims() == []


def test_settle_leaves_started_handoff_and_foreign_rows(tmp_path, monkeypatch):
    from cron import scheduler

    started_eid = _own_claim("inflight-b", running=True)
    handoff_eid = _own_claim("inflight-c", handoff=True)
    foreign_eid = _seed_claim("inflight-d", process_id="some-other-process")

    assert scheduler.settle_inflight_unacked_claims() == []
    assert _row(started_eid)["status"] == "running"
    assert _row(handoff_eid)["status"] == "claimed"      # next-boot recovery owns handoff rows
    assert _row(foreign_eid)["status"] == "claimed"      # never touch another process's claims


def test_settle_covers_multiplex_profile_homes(tmp_path, monkeypatch):
    """A multiplexed gateway dispatches into each profile's own ledger; the settle must sweep
    every home the gateway holds in-flight claims for, not just the active scope.
    EXECUTIONS_FILE is un-patched here so path resolution is genuinely per-home."""
    from pathlib import Path

    from cron import scheduler
    from cron.jobs import use_cron_store

    monkeypatch.setattr(executions_mod, "EXECUTIONS_FILE", None)
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    for home in (home_a, home_b):
        (home / "cron").mkdir(parents=True)

    with use_cron_store(home_a):
        eid_a = _own_claim("mult-a")
    with use_cron_store(home_b):
        eid_b = _own_claim("mult-b")
        assert executions_mod.mark_execution_running(eid_b) is not None

    scheduler._remember_inflight_home(home_a)
    scheduler._remember_inflight_home(home_b)
    key_a = scheduler._inflight_key("mult-a", home=home_a)
    key_b = scheduler._inflight_key("mult-b", home=home_b)
    now = __import__("time").time()
    with scheduler._running_lock:
        scheduler._running_since[key_a] = (now, scheduler._FUTURE_PENDING)
        scheduler._running_since[key_b] = (now, scheduler._FUTURE_PENDING)
    try:
        settled = sorted(scheduler.settle_inflight_unacked_claims())
    finally:
        with scheduler._running_lock:
            scheduler._running_since.pop(key_a, None)
            scheduler._running_since.pop(key_b, None)

    assert settled == ["mult-a"]  # mult-b had started: left running for the next scheduler
    with use_cron_store(home_a):
        assert _row(eid_a)["status"] == "missed"
    with use_cron_store(home_b):
        assert _row(eid_b)["status"] == "running"


# ------------------------------------------------------------------ shutdown wiring

def test_gateway_stop_phase_settles_never_started_claims(monkeypatch):
    """The deferred-self-restart wedge class dies here: every gateway stop shape (post-interrupt
    and final-cleanup) terminalizes never-started claims instead of stranding them claimed —
    the interrupt phase's cron settlement entry point (mark_running_jobs_interrupted) folds it
    in, so every existing phase wiring inherits it."""
    from gateway.run_shutdown import GatewayShutdownMixin

    calls = []
    monkeypatch.setattr("cron.scheduler.settle_inflight_unacked_claims",
                        lambda: calls.append(1) or ["watcher-g"])
    import terminal_backends.process_registry as pr
    monkeypatch.setattr(pr.process_registry, "kill_all", lambda **kw: 0)
    import agent.subagents.background as ad
    monkeypatch.setattr(ad, "interrupt_all", lambda **kw: 0)
    import terminal_backends.lifecycle as ttl
    monkeypatch.setattr(ttl, "cleanup_all_environments", lambda: None)
    import browser.session_lifecycle as bsl
    monkeypatch.setattr(bsl, "cleanup_all_browsers", lambda: None)

    marked = GatewayShutdownMixin._stop_kill_tool_subprocesses("final-cleanup")
    assert marked == []
    assert calls == [1]


def test_interrupt_marking_itself_settles_never_started_claims(tmp_path, monkeypatch):
    """The fold-in is pinned directly: calling the shutdown cron-settlement entry point with an
    own never-started claim on disk terminalizes it, whatever in-flight state looks like."""
    from cron import executions as executions_mod
    from cron import scheduler as scheduler_mod
    ledger = tmp_path / "cron" / "executions.db"
    ledger.parent.mkdir(parents=True)
    monkeypatch.setattr(executions_mod, "EXECUTIONS_FILE", None)
    from cron.jobs import use_cron_store
    with use_cron_store(tmp_path):
        record = executions_mod.create_execution("watcher-f", source="builtin")
        assert scheduler_mod.mark_running_jobs_interrupted("test shutdown") == []
        row = executions_mod.get_execution(record["id"])
    assert row["status"] == "missed"
    assert "no user code ran" in (row["error"] or "")
