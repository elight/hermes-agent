"""In-run retry for cron fires whose request was never dispatched (kanban t_dec50558).

Incident: the nightly AI scout (cron e8270f2f031b) fired at 03:11 EST while the
llmbox Strata engine was mid restart-thrash. The engine's wake path refused the
request WITHOUT sending it ("the engine stopped while this request waited; it was
not sent; the next request restarts it"), and the run booked a hard failure with
no retry — a transient, self-healing condition burned the whole nightly run.

Contract (cron/engine_wake.py):
- a failed result whose error text is a known "not dispatched because the engine
  was waking/asleep" wire message, AND whose run executed nothing, raises
  ``EngineWakePendingError`` instead of the plain ``RuntimeError``;
- the scheduler retries in-run on a bounded backoff ladder and only books a
  failure once the ladder is exhausted;
- a failure the agent itself reported (generic text) keeps raising the plain
  ``RuntimeError`` — no retry;
- a run that already executed tools is NOT retried (re-running would duplicate
  side effects), even when the error text matches.
"""

import pytest

import cron.scheduler as sched
from cron import engine_wake as ew
from cron import unreachable_retry as ur

INCIDENT_ERROR = (
    "the engine stopped while this request waited; it was not sent; "
    "the next request restarts it"
)
GPUD_SLEEP_ERROR = "gpud is asleep; gpu.sh wake resumes normal operation"


def _failed_result(error: str, messages: list | None = None) -> dict:
    return {
        "failed": True,
        "completed": False,
        "error": error,
        "final_response": "",
        "turn_exit_reason": "api_error",
        "messages": messages or [],
    }


class _FakeAgent:
    def __init__(self, api_calls: int = 0):
        self.session_api_calls = api_calls


# ---------------------------------------------------------------- classification


def test_incident_wire_message_is_engine_wake_pending():
    assert ew.looks_like_engine_wake_pending(INCIDENT_ERROR)
    assert ew.looks_like_engine_wake_pending(GPUD_SLEEP_ERROR)
    # Case-insensitive: providers are free to re-case upstream text.
    assert ew.looks_like_engine_wake_pending(INCIDENT_ERROR.upper())


def test_genuine_agent_failures_are_not_engine_wake_pending():
    for text in (
        "agent reported failure",
        "all API retries exhausted: 502 bad gateway",
        "maximum iterations reached",
        "",
        "interrupted by user",
        # Substring near-miss: "not sent" alone (e.g. a refusal) must not match.
        "your message was not sent; retry once the session is ready",
    ):
        assert not ew.looks_like_engine_wake_pending(text), text


def test_final_response_raises_engine_wake_type_for_incident():
    with pytest.raises(ew.EngineWakePendingError) as ei:
        sched._final_response_from_result(
            _failed_result(INCIDENT_ERROR), "job1", "AI scout", None
        )
    # The original wire text survives verbatim in the recorded error.
    assert INCIDENT_ERROR in str(ei.value)


def test_final_response_still_raises_plain_runtime_error_for_agent_failure():
    with pytest.raises(RuntimeError) as ei:
        sched._final_response_from_result(
            _failed_result("agent reported failure"), "job1", "AI scout", None
        )
    assert not isinstance(ei.value, ew.EngineWakePendingError)
    assert str(ei.value) == "agent reported failure"


