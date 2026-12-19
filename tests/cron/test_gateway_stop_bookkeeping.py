"""A fire torn down by gateway restart/shutdown is not a job failure (t_3bfb7f6a).

A graceful restart (SIGUSR1 drain -> SIGTERM) stops the owner of an in-flight cron run.
The run then reports a gateway-stop cause ("was stopped: Gateway restarting",
"Gateway draining: not_ready", the shutdown interrupted notices). That cause is an
infrastructure event with a known cause and a known remedy: it must book ``cancelled``
(no failure alert, no incident row, no failure-streak bump), exactly like an operator
cancel — never a paging ``failed`` whose text blames the job for the gateway's restart.
"""
import pytest

from cron import executions, incidents, jobs, scheduler
from cron.cancellation import is_gateway_stop

# Every terminal text a gateway stop can leave behind, from the two 2026-11-26 victims
# (exec ae6cbf30 / twin 90ea3cfb) and the shutdown pre-booking.
GATEWAY_STOP_ERRORS = [
    "Cron job 'Daily Messenger' was stopped: Gateway restarting",
    "Gateway draining: not_ready",
    "Gateway shutdown (drain) killed the job's tool subprocess before the run finished.",
    "Interrupted by gateway shutdown before terminal completion.",
    "Interrupted by shutdown before terminal completion.",
    "Gateway stopping profile work",
]


def test_gateway_stop_family_is_recognised():
    for text in GATEWAY_STOP_ERRORS:
        assert is_gateway_stop(text), text
    assert not is_gateway_stop("")
    assert not is_gateway_stop("HTTP 429 rate limit exceeded")
    assert not is_gateway_stop("Cancelled: cancelled on request (hermes cron cancel)")
    assert not is_gateway_stop("model provider returned 500")


@pytest.mark.parametrize("err", GATEWAY_STOP_ERRORS)
def test_incident_classifier_labels_gateway_stops(err):
    assert incidents._classify_failure_type(err) == "restart_interrupted"


def _run_with_result(tmp_path, monkeypatch, result):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(scheduler, "run_job", lambda job, **kw: result)
    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="telegram:fixture")
    fire = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    scheduler.run_one_job(fire)
    return job["id"], executions.latest_execution(job["id"])


def _incident_rows(job_id):
    with incidents._connect() as conn:
        return conn.execute("SELECT * FROM cron_incidents WHERE job_id=?", (job_id,)).fetchall()


@pytest.mark.parametrize("err", GATEWAY_STOP_ERRORS[:2])
def test_gateway_stop_books_cancelled_not_failed(tmp_path, monkeypatch, err):
    """The drained-fire result tuple books a cancelled ledger row and a cancelled last_status,
    with NO incident row and NO failure alert composed."""
    job_id, execution = _run_with_result(tmp_path, monkeypatch, (False, "", "", err))
    saved = jobs.get_job(job_id)
    assert execution["status"] == "cancelled", execution
    assert saved["last_status"] == "cancelled"
    assert int(saved.get("failure_streak") or 0) == 0
    assert _incident_rows(job_id) == [], "a gateway stop must not open an incident"
    # the honest cause still rides the ledger row for post-mortems
    assert err in (execution.get("error") or "")


def test_real_failure_still_books_failed_with_incident(tmp_path, monkeypatch):
    job_id, execution = _run_with_result(
        tmp_path, monkeypatch, (False, "", "", "HTTP 429 rate limit exceeded"))
    saved = jobs.get_job(job_id)
    assert execution["status"] == "failed"
    # last_status uses the job-record vocabulary ("error"); the ledger row says "failed".
    assert saved["last_status"] == "error"
    assert int(saved.get("failure_streak") or 0) == 1
    assert len(_incident_rows(job_id)) == 1


