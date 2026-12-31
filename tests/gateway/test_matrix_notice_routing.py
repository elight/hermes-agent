"""Machine text must not start agent turns on Matrix.

Regression source: two agents sharing a DM answered each other's "Model fallback" notices and
"Understood. No new request" replies for hours, one full-context model turn per message.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.system_notices import system_notice_metadata

ME, PEER, OWNER, HUMAN = (f"@{n}:example.org" for n in ("ops", "pm", "evan", "alice"))
ROOM, NOTICES = "!room1:example.org", "!notices:example.org"


@pytest.fixture(autouse=True)
def _hermetic_matrix_env(monkeypatch):
    for var in ("REQUIRE_MENTION", "THREAD_REQUIRE_MENTION", "ROOM_MENTION_WAKE", "NOTICE_ROOM", "ALLOWED_USERS",
                "ALLOWED_ROOMS", "AGENT_USER_IDS", "DELIVER_NON_CONVERSATIONAL", "PROCESS_NOTICES"):
        monkeypatch.delenv(f"MATRIX_{var}", raising=False)


def _adapter(**extra):
    from plugins.platforms.matrix.adapter import MatrixAdapter
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_test_token", extra={
        "homeserver": "https://matrix.example.org", "user_id": ME, "bot_users": [PEER],
        "authority_user_id": OWNER, **extra}))
    adapter._text_batch_delay_seconds = 0
    adapter._startup_ts = time.time() - 10
    adapter.handle_message = AsyncMock()
    adapter._client = MagicMock()
    adapter._send_room_message = AsyncMock(return_value="$sent")
    return adapter


def _heard(adapter, body, sender=PEER, *, dm=False, room=ROOM, thread=None, msgtype="m.text", **content):
    adapter._dm_rooms[room] = dm
    payload = {"msgtype": msgtype, "body": body, **content}
    if thread:
        payload["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread}
    event = SimpleNamespace(room_id=room, sender=sender, event_id=f"$e{time.monotonic_ns()}",
                            timestamp=int(time.time() * 1000), content=payload)
    adapter.handle_message.reset_mock()
    asyncio.run(adapter._on_room_message(event))
    return adapter.handle_message.await_count == 1


# ── what a peer agent can and cannot do ─────────────────────────────────────

@pytest.mark.parametrize("body", [
    "Understood. No new request or alert.",
    "⚠️ Model fallback: a via b could not respond; using c via d.",
    "💭 Hindsight — recalled 3 memories",
    "⚡ Stopped. You can continue this session.",
    "/stop", "/new", "!stop",
])
def test_the_dm_loop_is_dead(body):
    assert not _heard(_adapter(), body, dm=True)


@pytest.mark.parametrize("dm", [True, False])
def test_peer_wakes_us_only_by_direct_mention(dm):
    adapter = _adapter()
    assert _heard(adapter, f"{ME} please check the disk", dm=dm)
    assert _heard(adapter, "ops: check the disk", dm=dm, **{"m.mentions": {"user_ids": [ME]}})
    assert not _heard(adapter, "ops please check the disk", dm=dm)
    assert not _heard(adapter, "@rorschach:example.org check the disk", dm=dm)


def test_thread_membership_does_not_let_a_peer_in():
    adapter = _adapter(thread_require_mention=False)
    asyncio.run(adapter._threads.mark_async("$root"))
    assert not _heard(adapter, "Understood.", thread="$root")
    assert _heard(adapter, f"{ME} your turn", thread="$root")


@pytest.mark.parametrize("dm", [True, False])
def test_peer_room_mention_is_ignored(dm):
    assert not _heard(_adapter(), "@room heads up", dm=dm, **{"m.mentions": {"room": True}})


def test_free_response_room_does_not_let_a_peer_in():
    assert not _heard(_adapter(free_response_rooms=[ROOM]), "Understood.")


def test_quoting_our_mention_is_not_a_mention():
    adapter = _adapter()
    assert not _heard(adapter, f"> <{ME}> earlier text\n\nUnderstood.", dm=True)
    assert not _heard(adapter, "Understood.", dm=True,
                      formatted_body=f'<mx-reply><a href="https://matrix.to/#/{ME}">ops</a></mx-reply>Understood.')


def test_longer_id_is_not_our_id():
    assert not _heard(_adapter(), "@ops:example.org.evil.net hello", dm=True)
    assert _heard(_adapter(), "Ask @ops:example.org.", dm=True)


@pytest.mark.parametrize("command", ["/stop", "!stop", "/new now"])
def test_peer_command_is_refused_even_with_a_mention(command):
    assert not _heard(_adapter(), f"{ME} {command}", dm=True)


def test_peer_may_mention_us_about_a_path():
    assert _heard(_adapter(), f"{ME} /mnt/data is full", dm=True)


def test_peer_attachment_needs_a_mention_too():
    adapter = _adapter()
    adapter._handle_media_message = AsyncMock()
    _heard(adapter, "graph.png", dm=True, msgtype="m.image", url="mxc://example.org/x")
    adapter._handle_media_message.assert_not_awaited()


def test_peer_reaction_never_starts_a_turn():
    adapter = _adapter(reaction_triggers=["👍"])
    adapter._reaction_origin = AsyncMock(return_value=(ME, "$root"))
    adapter._dm_rooms[ROOM] = False
    for sender, turns in ((PEER, 0), (OWNER, 1)):
        adapter.handle_message.reset_mock()
        asyncio.run(adapter._route_reaction_as_input(f"$r{turns}", ROOM, "$root", "👍", sender, time.time()))
        assert adapter.handle_message.await_count == turns, sender


# ── people are unaffected ───────────────────────────────────────────────────

def test_people_are_heard_as_before():
    adapter = _adapter()
    assert _heard(adapter, "hello", HUMAN, dm=True)
    assert _heard(adapter, "/stop", OWNER, dm=True)
    adapter = _adapter()  # the first one has cached this room as a DM
    assert not _heard(adapter, "hello", HUMAN)
    assert _heard(adapter, f"{ME} hello", HUMAN)


def test_room_mention_belongs_to_the_owner():
    everyone = {"m.mentions": {"room": True}}
    assert _heard(_adapter(), "@room status?", OWNER, **everyone)
    assert not _heard(_adapter(), "@room status?", HUMAN, **everyone)


def test_without_peers_nothing_changes():
    adapter = _adapter(bot_users=[])
    assert _heard(adapter, "Understood.", PEER, dm=True)
    assert _heard(adapter, "@room status?", HUMAN, **{"m.mentions": {"room": True}})


# ── the notice room ─────────────────────────────────────────────────────────

def _sent(adapter):
    return [(c.args[0], c.args[1]) for c in adapter._send_room_message.await_args_list]


def _notice(adapter, text="⚠️ Model fallback", **meta):
    return asyncio.run(adapter.send(ROOM, text, reply_to="$q", metadata=system_notice_metadata(meta or None, adapter)))


def test_notice_goes_to_the_notice_room_only():
    adapter = _adapter(notice_room=NOTICES)
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(display_name="Requests"))
    result = _notice(adapter, f"⚠️ Model fallback for {PEER}", thread_id="$root")
    assert result.success and result.message_id is None
    [(room, content)] = _sent(adapter)
    assert room == NOTICES
    assert content["msgtype"] == "m.notice"
    assert content["body"].startswith("[ops · Requests] ⚠️ Model fallback")
    assert "m.mentions" not in content and "m.relates_to" not in content


def test_lifecycle_family_is_routed_not_dropped():
    adapter = _adapter(notice_room=NOTICES)
    asyncio.run(adapter.send(ROOM, "♻️ Gateway restarted successfully"))
    assert [room for room, _ in _sent(adapter)] == [NOTICES]


def test_failed_notice_never_falls_back_to_the_conversation(caplog):
    adapter = _adapter(notice_room=NOTICES)
    adapter._send_room_message = AsyncMock(side_effect=RuntimeError("forbidden"))
    assert _notice(adapter).success
    assert {room for room, _ in _sent(adapter)} == {NOTICES}
    assert "Model fallback" in caplog.text


def test_replies_stay_in_the_conversation():
    adapter = _adapter(notice_room=NOTICES)
    asyncio.run(adapter.send(ROOM, "The disk is full.", metadata={"notify": True}))
    [(room, content)] = _sent(adapter)
    assert (room, content["msgtype"]) == (ROOM, "m.text")


def test_without_a_notice_room_notices_stay_put():
    adapter = _adapter()
    assert system_notice_metadata(None, adapter) is None
    _notice(adapter)
    assert [room for room, _ in _sent(adapter)] == [ROOM]


@pytest.mark.parametrize("sender", [OWNER, HUMAN, PEER])
def test_nothing_is_heard_in_the_notice_room(sender):
    adapter = _adapter(notice_room=NOTICES)
    assert not _heard(adapter, f"{ME} hello", sender, room=NOTICES)
    assert not _heard(adapter, "@room hello", sender, room=NOTICES, **{"m.mentions": {"room": True}})


# ── gateway wiring ──────────────────────────────────────────────────────────

def test_agent_status_is_routed():
    from gateway.run import _send_or_update_status_coro
    adapter = _adapter(notice_room=NOTICES)
    asyncio.run(_send_or_update_status_coro(adapter, ROOM, "warn", "⚠️ Model fallback", {"thread_id": "$t"}))
    assert [room for room, _ in _sent(adapter)] == [NOTICES]


@pytest.mark.parametrize("notice_room, from_bot, expected", [
    (NOTICES, True, [NOTICES]), (NOTICES, False, [NOTICES]), ("", True, []), ("", False, [ROOM])])
def test_platform_notice_reaches_the_room_but_never_a_bot(notice_room, from_bot, expected):
    from gateway.run_notifications import GatewayNotificationsMixin as Mixin
    adapter = _adapter(notice_room=notice_room)
    runner = SimpleNamespace(config=None, _delivery_adapter_for=lambda _s: adapter,
                             _thread_metadata_for_source=lambda _s: None)
    source = SimpleNamespace(platform=Platform.MATRIX, chat_id=ROOM, user_id=PEER, is_bot=from_bot)
    asyncio.run(Mixin._deliver_platform_notice(runner, source, "no home channel"))
    assert [room for room, _ in _sent(adapter)] == expected


# ── failed turns ────────────────────────────────────────────────────────────

FAILED = {"failed": True, "final_response": "", "error": "boom", "api_calls": 1, "messages": [], "history_offset": 0}
SILENT = {"final_response": "[SILENT]", "completed": True, "api_calls": 1, "messages": [], "history_offset": 0}
EMPTY = {"final_response": "(empty)", "model": "m", "api_calls": 2, "messages": [], "history_offset": 0}
ANSWER = {"final_response": "The disk is full.", "completed": True, "api_calls": 1, "messages": [], "history_offset": 0}


def _run_turn(monkeypatch, tmp_path, outcome, *, notice_room=NOTICES, is_bot=False):
    """One whole Matrix turn, from inbound event to reaction, around a stubbed agent run."""
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    from tests.gateway.test_duplicate_user_message import _bootstrap

    runner = _bootstrap(monkeypatch, tmp_path)
    adapter = _adapter(notice_room=notice_room)
    runner.adapters = {Platform.MATRIX: adapter}
    runner._deliver_platform_notice = AsyncMock()  # the first-contact "no home channel" hint
    runner._run_agent = AsyncMock(**({"side_effect": outcome} if isinstance(outcome, Exception)
                                     else {"return_value": dict(outcome)}))
    adapter.set_message_handler(runner._handle_message)
    adapter._send_reaction = AsyncMock(return_value="$r")
    adapter.send_typing = adapter.stop_typing = AsyncMock()
    event = MessageEvent(text="why is it slow?", message_id="$q", source=SessionSource(
        platform=Platform.MATRIX, chat_id=ROOM, chat_type="dm", user_id=PEER if is_bot else HUMAN, is_bot=is_bot))
    asyncio.run(adapter._process_message_background(event, "agent:main:matrix:dm:room1"))
    assert runner._run_agent.await_count == 1
    return [room for room, _ in _sent(adapter)], [c.args[2] for c in adapter._send_reaction.await_args_list][-1]


@pytest.mark.parametrize("outcome", [FAILED, SILENT, EMPTY, RuntimeError("boom")],
                         ids=["failed", "silence marker", "empty", "exception"])
def test_failed_turn_goes_to_the_notice_room_and_marks_the_message(monkeypatch, tmp_path, outcome):
    assert _run_turn(monkeypatch, tmp_path, outcome) == ([NOTICES], "❌")


@pytest.mark.parametrize("outcome", [FAILED, RuntimeError("boom")], ids=["failed", "exception"])
def test_failed_turn_stays_put_without_a_notice_room(monkeypatch, tmp_path, outcome):
    assert _run_turn(monkeypatch, tmp_path, outcome, notice_room="")[0] == [ROOM]


@pytest.mark.parametrize("outcome", [FAILED, RuntimeError("boom")], ids=["failed", "exception"])
def test_failure_on_a_peers_message_is_visible_but_not_to_the_peer(monkeypatch, tmp_path, outcome):
    assert _run_turn(monkeypatch, tmp_path, outcome, is_bot=True)[0] == [NOTICES]


def test_an_answer_still_goes_to_the_conversation(monkeypatch, tmp_path):
    assert _run_turn(monkeypatch, tmp_path, ANSWER) == ([ROOM], "✅")


def test_adapter_level_failure_is_routed():
    adapter = _adapter(notice_room=NOTICES)
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    event = MessageEvent(text="x", message_id="$q", source=SessionSource(
        platform=Platform.MATRIX, chat_id=ROOM, chat_type="dm", user_id=HUMAN))
    asyncio.run(adapter._notify_turn_error(event, RuntimeError("boom")))
    assert [room for room, _ in _sent(adapter)] == [NOTICES]


def test_failed_turn_before_a_queued_follow_up_is_routed():
    from gateway.run_turn import GatewayTurnMixin
    adapter = _adapter(notice_room=NOTICES)
    runner = MagicMock()
    runner._delivery_adapter_for = lambda _s: adapter
    runner._is_intentional_silence = lambda *_a: False
    runner._run_agent_stream_confirmed_final_delivery = lambda *_a, **_k: False
    runner._record_room_silence_decision = runner._deliver_queued_first_response = AsyncMock()
    runner._pop_post_delivery_callback = lambda *_a: None
    ctx = MagicMock(mute_notification_reply=False, stream_consumer_holder=[None])
    ctx.source = SimpleNamespace(platform=Platform.MATRIX, chat_id=ROOM)
    result = {"failed": True, "final_response": "⚠️ Something went wrong"}
    asyncio.run(GatewayTurnMixin._run_agent_deliver_first_response(runner, ctx, adapter, result, result, None))
    assert [room for room, _ in _sent(adapter)] == [NOTICES]
    assert result["failure_diverted"] is True  # the completion path must not send it again