def test_run_that_executed_tools_is_never_engine_wake_pending():
    """Mid-run sleep AFTER tools ran is not safely retryable: the retry would
    re-execute them. Book the failure instead."""
    tool_run = [
        {"role": "user", "content": "do a thing"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "done"},
    ]
    with pytest.raises(RuntimeError) as ei:
        sched._final_response_from_result(
            _failed_result(INCIDENT_ERROR, tool_run), "job1", "AI scout", None
        )
    assert not isinstance(ei.value, ew.EngineWakePendingError)

    # An assistant message that merely ASKED for a tool also counts: the run may
    # have side-effected between the call and the failure.
    asked = [
        {"role": "user", "content": "do a thing"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
    ]
    with pytest.raises(RuntimeError) as ei:
        sched._final_response_from_result(
            _failed_result(INCIDENT_ERROR, asked), "job1", "AI scout", None
        )
    assert not isinstance(ei.value, ew.EngineWakePendingError)


# ------------------------------------------------------------------ in-run retry


def test_run_retries_in_run_then_succeeds():
    """First two attempts see the engine waking (request never dispatched), the
    third gets through: the run must NOT book a failure."""
    sleeps: list[float] = []
    calls = []

    def run_once():
        calls.append(1)
        if len(calls) <= 2:
            raise ew.EngineWakePendingError(INCIDENT_ERROR)
        return "ok"

    got = ew.run_with_engine_wake_retry(
        run_once, enabled=True, job_name="AI scout", sleep=sleeps.append
    )
    assert got == "ok"
    assert len(calls) == 3
    assert sleeps == list(ew.RETRY_DELAYS_SECONDS[:2])


def test_ladder_exhaustion_books_failure_after_retries():
    """After len(RETRY_DELAYS_SECONDS) retries the failure IS booked: the raise
    escapes, the message keeps the wire text, and says how many retries burned."""
    sleeps: list[float] = []
    calls = []

    def run_once():
        calls.append(1)
        raise ew.EngineWakePendingError(INCIDENT_ERROR)

    with pytest.raises(ew.EngineWakePendingError) as ei:
        ew.run_with_engine_wake_retry(
            run_once, enabled=True, job_name="AI scout", sleep=sleeps.append
        )
    assert len(calls) == len(ew.RETRY_DELAYS_SECONDS) + 1
    assert sleeps == list(ew.RETRY_DELAYS_SECONDS)
    assert INCIDENT_ERROR in str(ei.value)
    assert str(len(ew.RETRY_DELAYS_SECONDS)) in str(ei.value)


def test_disabled_by_config_books_immediate_failure():
    calls = []
    sleeps: list[float] = []

    def run_once():
        calls.append(1)
        raise ew.EngineWakePendingError(INCIDENT_ERROR)

    with pytest.raises(ew.EngineWakePendingError) as ei:
        ew.run_with_engine_wake_retry(
            run_once, enabled=False, job_name="AI scout", sleep=sleeps.append
        )
    assert calls == [1]
    assert sleeps == []
    # No retries happened: no "retried" suffix in the booked error.
    assert str(ei.value) == INCIDENT_ERROR


def test_cancelled_run_stops_retrying():
    calls, sleeps = [], []
    stop = {"set": False}

    def run_once():
        calls.append(1)
        raise ew.EngineWakePendingError(INCIDENT_ERROR)

    def should_stop():
        return stop["set"]

    # A stop signal seen BEFORE the first backoff ends the retry immediately.
    stop["set"] = True
    with pytest.raises(ew.EngineWakePendingError):
        ew.run_with_engine_wake_retry(
            run_once,
            enabled=True,
            job_name="AI scout",
            sleep=sleeps.append,
            should_stop=should_stop,
        )
    assert calls == [1]
    assert sleeps == []


def test_retry_enabled_by_default_and_disabled_by_flag():
    assert ew.engine_wake_retry_enabled({})
    assert ew.engine_wake_retry_enabled({"cron": {}})
    assert ew.engine_wake_retry_enabled({"cron": {"retry_engine_wake": True}})
    assert ew.engine_wake_retry_enabled({"cron": {"retry_engine_wake": "yes"}})
    # Same literal-false convention as cron.retry_unreachable.
    assert not ew.engine_wake_retry_enabled({"cron": {"retry_engine_wake": False}})


# ------------------------------------------------- cross-run ladder handoff


def test_exhausted_engine_wake_failure_is_model_unreachable(tmp_path, monkeypatch):
    """An engine-wake failure that never dispatched anything qualifies for the
    existing 5/15/30 cross-run ladder too (an in-run ladder cannot cover a
    multi-tick restart thrash), but only while the agent completed zero calls."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    exc = ew.EngineWakePendingError(INCIDENT_ERROR)
    assert ur.is_model_unreachable_failure(exc, _FakeAgent(api_calls=0)) is True
    assert ur.is_model_unreachable_failure(exc, _FakeAgent(api_calls=2)) is False
    # The exhausted wrapper (with the retried-suffix) still qualifies.
    wrapped = ew.EngineWakePendingError(f"{INCIDENT_ERROR} — retried")
    assert ur.is_model_unreachable_failure(wrapped, _FakeAgent(api_calls=0)) is True


# ------------------------------------------------------- scheduler wiring (helper)


def _patch_engine_wake_sleep(monkeypatch, sleeps):
    """Route the scheduler helper's ladder through a fake sleep (the runner's
    default sleep=time.sleep is bound at import time)."""
    orig = ew.run_with_engine_wake_retry
    monkeypatch.setattr(
        ew,
        "run_with_engine_wake_retry",
        lambda fn, **kw: orig(fn, **{**kw, "sleep": sleeps.append}),
    )


def test_scheduler_helper_retries_waking_engine_then_delivers(tmp_path, monkeypatch):
    """Full scheduler seam: the watchdog returns an engine-wake failed result
    twice, then a real result. The helper must re-run and deliver — never book
    the transient."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls, sleeps = [], []
    _patch_engine_wake_sleep(monkeypatch, sleeps)

    def fake_watchdog(
        agent, prompt, job, job_id, job_name, task_id, cancel_event, worker_state=None
    ):
        calls.append(1)
        if len(calls) < 3:
            return _failed_result(INCIDENT_ERROR)
        return {
            "failed": False,
            "completed": True,
            "final_response": "scout report",
            "messages": [],
        }

    monkeypatch.setattr(sched, "_run_agent_with_watchdog", fake_watchdog)
    _result, final = sched._run_with_engine_wake_retry(
        object(),
        "prompt",
        {},
        "job1",
        "AI scout",
        "task1",
        None,
        worker_state=None,
        AIAgent=None,
    )
    assert final == "scout report"
    assert len(calls) == 3
    assert sleeps == list(ew.RETRY_DELAYS_SECONDS[:2])


def test_scheduler_helper_books_failure_only_after_exhaustion(tmp_path, monkeypatch):
    """Every attempt sees the engine waking: the helper must spend the whole
    ladder, then let the EngineWakePendingError escape so run_job books it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls, sleeps = [], []
    _patch_engine_wake_sleep(monkeypatch, sleeps)

    def fake_watchdog(
        agent, prompt, job, job_id, job_name, task_id, cancel_event, worker_state=None
    ):
        calls.append(1)
        return _failed_result(INCIDENT_ERROR)

    monkeypatch.setattr(sched, "_run_agent_with_watchdog", fake_watchdog)
    with pytest.raises(ew.EngineWakePendingError) as ei:
        sched._run_with_engine_wake_retry(
            object(),
            "prompt",
            {},
            "job1",
            "AI scout",
            "task1",
            None,
            worker_state=None,
            AIAgent=None,
        )
    assert len(calls) == len(ew.RETRY_DELAYS_SECONDS) + 1
    assert sleeps == list(ew.RETRY_DELAYS_SECONDS)
    assert INCIDENT_ERROR in str(ei.value)
    assert "retried" in str(ei.value)
