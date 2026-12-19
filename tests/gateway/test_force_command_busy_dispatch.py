"""``/force`` dispatches mid-run while ``/model`` stays busy-rejected (t_79075937).

A dead model is the mid-run state: the stuck turn holds the session, and the one command that
recovers it — switching the model — is refused as busy. ``/force`` is the recovery twin:
registered with ``busy_policy="dispatch"`` and listed in ``run_busy._PLAIN_COMMANDS``, so the
dispatcher runs its handler while the dead turn still owns the session. ``/model`` keeps its
busy rejection: switching models mid-flight rebuilds the adapter while its owner runs, which
stays the busy path's call.
"""

import pytest

from agent.i18n import t
from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from hermes_cli.commands import resolve_command


def _runner():
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner._resolve_profile_home_for_source = lambda _source: None
    runner._session_key_for_source = lambda _source: "k"
    runner._evict_cached_agent = lambda _key: None
    return runner


def _event(text):
    source = SessionSource(platform=Platform.TELEGRAM, user_id="u", user_name="u",
                           chat_id="c", chat_type="dm")
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id="m")


@pytest.mark.asyncio
async def test_force_dispatches_while_the_agent_is_busy():
    opened = []

    async def _force(event):
        opened.append(event)
        return "picker-opened"

    runner = _runner()
    runner._handle_force_command = _force
    event = _event("/force")

    reply = await runner._dispatch_busy_slash_command(event, resolve_command("force"), "k", event.source)

    assert len(opened) == 1, "/force must reach its handler while a turn is running"
    assert reply == "picker-opened"


@pytest.mark.asyncio
async def test_model_still_busy_rejected():
    async def _never(_event):
        raise AssertionError("busy dispatch must not run the /model handler mid-turn")

    runner = _runner()
    runner._handle_model_command = _never
    event = _event("/model gpt-5.1")

    reply = await runner._dispatch_busy_slash_command(event, resolve_command("model"), "k", event.source)

    assert reply == t("gateway.busy.reject_model")
