"""A chat turn its own gateway's stop/restart killed delivers a visible notice (t_d73cf27e).

2026-12-07: a systemd stop drained 0 s (old default), the shutdown watchdog hard-exited, and every
killed Matrix turn left only a 💭 status edit — no answer, no notice. Two rules pin the fix:

1. ``_normalize_empty_agent_response`` — the interrupted-with-work branch — returns the same named
   notice the canonical settlement commits when the turn's cause is a gateway stop/restart. A
   user's own Stop keeps its historical silence.
2. The notice rides the normal reply send, so ``display.suppress_warning_notifications`` cannot
   hide it: even with suppression on, the killed human turn's chat receives exactly one visible
   message. Suppression hides chatter, not an answer-replacement.
"""
import pytest
from unittest.mock import AsyncMock

from gateway.run import _normalize_empty_agent_response
from gateway.session_settlement_recovery import RESTART_INTERRUPT_NOTICE, SHUTDOWN_INTERRUPT_NOTICE
from hermes_constants import get_hermes_home
from tests.gateway.test_gateway_silence_tokens import _runner
from tests.gateway.test_platform_allow_silence import _event, _live, _write
from tests.gateway.test_silence_warning_suppression import GLOBAL, _source


def _killed(cause, **changes):
    return {"final_response": "", "failed": False, "api_calls": 3, "messages": [],
            "interrupted": True, "interrupt_message": cause, **changes}


@pytest.mark.parametrize(("cause", "notice"), [
    ("Gateway restarting", RESTART_INTERRUPT_NOTICE),
    ("Gateway shutting down", SHUTDOWN_INTERRUPT_NOTICE),
])
def test_gateway_stop_interrupt_with_work_delivers_the_named_notice(cause, notice):
    assert _normalize_empty_agent_response(_killed(cause), "") == notice


@pytest.mark.parametrize("result", [
    {"interrupted": True, "api_calls": 3},  # user Stop: no recorded cause
    {"interrupted": True, "api_calls": 3, "interrupt_message": "User requested stop"},
])
def test_a_user_stop_keeps_its_historical_silence(result):
    assert _normalize_empty_agent_response(result, "") == ""


def test_a_partial_answer_survives_and_never_gains_a_second_notice():
    """The notice only replaces an empty final; a turn with text keeps its text (one message)."""
    assert _normalize_empty_agent_response(_killed("Gateway shutting down"), "partial answer") == "partial answer"


def test_never_ran_interrupt_still_uses_the_retry_hint():
    from agent.i18n import t
    result = {**_killed("Gateway restarting"), "api_calls": 0}
    assert _normalize_empty_agent_response(result, "") == t("gateway.errors.interrupted_before_start")


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["Gateway restarting", "Gateway shutting down"])
async def test_killed_turn_notice_reaches_the_chat_under_warning_suppression(monkeypatch, tmp_path, cause):
    """The whole point of the incident: ops matrix sets suppress_warning_notifications: true.
    The notice is reply text, so the suppression boundary never sees it."""
    _write(get_hermes_home(), GLOBAL)
    runner = _runner(monkeypatch, tmp_path)
    runner._run_agent = AsyncMock(return_value=_killed(cause))

    reply = await _live(runner, _event(_source("whatsapp"), reply_expected=True), _killed(cause))

    assert reply == (RESTART_INTERRUPT_NOTICE if cause == "Gateway restarting"
                     else SHUTDOWN_INTERRUPT_NOTICE)