def test_agent_declared_error_is_not_reclassified(tmp_path, monkeypatch):
    """An agent's own [CRON_FAILURE] evidence that merely MENTIONS a gateway restart stays a
    real failure — the agent diagnosed something, it was not torn down by the gateway."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def _fake_run(job, **kw):
        # success=True + the exact standalone first-line marker: the agent declares its own
        # semantic failure, whose evidence happens to quote a gateway restart.
        return (True, "raw",
                "[CRON_FAILURE]\nThe reviewer child died; gateway restarting was in its log.",
                None)

    monkeypatch.setattr(scheduler, "run_job", _fake_run)
    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="telegram:fixture")
    fire = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    scheduler.run_one_job(fire)
    execution = executions.latest_execution(job["id"])
    assert execution["status"] == "failed"
    saved = jobs.get_job(job["id"]) or {}
    assert int(saved.get("failure_streak") or 0) == 1


def test_transport_cancel_with_live_claim_books_cancelled(tmp_path, monkeypatch):
    """A transport cancel (drain) that finds the claim still ours is an interrupted run,
    not a lost fire claim: the owner-fenced terminal write must book cancelled."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = []
    monkeypatch.setattr(scheduler, "heartbeat_fire_claim", lambda *a, **k: True)
    monkeypatch.setattr(
        scheduler, "mark_job_run",
        lambda *a, **k: calls.append(("mark", a, k)) or True)
    monkeypatch.setattr(
        scheduler, "finish_execution",
        lambda *a, **k: calls.append(("finish", a, k)))
    scheduler._record_fire_ownership_lost({"id": "j1", "name": "n"}, "owner1", "exec1")
    mark = next(c for c in calls if c[0] == "mark")
    assert mark[2].get("status") == "cancelled", mark
    finish = next(c for c in calls if c[0] == "finish")
    assert finish[2].get("cancelled") is True, finish


def test_interrupted_run_ledger_row_is_cancelled(tmp_path, monkeypatch):
    """The shutdown-interrupted settlement (pre-existing 'Interrupted by gateway shutdown'
    text) is an infrastructure teardown: book the ledger row cancelled, keep the honest text."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from cron.scheduler_bookkeeping import finish_interrupted_run
    seen = {}
    monkeypatch.setattr(scheduler, "finish_execution",
                        lambda eid, **k: seen.update({"id": eid, **k}))
    finish_interrupted_run({"id": "j1", "name": "n"}, "exec1", None)
    assert seen["id"] == "exec1"
    assert seen.get("cancelled") is True
    assert "Interrupted by gateway shutdown" in seen["error"]


def test_shutdown_prebooking_marks_cancelled(tmp_path, monkeypatch):
    """``mark_running_jobs_interrupted`` runs after kill_all(): its cause is gateway shutdown
    by construction, so the pre-booked ``last_status`` must be cancelled, not failed."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = []
    monkeypatch.setattr(
        scheduler, "mark_job_run", lambda *a, **k: calls.append((a, k)) or True)
    job = jobs.create_job(prompt="p", schedule="every 1h")
    key = scheduler._inflight_key(job["id"])
    with scheduler._running_lock:
        scheduler._running_fire_owners[key] = {"tok": ("owner1", str(tmp_path))}
    try:
        marked = scheduler.mark_running_jobs_interrupted(
            "Gateway shutdown (drain) killed the job's tool subprocess before the run finished.")
    finally:
        with scheduler._running_lock:
            scheduler._running_fire_owners.pop(key, None)
            scheduler._interrupted_job_ids.discard("tok")
            scheduler._interrupted_job_ids.discard(key)
    assert marked == [job["id"]]
    assert calls, "the in-flight job must still be pre-booked"
    assert calls[0][1].get("status") == "cancelled", calls[0]


# ---------------------------------------------------------------------------
# The bare "interrupted" settlement label (reconcile leg, t_3bfb7f6a round 2).
# gateway/session_cron.operation() builds the recover tuple for a terminal cron
# admission WITHOUT a cron_result from row['outcome'] — the bare label
# "interrupted". Such an admission reaches terminal only through the
# session_unattended_unknown machinery: a fire lost across an owner restart is
# fenced unknown and settled interrupted (never replayed), or a raw user Stop
# ends the same way. Both are interruptions, neither is a job failure. The match
# is EXACT against the label: text that merely contains "interrupted" stays a
# genuine failure, and the substring-based incident keyword list must NOT gain
# the bare word (it would reclassify real failures that quote it).

def test_bare_recovery_settlement_label_is_restart_class():
    assert is_gateway_stop("interrupted")
    assert is_gateway_stop(" interrupted ")
    assert not is_gateway_stop("the tool process was interrupted unexpectedly")
    assert not is_gateway_stop("Connection interrupted during upload")


def test_bare_label_stays_out_of_incident_keywords():
    assert incidents._classify_failure_type("interrupted") == "unknown"
    assert incidents._classify_failure_type(
        "Connection interrupted during upload") != "restart_interrupted"


