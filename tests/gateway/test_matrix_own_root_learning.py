"""Own-top-level-post thread learning outside the REQUESTS room (t_065746af).

The owner bypass (t_ed217eb1) fires on ``in_bot_thread`` — the thread root must
be in the participation tracker. Outside the REQUESTS room the tracker only
learned a root once the thread had been HEARD once (or via ``create_handoff_thread``),
so in ALERTS/ALL a bot's top-level post started a thread the bot itself did not
"participate in": the authority's FIRST un-@'d reply-in-thread died at the
require_mention gate and only the second reply woke the seat.

Fix contract: the /sync echo of an own-account send marks its root in every
hearing room while ``thread_require_mention`` is ON, so the first reply is
heard. Loop safety: membership exempts everyone from require_mention, so the
marking is gated on the flag — with it OFF (the polarity that would let peer
bots reply un-@'d inside our threads) NO new root is learned and non-authority
senders behave exactly as before: still dropped, still logged.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig

ROOM = "!alerts:example.org"
OTHER_ROOM = "!other:example.org"
FREE_ROOM = "!free:example.org"
DM_ROOM = "!dm:example.org"
BOT = "@bot:example.org"
AGENT = "@rorschach:example.org"
AUTHORITY = "@evan:example.org"
STRANGER = "@alice:example.org"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """This box's worker shell exports MATRIX_THREAD_REQUIRE_MENTION=true and env
    WINS over config.extra — a suite pinning both flag polarities must scrub it."""
    for name in ("MATRIX_REQUESTS_ROOM_ID", "REQUESTS_EVAN_MXID", "MATRIX_ALLOWED_USERS",
                 "MATRIX_THREAD_REQUIRE_MENTION", "MATRIX_REQUIRE_MENTION",
                 "MATRIX_ALLOWED_ROOMS", "MATRIX_FREE_RESPONSE_ROOMS",
                 "MATRIX_ROOM_MENTION_WAKE", "MATRIX_PROCESS_NOTICES", "MATRIX_SESSION_SCOPE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("plugins.platforms.matrix.echo_guard.get_hermes_home", lambda: tmp_path)


def _make_adapter(**extra):
    """Adapter wired just deep enough to exercise ``_resolve_message_context``."""
    from plugins.platforms.matrix.adapter import MatrixAdapter

    extra.setdefault("homeserver", "https://matrix.example.org")
    extra.setdefault("user_id", BOT)
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_test", extra=extra))
    adapter._user_id = BOT
    adapter._is_dm_room = AsyncMock(return_value=False)
    adapter._resolve_room_identity = AsyncMock(
        return_value=SimpleNamespace(display_name="Alerts", room_topic=None, server_name=None))
    adapter._get_display_name = AsyncMock(return_value="Evan")
    adapter._background_read_receipt = MagicMock()
    return adapter


def _mark_thread(adapter, root: str) -> None:
    adapter._threads._threads[root] = None  # membership only; never touches disk


def _thread_relates(root: str) -> dict:
    return {"rel_type": "m.thread", "event_id": root}


def _text(body: str, *, mentions_self: bool = False) -> dict:
    content = {"msgtype": "m.text", "body": body}
    if mentions_self:
        content["m.mentions"] = {"user_ids": [BOT]}
    return content


def _echo(event_id: str, *, room: str = ROOM, content: dict | None = None, sender: str = BOT):
    """A /sync timeline echo of this account's own send (the self-sender branch)."""
    return SimpleNamespace(room_id=room, sender=sender, event_id=event_id,
                           content=content if content is not None else _text("ALERT: gate is down"))


async def _ctx(adapter, room_id: str, sender: str, body: str, content: dict, relates: dict):
    return await adapter._resolve_message_context(room_id, sender, "$evt1", body, content, relates)


