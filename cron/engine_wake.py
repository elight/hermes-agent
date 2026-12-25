"""In-run retry for cron fires whose request was never dispatched because the
serving engine was stopped (sleeping / starting / restarting).

Incident (kanban t_dec50558): the nightly AI scout (cron job e8270f2f031b) fired
2026-11-22 03:11 EST against llmbox's Strata engine after a night of restart
trouble (restart thrash 00:31->01:19 EST; it came ready 01:19:52 and :8090
answered 200). The engine's wake path
refused the request WITHOUT ever sending it, and the refusal text arrived
verbatim as ``result["error"]``;
``cron.scheduler._final_response_from_result`` raised the same bare
``RuntimeError`` as for a genuine "agent reported failure", so the nightly run
booked a hard failure with no retry. The triage pass that morning cataloged the
same-night family: ``RuntimeError: the engine stopped while this request waited;
it was not sent; the next request restarts it`` (AI scout) and ``RuntimeError:
HTTP 503: gpud is asleep; gpu.sh wake resumes normal operation`` ([redde-notify]
Evening wrap-up, job 7a0987e547bf).

Contract here:
- ``EngineWakePendingError`` (a ``RuntimeError`` subclass, so every existing
  handler keeps booking failures) marks the "not sent because the engine was
  waking" condition, distinct from "the agent reported failure";
- the scheduler retries in-run on ``RETRY_DELAYS_SECONDS`` backoff and only
  books a failure once the ladder is exhausted;
- retries are on unless ``cron.retry_engine_wake`` is literally false (same
  convention as ``cron.retry_unreachable``);
- an exhausted engine-wake failure also feeds the existing cross-run 5/15/30
  unreachable ladder (see ``cron.unreachable_retry``): an in-run ladder of
  minutes cannot cover a multi-tick restart thrash like the incident's 48
  minutes.

The wire texts below are matched by phrase, not by exception class: they are
emitted by the serving layer (the engine supervisor's wake path and gpud's
sleep gate — see llmbox ``tools/gpud.py`` sleep refusal), so Hermes sees them
as the provider's error string, never as a typed local error. Sources cited
from the incident artifacts themselves (``cron/output/e8270f2f031b/
2026-11-22_03-11-27.md`` lines 666-674).
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# How long the agent sat out between in-run re-attempts. Chosen against the
# incident's shape: a plain sleep->wake takes 1-3 minutes (engine load), so the
# ladder spans ~7 minutes of waking before giving up on the run.
RETRY_DELAYS_SECONDS = (60, 120, 240)

# Lowercased phrases identifying "the request was refused before dispatch and
# the next request may find the engine up". Kept narrow on purpose; near-misses
# like a gateway's "message was not sent; retry once the session is ready"
# (a client-side session state, not an engine wake) must NOT match.
_ENGINE_WAKE_NEEDLES = (
    # Strata engine wake path: engine stopped mid-wait; request never sent.
    "engine stopped while this request waited",
    "the next request restarts it",
    # gpud sleep gate 503: refused before dispatch while asleep.
    "gpud is asleep",
)


class EngineWakePendingError(RuntimeError):
    """The run's request was never dispatched because the serving engine was
    stopped (asleep / starting / restarting). RuntimeErrors all the way down:
    if nothing retries it, the failure books exactly like the old generic one.
    """


def looks_like_engine_wake_pending(error_text: object) -> bool:
    """True when provider error text is a known engine-wake/sleep refusal."""
    if not error_text:
        return False
    text = str(error_text).lower()
    return any(needle in text for needle in _ENGINE_WAKE_NEEDLES)


def run_executed_nothing(result: dict) -> bool:
    """True when the failed run provably ran nothing: no tool executed and no
    tool was even requested. The in-run retry re-sends the whole prompt, so a
    run that already side-effected must never be re-run (this mirrors the
    zero-API-call gate on the cross-run ladder)."""
    messages = result.get("messages")
    if not isinstance(messages, list):
        # No visible transcript: treat as "something may have run".
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool" or msg.get("tool_calls"):
            return False
    return True


def engine_wake_retry_enabled(cfg: dict) -> bool:
    """In-run engine-wake retry is ON unless ``cron.retry_engine_wake`` is
    literally false."""
    cron_cfg = (cfg or {}).get("cron")
    return (
        not isinstance(cron_cfg, dict)
        or cron_cfg.get("retry_engine_wake", True) is not False
    )


def run_with_engine_wake_retry(
    run_once: Callable[[], object],
    *,
    enabled: bool,
    job_name: str,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Optional[Callable[[], bool]] = None,
) -> object:
    """Call ``run_once()``; when it raises :class:`EngineWakePendingError`,
    back off along ``RETRY_DELAYS_SECONDS`` and re-run, up to
    ``len(RETRY_DELAYS_SECONDS)`` times. Only after the ladder is exhausted (or
    disabled, or the run was cancelled) does the error escape to book the
    failure; the exhausted raise says how many in-run retries burned so the
    cron output shows the retries happened.

    ``run_once`` must be safe to call again: the whole agent turn is re-run
    (nothing was dispatched on the failed attempt, and
    ``run_executed_nothing`` guarantees nothing side-effected).
    """
    attempt = 0
    while True:
        try:
            return run_once()
        except EngineWakePendingError as exc:
            stopped = should_stop is not None and bool(should_stop())
            if not enabled or stopped or attempt >= len(RETRY_DELAYS_SECONDS):
                if attempt:
                    raise EngineWakePendingError(
                        f"{exc} — retried {attempt} time(s) in-run with "
                        f"backoff; the engine never resumed"
                    ) from exc
                raise
            delay = RETRY_DELAYS_SECONDS[attempt]
            attempt += 1
            logger.warning(
                "Job '%s': serving engine was waking and the request was never "
                "dispatched (%s) — retrying in %ss (in-run retry %d/%d)",
                job_name,
                exc,
                delay,
                attempt,
                len(RETRY_DELAYS_SECONDS),
            )
            sleep(delay)
