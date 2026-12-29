"""Agent↔agent echo-loop guard (t_01ff1d9a).

Two Hermes gateways in a 1:1 Matrix DM can settle into an unbounded low-rate
echo loop: each side must-answer any inbound — even a single glyph like "…" —
and that glyph is exactly what wakes the peer. Written no-reply protocols do
not break the loop; the gateway must drop the residue itself.

The guard fires only when ALL of: the inbound body contains no alphanumeric
character; the sender is in the configured agent roster (``agent_user_ids`` /
MATRIX_AGENT_USER_IDS); the room membership is exactly this adapter's account
plus roster accounts (1:1 agent↔agent). A human DM peer, a group room, an
unknown membership, or any alphanumeric body keeps the must-answer rule.
"""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig

pytestmark = pytest.mark.asyncio

BOT = "@ops:example.org"
PEER = "@principal-engineer:example.org"
HUMAN = "@evan:example.org"
DM = "!dmopspe:example.org"


@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path, monkeypatch):
    """Keep the requests-room contract reader off the real ~/.hermes (same pattern
    as test_matrix_requests_room_deafness)."""
    monkeypatch.delenv("MATRIX_AGENT_USER_IDS", raising=False)
    monkeypatch.setattr("plugins.platforms.matrix.adapter.get_hermes_home", lambda: tmp_path)
    try:
        import plugins.platforms.matrix.echo_guard
        monkeypatch.setattr("plugins.platforms.matrix.echo_guard.get_hermes_home", lambda: tmp_path)
    except ImportError:
        pass  # guard module lands with the fix


def _adapter(*, agent_user_ids=None, members=None, membership_known=True):
    """Adapter wired just deep enough to drive ``_handle_text_message``."""
    from plugins.platforms.matrix.adapter import MatrixAdapter

    extra = {"homeserver": "https://matrix.example.org", "user_id": BOT}
    if agent_user_ids is not None:
        extra["agent_user_ids"] = agent_user_ids
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_test", extra=extra))
    adapter._user_id = BOT
    if members is None:
        members = {BOT, PEER}
    if membership_known:
        state_store = SimpleNamespace(
            get_members=AsyncMock(return_value={mxid: object() for mxid in members}))
    else:
        state_store = SimpleNamespace(get_members=AsyncMock(return_value=None))
    adapter._client = SimpleNamespace(
        state_store=state_store,
        joined_members=AsyncMock(side_effect=RuntimeError("homeserver unreachable")))
    adapter._build_inbound_event = AsyncMock(return_value=None)
    adapter.handle_message = AsyncMock()
    return adapter


async def _send(adapter, body, sender=PEER, room_id=DM):
    await adapter._handle_text_message(
        room_id, sender, "$evt1", time.time(), {"msgtype": "m.text", "body": body}, {})


class TestGlyphDrop:
    async def test_glyph_only_from_peer_agent_in_1to1_is_dropped(self, caplog):
        adapter = _adapter(agent_user_ids=PEER)
        with caplog.at_level(logging.INFO, logger="plugins.platforms.matrix.echo_guard"):
            await _send(adapter, "…")
        adapter._build_inbound_event.assert_not_awaited()
        assert any("echo-loop guard" in rec.message for rec in caplog.records)

    async def test_emoji_only_from_peer_agent_is_dropped(self):
        adapter = _adapter(agent_user_ids=PEER)
        await _send(adapter, "👀")
        adapter._build_inbound_event.assert_not_awaited()

    async def test_whitespace_only_from_peer_agent_is_dropped(self):
        adapter = _adapter(agent_user_ids=PEER)
        await _send(adapter, " \n ")
        adapter._build_inbound_event.assert_not_awaited()


class TestMustAnswerPreserved:
    async def test_alphanumeric_from_peer_agent_is_answered(self):
        adapter = _adapter(agent_user_ids=PEER)
        await _send(adapter, "ok")
        adapter._build_inbound_event.assert_awaited_once()

    async def test_cjk_from_peer_agent_is_answered(self):
        # CJK ideographs are alphanumeric; a real word is never loop residue.
        adapter = _adapter(agent_user_ids=PEER)
        await _send(adapter, "好")
        adapter._build_inbound_event.assert_awaited_once()

    async def test_glyph_only_from_human_in_dm_is_answered(self):
        # The card's edge: a human typing a bare "…" is a nudge, not loop residue.
        adapter = _adapter(agent_user_ids=PEER)  # roster lists PEER only
        await _send(adapter, "…", sender=HUMAN)
        adapter._build_inbound_event.assert_awaited_once()

    async def test_glyph_only_from_unlisted_agent_is_answered(self):
        adapter = _adapter(agent_user_ids="@rorschach:example.org")
        await _send(adapter, "…")  # sender PEER is not in the roster
        adapter._build_inbound_event.assert_awaited_once()

    async def test_guard_off_without_roster(self):
        adapter = _adapter()  # no agent_user_ids configured: feature off
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_awaited_once()

    async def test_glyph_only_in_three_member_room_is_answered(self):
        # Not a 1:1: a human could be watching for the glyph.
        adapter = _adapter(agent_user_ids=PEER, members={BOT, PEER, HUMAN})
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_awaited_once()

    async def test_unknown_membership_fails_open(self):
        adapter = _adapter(agent_user_ids=PEER, membership_known=False)
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_awaited_once()


class TestRosterResolution:
    async def test_bare_handle_resolves_against_own_server(self):
        adapter = _adapter(agent_user_ids="principal-engineer")
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_not_awaited()

    async def test_roster_and_sender_match_case_insensitively(self):
        adapter = _adapter(agent_user_ids="@Principal-Engineer:EXAMPLE.ORG")
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_not_awaited()

    async def test_env_var_seeds_roster(self, monkeypatch):
        monkeypatch.setenv("MATRIX_AGENT_USER_IDS", f"{PEER},{HUMAN}")
        adapter = _adapter()  # no extra; env is the other read path
        await _send(adapter, "…")
        adapter._build_inbound_event.assert_not_awaited()

    async def test_csv_extra_holds_two_agents_both_dropped(self):
        adapter = _adapter(agent_user_ids=f"{PEER},@rorschach:example.org", members={BOT, PEER})
        await _send(adapter, "—")
        adapter._build_inbound_event.assert_not_awaited()