class TestFirstReplyHeard:
    """The card's Done-when, replayed end-to-end through the echo branch."""

    @pytest.mark.asyncio
    async def test_a_authority_first_unmentioned_reply_to_own_post_heard(self):
        """(a) Bot posts top-level in a non-REQUESTS whitelisted room; the echo marks
        the root; the authority's FIRST un-@'d reply-in-thread returns context."""
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$alert"))
        assert "$alert" in adapter._threads
        result = await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$alert"))
        assert result is not None
        assert result[0] == "go"
        assert result[3] == "$alert"

    @pytest.mark.asyncio
    async def test_b_peer_bot_unmentioned_in_own_root_dropped_and_logged(self, caplog):
        """(b) A peer bot replies un-@'d to the same root → still dropped + logged.
        Membership exempts everyone from require_mention, but the shipped
        thread_require_mention gate catches it — the loop stays closed."""
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$alert"))
        with caplog.at_level(logging.DEBUG, logger="plugins.platforms.matrix.adapter"):
            result = await _ctx(adapter, ROOM, AGENT, "peer noise", _text("peer noise"),
                                _thread_relates("$alert"))
        assert result is None
        assert any("thread_require_mention=true" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_non_authority_human_still_dropped_after_learning(self):
        """The mark must not widen WHO is audible: a non-authority human in the
        learned own root dies exactly like the peer bot does."""
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$alert"))
        assert await _ctx(adapter, ROOM, STRANGER, "hi", _text("hi"), _thread_relates("$alert")) is None

    @pytest.mark.asyncio
    async def test_require_mention_false_own_root_same_policy_as_marked_threads(self):
        """require_mention=false + thread_require_mention=true: a learned own root is
        governed by the SAME thread gate main already applies to any marked thread
        (test_matrix_thread_owner_bypass) — authority heard, peer bot dropped."""
        adapter = _make_adapter(require_mention=False, thread_require_mention=True)
        await adapter._on_room_message(_echo("$alert"))
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$alert")) is not None
        assert await _ctx(adapter, ROOM, AGENT, "ping", _text("ping"), _thread_relates("$alert")) is None


class TestNoWideningPolarity:
    """(c) thread_require_mention=false pins today's exact semantics: no new marking,
    no new lane — even for the authority (the first-reply gap deliberately persists
    on this polarity; it is the loop-safety price of letting anyone reply un-@'d)."""

    @pytest.mark.asyncio
    async def test_c_flag_off_no_learning_and_first_reply_still_dies(self):
        adapter = _make_adapter(thread_require_mention=False)
        await adapter._on_room_message(_echo("$alert"))
        assert "$alert" not in adapter._threads
        for sender in (AUTHORITY, AGENT, STRANGER):
            assert await _ctx(adapter, ROOM, sender, "hi", _text("hi"),
                              _thread_relates("$alert")) is None, sender

    @pytest.mark.asyncio
    async def test_c_flag_off_known_threads_unchanged(self):
        """Already-marked threads on this polarity keep hearing everyone, as before."""
        adapter = _make_adapter(thread_require_mention=False)
        _mark_thread(adapter, "$known")
        for sender in (AUTHORITY, AGENT, STRANGER):
            assert await _ctx(adapter, ROOM, sender, "hi", _text("hi"),
                              _thread_relates("$known")) is not None, sender


class TestLearningScope:
    """Churn + blast-radius guards on the general lane."""

    @pytest.mark.asyncio
    async def test_unwhitelisted_room_not_learned(self):
        """A root the room check would drop before the tracker matters is never marked."""
        adapter = _make_adapter(thread_require_mention=True, allowed_rooms=ROOM)
        await adapter._on_room_message(_echo("$x", room=OTHER_ROOM))
        assert "$x" not in adapter._threads

    @pytest.mark.asyncio
    async def test_free_room_not_learned(self):
        adapter = _make_adapter(thread_require_mention=True, free_response_rooms=FREE_ROOM)
        await adapter._on_room_message(_echo("$x", room=FREE_ROOM))
        assert "$x" not in adapter._threads

    @pytest.mark.asyncio
    async def test_dm_not_learned(self):
        """DMs bypass the mention gates: a mark there is pure tracker churn."""
        adapter = _make_adapter(thread_require_mention=True)
        adapter._dm_rooms[DM_ROOM] = True
        await adapter._on_room_message(_echo("$x", room=DM_ROOM))
        assert "$x" not in adapter._threads

    @pytest.mark.asyncio
    async def test_foreign_sender_echo_never_learned(self):
        """Only OUR account's sends root our threads. (The self-sender branch drops
        the event before the ledger runs; pin the end state anyway.)"""
        adapter = _make_adapter(thread_require_mention=True)
        adapter._handle_text_message = AsyncMock()
        await adapter._on_room_message(_echo("$foreign", sender=AGENT))
        assert "$foreign" not in adapter._threads

    @pytest.mark.asyncio
    async def test_own_thread_reply_echo_marks_root_not_reply(self):
        reply = {"msgtype": "m.text", "body": "note",
                 "m.relates_to": {"rel_type": "m.thread", "event_id": "$r0", "is_falling_back": True},
                 "m.in_reply_to": {"event_id": "$r0"}}
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$reply1", content=reply))
        assert "$r0" in adapter._threads and "$reply1" not in adapter._threads

    @pytest.mark.asyncio
    async def test_own_edit_and_reaction_echoes_not_learned(self):
        edit = {"msgtype": "m.text", "body": "* fixed",
                "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig"}}
        reaction = {"msgtype": "m.reaction", "body": "\u2753",
                    "m.relates_to": {"rel_type": "m.annotation", "event_id": "$asked", "key": "\u2753"}}
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$edit", content=edit))
        await adapter._on_room_message(_echo("$re", content=reaction))
        assert not any(x in adapter._threads for x in ("$edit", "$orig", "$re", "$asked"))

    @pytest.mark.asyncio
    async def test_unresolved_user_id_does_not_learn(self):
        """_is_self_sender claims every sender is us until whoami resolves; the
        general lane must never guess ownership from that signal."""
        adapter = _make_adapter(thread_require_mention=True)
        adapter._user_id = ""
        await adapter._on_room_message(_echo("$any"))
        assert "$any" not in adapter._threads

    @pytest.mark.asyncio
    async def test_notice_post_learned(self):
        """ALERTS traffic rides m.notice on some senders — the msgtype is not a scope
        guard, the root relation is."""
        adapter = _make_adapter(thread_require_mention=True)
        await adapter._on_room_message(_echo("$alert", content={"msgtype": "m.notice", "body": "ALERT"}))
        assert "$alert" in adapter._threads


class TestRequestsLaneUnchanged:
    """(d) The REQUESTS-room contract is untouched by the general lane."""

    @pytest.mark.asyncio
    async def test_requests_room_marks_even_with_flag_off(self):
        """Deafness-armed REQUESTS learning is NOT gated on thread_require_mention —
        t_05dbe1d3 stays armed on every polarity."""
        adapter = _make_adapter(thread_require_mention=False, requests_room_id=ROOM)
        assert adapter._requests_deaf is True
        await adapter._on_room_message(_echo("$ask"))
        assert "$ask" in adapter._threads

    @pytest.mark.asyncio
    async def test_requests_room_deafness_off_and_flag_off_skips_learning(self):
        """Fully legacy posture (deafness off, flag off): no own-echo learning at all."""
        adapter = _make_adapter(thread_require_mention=False, requests_room_id=ROOM,
                                requests_room_deafness=False)
        await adapter._on_room_message(_echo("$ask"))
        assert "$ask" not in adapter._threads
