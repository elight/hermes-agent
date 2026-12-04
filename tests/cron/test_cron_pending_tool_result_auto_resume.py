"""Cron auto-resume for the silent-stop class of dead run (kanban t_75957bc8).

Incident: 2026-12-03 — The Daily Messenger (86-minute run, the whole day's brief) and
llmbox-pr-patrol died with ``pending_tool_result``: the model returned an empty
completion after a tool round, the empty-response guard exhausted retries with no
fallback chain to step down to, and cron booked a failure even though the error copy
named the remedy itself ("Send `continue` to let it summarize"). In cron nobody sends
it, so an unpinned job simply lost the run.

Contract (cron/pending_resume.py, wired into ``_run_with_engine_wake_retry._run_once``):
- a failed run whose exit reason is EXACTLY ``pending_tool_result`` is resumed once on
  the same transcript with one ``continue`` user message — a pure transcript resume that
  re-executes zero tools;
- a resume that yields final text delivers it under a warning line and books the run ok;
- a resume that stays silent (or blows its wall-clock bound) books the failure exactly
  as the run would have been booked before this rung existed;
- every other disposition (interrupted, engine-wake, quota, persistence/disk) is NOT
  resumed — settled doctrine, see hermes-cron-ops.
"""

import time

import pytest

import cron.pending_resume as pr
import cron.scheduler as sched

SILENT_ERROR = (
    "No reply: the turn stopped while a tool result was still pending. "
    "Send `continue` to let the model summarize."
)


def _silent_result(turn_exit_reason: str = "pending_tool_result") -> dict:
    """A cron result of the shape the 2026-12-03 deaths produced: the transcript ends
    on a tool row, no final text, the turn is failed."""
    return {
        "failed": True,
        "completed": False,
        "final_response": "",
        "turn_exit_reason": turn_exit_reason,
        "error": SILENT_ERROR,
        "messages": [
            {"role": "user", "content": "write today's brief"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}]},
            {"role": "tool", "tool_call_id": "t1", "content": "gathered rows"},
        ],
    }


def _resume_ok_result() -> dict:
    messages = _silent_result()["messages"] + [
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "Today's brief: three cards shipped."},
    ]
    return {
        "failed": False,
        "completed": True,
        "final_response": "Today's brief: three cards shipped.",
        "turn_exit_reason": "final_response",
        "messages": messages,
    }


def _resume_silent_result() -> dict:
    silent = _silent_result()
    silent["messages"] = silent["messages"] + [{"role": "user", "content": "continue"}]
    return silent


class _FakeAgent:
    """Only what the cron resume path touches: run_conversation, both interrupt ABIs,
    and a tool execution counter that a pure transcript resume must never move."""

    def __init__(self, scripted: list):
        self.scripted = list(scripted)
        self.calls: list[tuple] = []  # (message, kwargs) per run_conversation
        self.tool_executions = 0
        self.interrupts: list = []
        self.hard_interrupts: list = []
        self.session_id = "sess-cron-1"
        # Mirrors the real per-turn flag (agent/tool_executor.py sets it only on a
        # tool-result persistence failure; agent/conversation_loop.py resets it).
        self._incremental_persistence_failed = False

    def run_conversation(self, message, **kwargs):
        self.calls.append((message, kwargs))
        return self.scripted.pop(0)

    def interrupt(self, message=None, tool_reason=None):
        self.interrupts.append(message)

    def hard_interrupt(self, message=None, *, tool_reason=None):
        self.hard_interrupts.append((message, tool_reason))


def _fake_watchdog(
    agent, prompt, job, job_id, job_name, task_id, cancel_event, worker_state=None
):
    """Mirrors what the real watchdog submits: agent.run_conversation(prompt, task_id=…).
    The resume turn arrives through the same seam as a delegating agent view."""
    return agent.run_conversation(prompt, task_id=task_id)


def _run_fire(tmp_path, monkeypatch, agent, job=None):
    """Drive the full scheduler seam exactly like tests/cron/test_engine_wake_retry.py."""
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(sched, "_run_agent_with_watchdog", _fake_watchdog)
    return sched._run_with_engine_wake_retry(
        agent,
        "write today's brief",
        job if job is not None else {},
        "job1",
        "Daily Messenger",
        "task1",
        None,
        worker_state={},
        AIAgent=None,
    )


# --------------------------------------------------------------- classifier gate


def test_gate_fires_only_on_pending_tool_result():
    assert pr.is_pending_tool_result({"turn_exit_reason": "pending_tool_result"})


