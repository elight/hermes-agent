"""Cron auto-resume for the silent-stop class of dead run (kanban t_75957bc8).

Incident: 2026-12-03 — The Daily Messenger (86-minute run; the whole day's brief lost)
and llmbox-pr-patrol died ``pending_tool_result``: the model returned an empty
completion after a tool round, ``agent/empty_response_guard.py`` exhausted its retries
with an empty fallback chain to step down to, and ``agent/turn_finalizer.py`` minted the
silent stop. The error copy names the remedy itself — "Send `continue` to let it
summarize" — but in cron nobody sends it, so the fire booked a failure with the day's
work sitting in the transcript, missing only its close.

A single transcript resume is side-effect-safe: the completed transcript is replayed as
``conversation_history`` with one ``continue`` user message, so the model can only
summarize the tool results it already produced — zero tool calls are re-executed.
(Contrast the engine-wake in-run retry, which re-sends the whole PROMPT and therefore
runs only when the attempt executed nothing.)

Doctrine enforced here:
- the gate is strictly ``turn_exit_reason == "pending_tool_result"``; interrupted runs,
  lost fire-claim ownership, 402/429 and persistence/disk failures have settled
  dispositions and must never be auto-resumed (hermes-cron-ops). The exit reason alone
  is NOT sufficient to exclude the persistence class: a tool-result persistence failure
  mints ``session_persistence_failed`` with the tool row still in the in-memory
  transcript (``agent/turn_tool_round.py``), and the silent-stop block in
  ``agent/turn_finalizer.py`` overwrites that reason with ``pending_tool_result``
  without inspecting it — so the gate also rejects turns flagged
  ``_incremental_persistence_failed`` on the agent (per-turn flag, set only by the
  tool-result persistence failure path in ``agent/tool_executor.py``);
- hard cap: one resume attempt per cron fire (the job-dict flag survives the engine-wake
  retry loop, which may call the seam more than once per fire);
- the resume turn carries its own wall-clock bound — the shared watchdog catches only
  inactivity, and a model that keeps streaming junk stays "active" forever;
- if the resume yields final text it is delivered under a warning line and the run
  books ok; any other outcome books the failure exactly as before this rung existed.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any, Callable, Optional

from cron.env_settings import cron_env_setting

logger = logging.getLogger(__name__)

PENDING_TOOL_RESULT = "pending_tool_result"
RESUME_MESSAGE = "continue"
RESUME_ATTEMPTED_FLAG = "_cron_pending_resume_attempted"
RESUME_DEADLINE_ENV = "HERMES_CRON_RESUME_TIMEOUT"
RESUME_DEADLINE_DEFAULT_SECONDS = 600.0
RESUME_WARNING_LINE = (
    "⚠️ Auto-resume: this run's first pass died silently with a pending tool result; "
    "Hermes resumed the session once with `continue`, and the text below is that "
    "resume's reply. Treat it as a partial report and verify against the job's own "
    "sources before relying on it."
)


def is_pending_tool_result(result: Any) -> bool:
    """Strict gate on the exit reason ALONE. This exact reason is minted by
    ``agent/turn_finalizer.py`` when the durable transcript still ends at a tool row and
    the model never followed up with text. Not sufficient by itself: a tool-result
    persistence failure mints ``session_persistence_failed`` with the tool row in the
    in-memory tail and this same block re-mints it as ``pending_tool_result``, so callers
    must also reject turns flagged ``_incremental_persistence_failed`` on the agent.
    The other settled-disposition classes never carry this reason: ``interrupted`` mints
    its own, fire-claim loss raises before any result exists, and quota/auth/API
    failures exit as ``api_error``."""
    return (
        isinstance(result, dict)
        and str(result.get("turn_exit_reason") or "") == PENDING_TOOL_RESULT
    )


def resume_deadline_seconds() -> float:
    """Wall-clock bound for the resume turn: ``HERMES_CRON_RESUME_TIMEOUT`` seconds,
    clamped to [1, 3600] so a typo can neither disable the bound nor outlast the hour
    this rung exists to prevent."""
    raw = (cron_env_setting(RESUME_DEADLINE_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if 1.0 <= value <= 3600.0:
            return value
    return RESUME_DEADLINE_DEFAULT_SECONDS


class _ResumeTurnAgent:
    """Attribute-delegating view that pins one pure transcript resume turn.

    Its ``run_conversation`` binds the completed transcript as ``conversation_history``
    (the model sees the finished tool results and can only summarize — nothing is
    re-dispatched). No title seed is passed: cron agents are in ``_UNTITLED_PLATFORMS``
    (``agent/turn_context.py``), so turn-start auto-titling never runs on either turn,
    and the scheduler titles the cron session after the run
    (``cron/scheduler.py::_finalize_cron_session``). ``hard_interrupt`` is declared on
    the class rather than left to ``__getattr__`` because
    ``agent/interrupt_compat.py`` feature-detects the hard ABI with
    ``inspect.getattr_static`` and would silently downgrade the resume deadline to a
    soft ``interrupt()`` otherwise. Every other attribute — activity summary, interrupt,
    session id, close — reaches the real agent, so the watchdog, the fire-claim abort
    path, and teardown keep operating on one agent."""

    __slots__ = ("_agent", "_history")

    def __init__(self, agent: Any, history: list):
        self._agent = agent
        self._history = history

    def run_conversation(self, message, task_id=None):
        return self._agent.run_conversation(
            message, task_id=task_id, conversation_history=self._history
        )

    def hard_interrupt(
        self, message: Optional[str] = None, *, tool_reason: Optional[str] = None
    ):
        # Agents predating the hard ABI keep the pre-fix behavior: soft interrupt().
        hard = getattr(self._agent, "hard_interrupt", None)
        if callable(hard):
            return hard(message, tool_reason=tool_reason)
        return self._agent.interrupt(message)

    def __getattr__(self, name):
        return getattr(self._agent, name)


def _default_run_turn(
    agent, message, job, job_id, job_name, task_id, cancel_event, worker_state
):
    # Deferred import: cron.scheduler imports this module at module scope.
    from cron.scheduler import _run_agent_with_watchdog

    return _run_agent_with_watchdog(
        agent,
        message,
        job,
        job_id,
        job_name,
        task_id,
        cancel_event,
        worker_state=worker_state,
    )


def _run_turn_bounded(
    agent,
    job,
    job_id,
    job_name,
    task_id,
    cancel_event,
    worker_state,
    run_turn: Callable,
) -> Optional[dict]:
    """Run the resume turn under a hard wall-clock bound. Returns the turn's result, or
    None when the bound expired (a hard interrupt was requested; the shared inactivity
    watchdog stays armed underneath as the second guard)."""
    limit_s = resume_deadline_seconds()
    expired = threading.Event()

    def _expire() -> None:
        expired.set()
        logger.warning(
            "Job '%s': auto-resume turn exceeded its %.0fs wall-clock bound; "
            "hard-interrupting",
            job_name,
            limit_s,
        )
        from agent.interrupt_compat import request_hard_interrupt

        with contextlib.suppress(Exception):
            request_hard_interrupt(
                agent,
                "Cron auto-resume deadline",
                tool_reason="cron auto-resume deadline",
            )

    timer = threading.Timer(limit_s, _expire)
    timer.daemon = True
    timer.start()
    try:
        result = run_turn(
            agent,
            RESUME_MESSAGE,
            job,
            job_id,
            job_name,
            task_id,
            cancel_event,
            worker_state=worker_state,
        )
    finally:
        timer.cancel()
    return None if expired.is_set() else result


def resume_after_pending_tool_result(
    agent,
    result: dict,
    job: dict,
    job_id: str,
    job_name: str,
    task_id: str,
    cancel_event,
    worker_state,
    AIAgent,
    run_turn: Optional[Callable] = None,
):
    """One auto-resume rung for a cron fire whose turn died silent. Returns the
    ``(result, final_response)`` pair the scheduler's ``_run_once`` must produce.

    Not the silent-stop class, persistence-flagged, or the cap already spent → book
    exactly as today (the verdict raises for failed results, which is how cron books
    the failure). Silent-stop class → replay the transcript with one ``continue``;
    final text arrives → deliver it under ``RESUME_WARNING_LINE`` and book ok; anything
    else (silent again, timed out, resume turn raised) → book the original failure."""
    from cron.scheduler import _final_response_from_result

    def _book_original_failure():
        # Always raises for this result class, exactly as it did before this rung.
        return _final_response_from_result(result, job_id, job_name, AIAgent)

    if not is_pending_tool_result(result) or job.get(RESUME_ATTEMPTED_FLAG):
        return result, _book_original_failure()
    if getattr(agent, "_incremental_persistence_failed", False):
        # The persistence-failed variant of the silent stop: turn_finalizer re-minted
        # ``session_persistence_failed`` as ``pending_tool_result`` (module docstring).
        # The transcript is not canonical, so a resume is neither safe nor useful, and
        # persistence/disk has a settled disposition — book exactly as today.
        logger.warning(
            "Job '%s': silent stop on a turn whose session persistence failed; "
            "not auto-resuming (persistence/disk has a settled disposition)",
            job_name,
        )
        return result, _book_original_failure()
    job[RESUME_ATTEMPTED_FLAG] = (
        True  # hard cap: one resume per fire, before anything else
    )
    history = result.get("messages")
    if not isinstance(history, list) or not history:
        logger.warning(
            "Job '%s': silent stop with no transcript to resume; booking as-is",
            job_name,
        )
        return result, _book_original_failure()

    logger.warning(
        "Job '%s': silent stop (%s) — auto-resuming the transcript once with '%s'; "
        "zero tool calls will be re-executed",
        job_name,
        PENDING_TOOL_RESULT,
        RESUME_MESSAGE,
    )
    resume_agent = _ResumeTurnAgent(agent, history)
    try:
        resume = _run_turn_bounded(
            resume_agent,
            job,
            job_id,
            job_name,
            task_id,
            cancel_event,
            worker_state,
            run_turn or _default_run_turn,
        )
    except Exception as exc:
        logger.warning(
            "Job '%s': auto-resume turn failed (%s: %s); booking the original "
            "silent-stop failure",
            job_name,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        return result, _book_original_failure()
    if resume is None:  # wall-clock bound expired; the interrupt could not land in time
        return result, _book_original_failure()

    from cron.engine_wake import EngineWakePendingError

    try:
        final_response = _final_response_from_result(resume, job_id, job_name, AIAgent)
    except EngineWakePendingError as exc:
        # The outer wake ladder retries by re-sending the WHOLE prompt, which would
        # re-execute this run's tools. The run already executed tools: book the failure.
        raise RuntimeError(str(exc)) from None
    if not final_response:
        # Advisory-empty resume follows the cron silence doctrine: ok, silent, no
        # warning delivered (a warning nobody asked for is noise on an empty report).
        return resume, ""
    resume["cron_auto_resume"] = True
    logger.warning(
        "Job '%s': auto-resume produced a final response; booking ok with a "
        "warning line",
        job_name,
    )
    return resume, f"{RESUME_WARNING_LINE}\n\n{final_response}"