def test_recovery_settlement_books_cancelled(tmp_path, monkeypatch):
    """Reconcile observing a lost-fire settlement books cancelled — the exact shape
    the ops verdict loop hit on the 2026-11-21/26 restarts (ledger row
    failed/'interrupted' + unknown incident + failure-streak bump)."""
    job_id, execution = _run_with_result(tmp_path, monkeypatch, (False, "", "", "interrupted"))
    saved = jobs.get_job(job_id)
    assert execution["status"] == "cancelled", execution
    assert saved["last_status"] == "cancelled"
    assert int(saved.get("failure_streak") or 0) == 0
    assert _incident_rows(job_id) == []


def test_gateway_directed_cancel_is_restart_class(tmp_path, monkeypatch):
    """The gateway's own reaper/drain cancels a stale orphaned fire through the
    ``cron.cancel`` verb, whose stamp is "cancel requested via gateway" (a real user
    cancel keeps its marker reason instead). That directive interrupts the run — the
    job did not fail — so it books cancelled like the rest of the family."""
    text = ("RuntimeError: Cron job 'HARNESS_PAPER_RUN' was stopped: "
            "cancel requested via gateway")
    assert is_gateway_stop(text)
    assert incidents._classify_failure_type(text) == "restart_interrupted"
    job_id, execution = _run_with_result(tmp_path, monkeypatch, (False, "", "", text))
    saved = jobs.get_job(job_id)
    assert execution["status"] == "cancelled", execution
    assert saved["last_status"] == "cancelled"
    assert int(saved.get("failure_streak") or 0) == 0
    assert _incident_rows(job_id) == []


def test_reconcile_recovery_write_books_cancelled_on_the_ledger(tmp_path, monkeypatch):
    """The reconcile seam's OWN ledger write must carry the cancelled verdict.

    A fire beheaded by a gateway stop leaves a durable ``unknown`` receipt; the next owner
    reconciles it through ``finish_completed_run(..., recovered=True)``, whose ledger write
    goes to ``recover_receipted_execution`` (the receipt-recovery writer, not the
    owner-fenced live writer). Before t_3bfb7f6a closed this seam the recovery writer had no
    cancelled verdict at all: the reconcile settled jobs.json to ``cancelled`` but rewrote the
    executions row ``failed`` — the exact paging row the card exists to remove, resurrected
    by the second boot.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="local")
    fire = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    record = executions.create_execution(job["id"], source="scheduler")
    # The firer's CronExecutionUnknown shape: the row is durable ``unknown``, its owner gone.
    assert executions.give_up_execution(record["id"], reason="Cron execution unverified")
    running = dict(job, execution_id=record["id"], fire_claim=fire["fire_claim"])
    delivery = scheduler._RunDelivery(
        job=running, success=False, error="Cron job 'p' was stopped: Gateway restarting")
    # reconcile_pending runs _save_compose_deliver first — it raises the flag on the delivery.
    scheduler._save_compose_deliver(delivery, scheduler._FireOwnership(dict(running, fire_claim=None)),
                                    "", "", adapters=None, loop=None, verbose=False,
                                    execution_token=None)
    assert delivery.restart_interrupted, "the gateway-stop family must classify before the write"
    from cron.scheduler_bookkeeping import finish_completed_run
    assert finish_completed_run(delivery, fire["fire_claim"]["by"], record["id"], recovered=True)
    settled = executions.get_execution(record["id"])
    assert settled["status"] == "cancelled", settled
    # The honest cause still rides the row for post-mortems.
    assert "Gateway restarting" in (settled["error"] or "")
    saved = jobs.get_job(job["id"])
    assert saved["last_status"] == "cancelled"
    assert int(saved.get("failure_streak") or 0) == 0
    assert _incident_rows(job["id"]) == []


def test_recovery_write_still_books_real_failures_failed(tmp_path, monkeypatch):
    """The cancelled kwarg must not launder a genuine failure out of the ledger."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="local")
    fire = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    record = executions.create_execution(job["id"], source="scheduler")
    assert executions.give_up_execution(record["id"], reason="Cron execution unverified")
    running = dict(job, execution_id=record["id"], fire_claim=fire["fire_claim"])
    delivery = scheduler._RunDelivery(
        job=running, success=False, error="HTTP 429 rate limit exceeded")
    from cron.scheduler_bookkeeping import finish_completed_run
    assert finish_completed_run(delivery, fire["fire_claim"]["by"], record["id"], recovered=True)
    settled = executions.get_execution(record["id"])
    assert settled["status"] == "failed", settled
    assert int(jobs.get_job(job["id"]).get("failure_streak") or 0) == 1