@pytest.mark.parametrize(
    "reason",
    [
        "interrupted",
        "api_error",
        "empty_response_exhausted",
        "context_compression_timeout",
        "final_response",
        "",
    ],
)
def test_gate_is_exact_every_other_disposition_never_resumes(reason):
    assert not pr.is_pending_tool_result({"turn_exit_reason": reason})


def test_gate_rejects_non_dict_and_missing_reason():
    assert not pr.is_pending_tool_result(None)
    assert not pr.is_pending_tool_result({})
    assert not pr.is_pending_tool_result("pending_tool_result")


# ------------------------------------------------------------- resume via the run


def test_resume_success_delivers_text_under_warning_and_books_ok(tmp_path, monkeypatch):
    agent = _FakeAgent([_silent_result(), _resume_ok_result()])
    job: dict = {}
    result, final = _run_fire(tmp_path, monkeypatch, agent, job)

    # One original turn + exactly one resume turn, carrying the bare `continue`.
    assert [m for m, _ in agent.calls] == ["write today's brief", "continue"]
    resume_kwargs = agent.calls[1][1]
    # Pure transcript resume: the model receives the completed transcript as history,
    # so it can only summarize — nothing new is dispatched.
    assert resume_kwargs["conversation_history"] == _silent_result()["messages"]
    # Zero tool re-execution across the resume.
    assert agent.tool_executions == 0
    # Booked ok: the resume's text is delivered under a warning line.
    assert final.startswith("⚠️")
    assert "Today's brief: three cards shipped." in final
    assert result.get("cron_auto_resume") is True
    assert job.get(pr.RESUME_ATTEMPTED_FLAG) is True


def test_resume_silent_again_books_the_failure_exactly_as_today(tmp_path, monkeypatch):
    agent = _FakeAgent([_silent_result(), _resume_silent_result()])
    with pytest.raises(RuntimeError) as ei:
        _run_fire(tmp_path, monkeypatch, agent, {})
    # The booked error is the same silent-stop copy cron produced before this rung.
    assert "pending tool result" in str(ei.value) or SILENT_ERROR in str(ei.value)
    assert agent.calls[-1][0] == "continue"
    assert agent.tool_executions == 0


def test_failed_resume_turn_books_the_original_failure(tmp_path, monkeypatch):
    """A resume turn that itself dies (here: the inactivity watchdog's TimeoutError
    escaping the worker) must not replace today's booking — the original silent-stop
    failure is what gets recorded."""
    agent = _FakeAgent([_silent_result()])
    agent.scripted.append(TimeoutError("idle limit reached during resume"))
    agent.run_conversation = _raising_on_second(agent)
    with pytest.raises(RuntimeError) as ei:
        _run_fire(tmp_path, monkeypatch, agent, {})
    assert SILENT_ERROR in str(ei.value)


def _raising_on_second(agent):
    real = agent.run_conversation

    def run(message, **kwargs):
        if agent.calls:
            raise TimeoutError("idle limit reached during resume")
        return real(message, **kwargs)

    return run


def test_advisory_empty_resume_stays_silent_without_warning(tmp_path, monkeypatch):
    """A resume that completes with only the explainer/empty text follows the existing
    cron silence doctrine: book ok, deliver nothing, no warning injection."""
    empty = {
        "failed": False,
        "completed": True,
        "final_response": "(No response generated)",
        "turn_exit_reason": "empty_response_exhausted",
        "messages": [],
    }
    agent = _FakeAgent([_silent_result(), empty])
    _result, final = _run_fire(tmp_path, monkeypatch, agent, {})
    assert final == ""


def test_hard_cap_one_resume_attempt_per_fire(tmp_path, monkeypatch):
    agent = _FakeAgent([_silent_result(), _resume_silent_result(), _resume_ok_result()])
    job: dict = {}
    with pytest.raises(RuntimeError):
        _run_fire(tmp_path, monkeypatch, agent, job)
    # original turn + ONE resume; the flag blocks any further attempt in this fire.
    assert [m for m, _ in agent.calls] == ["write today's brief", "continue"]
    assert job[pr.RESUME_ATTEMPTED_FLAG] is True


def test_other_exit_reason_never_resumes(tmp_path, monkeypatch):
    agent = _FakeAgent([_silent_result(turn_exit_reason="interrupted")])
    with pytest.raises(RuntimeError):
        _run_fire(tmp_path, monkeypatch, agent, {})
    assert [m for m, _ in agent.calls] == ["write today's brief"]


