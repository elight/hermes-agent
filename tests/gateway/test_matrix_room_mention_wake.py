"""Tests for the inbound room-wide @room gate (``room_mention_wake`` / MATRIX_ROOM_MENTION_WAKE).

Element's ``@room`` sets MSC3952 ``m.mentions: {"room": true}`` and no per-user entry, so the
per-bot mention check never fires for it. Opting a profile in makes that flag wake the bot;
with the flag off behaviour is unchanged (the room flag stays ignored inbound).
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig


def _make_adapter(room_mention_wake=None):
    from plugins.platforms.matrix.adapter import MatrixAdapter

    extra = {"homeserver": "https://matrix.example.org", "user_id": "@hermes:example.org"}
    if room_mention_wake is not None:
        extra["room_mention_wake"] = room_mention_wake
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_test", extra=extra))
    adapter._text_batch_delay_seconds = 0
    adapter.handle_message = AsyncMock()
    adapter._startup_ts = time.time() - 10  # past the startup grace filter
    return adapter


def _make_event(body, room_mention=None, room_id="!room1:example.org", sender="@alice:example.org"):
    content = {"body": body, "msgtype": "m.text"}
    if room_mention is not None:
        content["m.mentions"] = {"room": room_mention}
    return SimpleNamespace(
        sender=sender, event_id="$evt1", room_id=room_id,
        timestamp=int(time.time() * 1000), content=content,
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("MATRIX_REQUIRE_MENTION", "MATRIX_FREE_RESPONSE_ROOMS", "MATRIX_AUTO_THREAD",
                "MATRIX_ROOM_MENTION_WAKE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")


@pytest.mark.asyncio
async def test_room_flag_ignored_by_default():
    """Default off: an @room message is still dropped under require_mention (unchanged behaviour)."""
    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("everyone look at this", room_mention=True))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_flag_wakes_when_opted_in():
    """extra room_mention_wake=true (config.yaml per profile): @room wakes the bot, body intact."""
    adapter = _make_adapter(room_mention_wake=True)
    await adapter._on_room_message(_make_event("everyone look at this", room_mention=True))
    adapter.handle_message.assert_awaited_once()
    msg = adapter.handle_message.await_args.args[0]
    assert msg.text == "everyone look at this"


@pytest.mark.asyncio
async def test_env_var_wakes_when_set(monkeypatch):
    monkeypatch.setenv("MATRIX_ROOM_MENTION_WAKE", "true")
    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("status check for everyone", room_mention=True))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_room_flag_false_still_ignored_when_opted_in():
    """Only the true flag counts; ``{"room": false}`` must not wake."""
    adapter = _make_adapter(room_mention_wake=True)
    await adapter._on_room_message(_make_event("plain message", room_mention=False))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_mentions_never_crashes():
    """A non-dict m.mentions (spec-violating sender) stays handled without waking on room."""
    adapter = _make_adapter(room_mention_wake=True)
    event = _make_event("weird sender")
    event.content["m.mentions"] = ["@hermes:example.org"]  # list, not dict
    await adapter._on_room_message(event)
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_room_flag_no_cross_room_leak():
    """Wake is per-event content; opted-in adapter still drops plain messages in the same room."""
    adapter = _make_adapter(room_mention_wake=True)
    await adapter._on_room_message(_make_event("quiet message, no mention"))
    adapter.handle_message.assert_not_awaited()


def test_yaml_bridge_carries_room_mention_wake():
    """config.yaml ``matrix: room_mention_wake: true`` bridges to MATRIX_ROOM_MENTION_WAKE."""
    from plugins.platforms.matrix.adapter import _apply_yaml_config

    config = {"room_mention_wake": True}
    assert _apply_yaml_config({"matrix": config}, config) == config
