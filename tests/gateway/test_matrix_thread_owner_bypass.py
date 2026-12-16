"""thread_require_mention owner bypass (t_ed217eb1).

Fleet-wide ``thread_require_mention: true`` made the adapter deaf to every
un-@'d message inside a thread IT participates in — including the board owner's
reply-in-thread to the bot's own ask. The shout exists to stop bot↔bot reply
loops; it was silencing the human who owns the board too. Contract now: the
configured owner/authority (same identity resolution the requests-room gate
uses: ``authority_user_id``/``REQUESTS_EVAN_MXID`` → ``@evan`` entries in
MATRIX_ALLOWED_USERS → bare ``@evan``) is heard un-@'d in a thread this adapter
participates in. Everyone else — peer bots AND non-owner humans — still needs a
mention, so the loop protection stands.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig

ROOM = "!room:example.org"
FREE_ROOM = "!free:example.org"
BOT = "@bot:example.org"
AGENT = "@rorschach:example.org"
AUTHORITY = "@evan:example.org"
STRANGER = "@alice:example.org"
BOSS = "@boss:example.org"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """No ambient authority config, no live requests-room contract, no env overrides:
    this box's worker shell exports MATRIX_THREAD_REQUIRE_MENTION=true and env WINS
    over config.extra, so a suite that exercises both flag polarities must scrub it."""
    for name in ("MATRIX_REQUESTS_ROOM_ID", "REQUESTS_EVAN_MXID", "MATRIX_ALLOWED_USERS",
                 "MATRIX_THREAD_REQUIRE_MENTION", "MATRIX_REQUIRE_MENTION",
                 "MATRIX_FREE_RESPONSE_ROOMS", "MATRIX_ROOM_MENTION_WAKE",
                 "MATRIX_PROCESS_NOTICES", "MATRIX_SESSION_SCOPE"):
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


async def _ctx(adapter, room_id: str, sender: str, body: str, content: dict, relates: dict):
    return await adapter._resolve_message_context(room_id, sender, "$evt1", body, content, relates)


class TestCardRequirements:
    @pytest.mark.asyncio
    async def test_a_owner_unmentioned_reply_in_bot_thread_delivered(self):
        """(a) The owner replies-in-thread to the bot's own thread with no mention → turn runs."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        result = await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$root"))
        assert result is not None
        assert result[0] == "go"
        assert result[3] == "$root"

    @pytest.mark.asyncio
    async def test_b_peer_bot_unmentioned_in_same_thread_dropped_and_logged(self, caplog):
        """(b) A peer bot posts in the same thread un-@'d → still dropped, logged."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        with caplog.at_level(logging.DEBUG, logger="plugins.platforms.matrix.adapter"):
            result = await _ctx(adapter, ROOM, AGENT, "peer noise", _text("peer noise"),
                                _thread_relates("$root"))
        assert result is None
        assert any("thread_require_mention=true" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_c_thread_require_mention_false_unchanged(self):
        """(c) thread_require_mention=false: un-@'d senders in bot threads pass exactly as before."""
        adapter = _make_adapter(thread_require_mention=False)
        _mark_thread(adapter, "$root")
        for sender in (AUTHORITY, AGENT, STRANGER):
            result = await _ctx(adapter, ROOM, sender, "hi", _text("hi"), _thread_relates("$root"))
            assert result is not None, sender


class TestOwnerScopeStaysTight:
    @pytest.mark.asyncio
    async def test_non_owner_human_still_needs_mention(self):
        """Ruling #2: a human who is not the owner keeps requiring a mention — keep it tight."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, STRANGER, "hi", _text("hi"),
                          _thread_relates("$root")) is None

    @pytest.mark.asyncio
    async def test_owner_mention_in_bot_thread_still_passes(self):
        """The mention path is untouched — shouting always worked and still does."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        content = _text("@bot go", mentions_self=True)
        result = await _ctx(adapter, ROOM, AUTHORITY, content["body"], content, _thread_relates("$root"))
        assert result is not None

    @pytest.mark.asyncio
    async def test_owner_unmentioned_in_foreign_thread_still_dropped(self):
        """Blast radius: the bypass rides ``in_bot_thread`` only. A thread this adapter never
        spoke in is not a private lane for the owner either (require_mention governs there)."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"),
                          _thread_relates("$other")) is None

    @pytest.mark.asyncio
    async def test_owner_in_free_room_unchanged(self):
        """Free rooms already heard everyone un-@'d; the bypass must not alter that."""
        adapter = _make_adapter(thread_require_mention=True, free_response_rooms=FREE_ROOM)
        result = await _ctx(adapter, FREE_ROOM, AUTHORITY, "hi", _text("hi"), _thread_relates("$root"))
        assert result is not None

    @pytest.mark.asyncio
    async def test_authority_match_is_case_insensitive(self):
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        result = await _ctx(adapter, ROOM, "@EVAN:Example.ORG", "go", _text("go"),
                            _thread_relates("$root"))
        assert result is not None

    @pytest.mark.asyncio
    async def test_localpart_family_counts_as_owner(self):
        """Bare ``@evan`` fallback matches the family (evan-alt) on any homeserver."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        result = await _ctx(adapter, ROOM, "@evan-alt:other.example", "go", _text("go"),
                            _thread_relates("$root"))
        assert result is not None


class TestFollowsConfiguredAuthority:
    @pytest.mark.asyncio
    async def test_explicit_authority_heard_and_evan_not(self):
        """The bypass obeys the SAME resolution as the requests-room gate — with an explicit
        authority set, ``@evan`` is just another sender."""
        adapter = _make_adapter(thread_require_mention=True, authority_user_id=BOSS)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, BOSS, "go", _text("go"), _thread_relates("$root")) is not None
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$root")) is None

    @pytest.mark.asyncio
    async def test_authority_env_override_heard(self, monkeypatch):
        monkeypatch.setenv("REQUESTS_EVAN_MXID", BOSS)
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, BOSS, "go", _text("go"), _thread_relates("$root")) is not None
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$root")) is None

    @pytest.mark.asyncio
    async def test_owner_bypass_active_with_zero_config(self):
        """Out of the box (no authority config at all) the bare ``@evan`` fallback applies —
        exactly the fleet posture, where profiles set no authority_user_id."""
        adapter = _make_adapter(thread_require_mention=True)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$root")) is not None

    @pytest.mark.asyncio
    async def test_require_mention_false_owner_still_bypasses_thread_gate(self):
        """require_mention=false + thread_require_mention=true: the owner bypass is the only
        thing between an un-@'d authority in our thread and a turn — pin that it passes."""
        adapter = _make_adapter(require_mention=False, thread_require_mention=True)
        _mark_thread(adapter, "$root")
        assert await _ctx(adapter, ROOM, AUTHORITY, "go", _text("go"), _thread_relates("$root")) is not None
        # and the peer bot still dies — the bypass never widens past the owner
        assert await _ctx(adapter, ROOM, AGENT, "ping", _text("ping"), _thread_relates("$root")) is None