def test_persistence_flagged_silent_stop_is_never_resumed(tmp_path, monkeypatch):
    """A tool-result persistence failure mints ``session_persistence_failed`` with the
    tool row still in the in-memory transcript tail (agent/turn_tool_round.py), and the
    silent-stop block in agent/turn_finalizer.py re-mints that reason as
    ``pending_tool_result`` without inspecting it — so the exit reason alone cannot tell
    the classes apart. The per-turn ``_incremental_persistence_failed`` flag is the
    distinguishing signal; persistence/disk failures are settled doctrine and must never
    be auto-resumed. (Minting stays agent-code's business; the gate hardens cron-side.)"""
    agent = _FakeAgent([_silent_result(), _resume_ok_result()])
    agent._incremental_persistence_failed = True
    with pytest.raises(RuntimeError) as ei:
        _run_fire(tmp_path, monkeypatch, agent, {})
    assert SILENT_ERROR in str(ei.value)  # booked exactly as today
    assert [m for m, _ in agent.calls] == ["write today's brief"]  # zero resume calls
    assert agent.tool_executions == 0


# ------------------------------------------------------------- wall-clock bound


def test_resume_deadline_interrupts_and_books_original_failure(tmp_path, monkeypatch):
    monkeypatch.setenv(pr.RESUME_DEADLINE_ENV, "1")
    agent = _FakeAgent([_silent_result()])
    real = agent.run_conversation

    def slow_resume(message, **kwargs):
        agent.calls.append((message, kwargs))
        time.sleep(1.5)  # health: allow HX013 -- the delay IS the behaviour under test: the wall-clock bound must fire while the interrupt-ignoring resume turn is still running
        return _resume_ok_result()

    agent.run_conversation = lambda message, **kw: (
        real(message, **kw) if message != "continue" else slow_resume(message, **kw)
    )

    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(sched, "_run_agent_with_watchdog", _fake_watchdog)

    started = time.monotonic()
    with pytest.raises(RuntimeError) as ei:
        sched._run_with_engine_wake_retry(
            agent,
            "write today's brief",
            {},
            "job1",
            "Daily Messenger",
            "task1",
            None,
            worker_state={},
            AIAgent=None,
        )
    assert time.monotonic() - started < 5
    assert SILENT_ERROR in str(ei.value)
    # The bound fired and landed on the agent's HARD-interrupt ABI: a
    # __getattr__-delegating wrapper must not silently downgrade to legacy interrupt()
    # (agent/interrupt_compat.py feature-detects with inspect.getattr_static).
    assert agent.hard_interrupts == [
        ("Cron auto-resume deadline", "cron auto-resume deadline")
    ]
    assert agent.interrupts == []


def test_deadline_setting_parses_and_clamps(monkeypatch):
    monkeypatch.setenv(pr.RESUME_DEADLINE_ENV, "90")
    assert pr.resume_deadline_seconds() == 90.0
    for junk in ("", "0", "-5", "7200", "banana"):
        monkeypatch.setenv(pr.RESUME_DEADLINE_ENV, junk)
        assert pr.resume_deadline_seconds() == pr.RESUME_DEADLINE_DEFAULT_SECONDS


# ------------------------------------------------------------- transcript carrier


def test_resume_agent_delegates_history_and_pure_message():
    agent = _FakeAgent([_resume_ok_result()])
    view = pr._ResumeTurnAgent(agent, [{"role": "user", "content": "hi"}])
    got = view.run_conversation("continue", task_id="t1")
    assert got == _resume_ok_result()
    message, kwargs = agent.calls[0]
    assert message == "continue"
    assert kwargs["conversation_history"] == [{"role": "user", "content": "hi"}]
    # No title binding: cron agents sit in _UNTITLED_PLATFORMS (agent/turn_context.py),
    # so turn-start auto-titling never runs on either turn, and cron session titles are
    # scheduler-owned after the run (cron/scheduler.py::_finalize_cron_session).
    assert "title_user_message" not in kwargs
    # Attribute delegation: watchdog/teardown see the real agent through the view.
    assert view.session_id == "sess-cron-1"


def test_resume_agent_advertises_hard_interrupt_abi():
    """``request_hard_interrupt`` probes with ``inspect.getattr_static``
    (agent/interrupt_compat.py): a class that only reaches ``hard_interrupt`` through
    ``__getattr__`` fails the probe and the caller silently downgrades to the legacy
    soft ``interrupt()``. The wrapper must declare the method on the class."""
    import inspect

    assert callable(inspect.getattr_static(pr._ResumeTurnAgent, "hard_interrupt"))
    agent = _FakeAgent([])
    view = pr._ResumeTurnAgent(agent, [])
    view.hard_interrupt("stop", tool_reason="deadline")
    assert agent.hard_interrupts == [("stop", "deadline")]
    assert agent.interrupts == []
