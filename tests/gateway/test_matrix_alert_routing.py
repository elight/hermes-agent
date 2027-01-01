"""Matrix outbound alert-routing tests using a fake homeserver."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig

EVAN = "@evan:llmbox.tail291e4.ts.net"
PM = "@pm:llmbox.tail291e4.ts.net"
OPS = "@ops:llmbox.tail291e4.ts.net"
ALERTS = "!gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o"
PM_OPS_DM = "!RfSTxcbE5FApUOBGjfEpIvoH-LC5kGw96eVymgmFuvY"
ROOM = "!room:llmbox.tail291e4.ts.net"


class _FakeClient:
    def __init__(self, *, fail=False, fail_calls=()):
        self.fail = fail
        self.fail_calls = set(fail_calls)
        self.calls = []
        self.txn_ids = []

    async def send_message_event(self, room_id, event_type, content, txn_id=None):
        self.calls.append((str(room_id), event_type, deepcopy(content)))
        self.txn_ids.append(txn_id)
        if self.fail or len(self.calls) in self.fail_calls:
            raise RuntimeError("matrix unavailable")
        return f"$event{len(self.calls)}"


class _FakeClientWithMembers(_FakeClient):
    def __init__(self, members):
        super().__init__()
        self.members = members

    async def get_joined_members(self, room_id):
        return {mxid: None for mxid in self.members}


def _policy(mode="on"):
    return {
        "version": 1,
        "mode": mode,
        "protected": [EVAN],
        "deputy": PM,
        "room": ALERTS,
        "exempt_seats": ["pm", "libby"],
        "redact_body_seats": ["bones"],
        "allowed_jobs": [],
    }


def _adapter(tmp_path, monkeypatch, *, mode="on", seat="ops", members=None, fail=False, room=ALERTS):
    from gateway import alert_routing
    from plugins.platforms.matrix.adapter import MatrixAdapter

    policy_path = tmp_path / "state" / "alert-routing.json"
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy = _policy(mode)
    policy["room"] = room
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: policy_path)
    adapter = MatrixAdapter(PlatformConfig(
        enabled=True,
        token="token",
        extra={"homeserver": "https://matrix.example.org", "user_id": OPS},
    ))
    adapter._owner_profile = seat
    adapter._user_id = OPS
    adapter._encryption = False
    adapter._text_batch_delay_seconds = 0
    adapter._client = _FakeClient(fail=fail)
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        chat_type="room", joined_member_count=len(members or [OPS, "@alice:example.org"]),
    ))
    adapter._get_room_member_ids = AsyncMock(return_value=members or [OPS, "@alice:example.org"])
    return adapter, policy_path


@pytest.mark.asyncio
async def test_off_send_and_edit_always_have_mentions(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    result = await adapter.send(ROOM, "hello")
    assert result.success
    assert adapter._client.calls[0][2]["m.mentions"] == {}
    result = await adapter.edit_message(ROOM, "$old", "updated")
    assert result.success
    edited = adapter._client.calls[-1][2]
    assert edited["m.mentions"] == {}
    assert edited["m.new_content"]["m.mentions"] == {}


@pytest.mark.asyncio
async def test_unsolicited_evan_mention_is_redirected(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, f"hello {EVAN}")
    assert result.success
    assert len(adapter._client.calls) == 1
    room_id, _event_type, content = adapter._client.calls[0]
    assert room_id == ALERTS
    assert content["body"].splitlines()[0] == PM
    assert EVAN not in content["body"]
    assert content["m.mentions"] == {"user_ids": [PM]}
    assert content["body"].endswith("Redirected from ops, " + ROOM)


@pytest.mark.asyncio
async def test_adapter_preserves_another_users_mxid(tmp_path, monkeypatch):
    other = "@evan:other.example.org"
    adapter, _ = _adapter(
        tmp_path, monkeypatch,
        members=[OPS, "@alice:example.org", "@third:example.org"],
    )

    result = await adapter.send(ROOM, f"hello {other}")

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    assert other in adapter._client.calls[0][2]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "@evan=",
    "@evan=foo",
    "@evan=:other.example.org",
    "@evan=foo:other.example.org",
    "@evan.:other.example.org",
    "@evan::other.example.org",
    "@evanさん",
    "@evan%3Dfoo",
    "@evan%3Dfoo%3Aother.example.org",
    "@evan%5Ffoo",
    "@evan%2Efoo",
    "@evan%2Dfoo",
    "@evan%2Bfoo",
    "@evan#1234",
    "@evan#foo",
    "https://example.org/?q=@evan%3Dfoo%3Aother.example.org",
    "%40evan%3Dfoo%3Aother.example.org",
])
async def test_adapter_does_not_add_evan_for_other_localpart_shapes(
    tmp_path, monkeypatch, text,
):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off",
        members=[OPS, EVAN, "@other:example.org"],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, "@other:example.org"])

    result = await adapter.send(ROOM, text)

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    content = adapter._client.calls[0][2]
    assert EVAN not in content["m.mentions"].get("user_ids", [])
    assert EVAN not in content["body"]
    assert EVAN not in content.get("formatted_body", "")
    assert text in content["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".evil", ":8080"])
async def test_adapter_redirect_preserves_encoded_other_mxid_sharing_evan_prefix(
    tmp_path, monkeypatch, suffix,
):
    from urllib.parse import quote

    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="on", members=[OPS, EVAN, "@other:example.org"],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, "@other:example.org"])
    other_text = quote(EVAN + suffix, safe="")

    result = await adapter.send(ROOM, f"{EVAN} {other_text}")

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ALERTS]
    content = adapter._client.calls[0][2]
    assert content["body"].splitlines()[1] == f"Evan {other_text}"
    assert content["m.mentions"] == {"user_ids": [PM]}


@pytest.mark.asyncio
async def test_adapter_preserves_encoded_full_mxid_suffix_without_evan_pill(
    tmp_path, monkeypatch,
):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off",
        members=[OPS, EVAN, "@other:example.org"],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, "@other:example.org"])
    text = f"{EVAN}%3Dfoo"

    result = await adapter.send(ROOM, text)

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    content = adapter._client.calls[0][2]
    assert content["body"] == text
    assert EVAN not in content["m.mentions"].get("user_ids", [])
    assert f"matrix.to/#/{EVAN}" not in content.get("formatted_body", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "hello @room=foo",
    "hello @room+foo",
    "hello @room/foo",
    "hello @room?foo",
    "hello @room#foo",
    "hello @room%foo",
    "hello @room&foo",
    "hello @room_foo",
    "hello @room.foo",
    "hello @room:foo",
    "hello @room-foo",
])
async def test_adapter_longer_room_handles_stay_in_original_room(
    tmp_path, monkeypatch, text,
):
    members = [OPS, "@alice:example.org"]
    adapter, _ = _adapter(tmp_path, monkeypatch, mode="on", members=members)
    adapter._client = _FakeClientWithMembers(members)
    adapter._allow_room_mentions = True

    result = await adapter.send(ROOM, text)

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    content = adapter._client.calls[0][2]
    assert content["body"] == text
    assert not content["m.mentions"].get("room", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["hello @room?", "Deploy failed, @room?!"])
async def test_adapter_real_room_mention_is_still_flagged(tmp_path, monkeypatch, text):
    members = [OPS, "@alice:example.org"]
    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off", members=members)
    adapter._client = _FakeClientWithMembers(members)
    adapter._allow_room_mentions = True

    result = await adapter.send(ROOM, text)

    assert result.success
    assert adapter._client.calls[0][0] == ROOM
    assert adapter._client.calls[0][2]["m.mentions"]["room"] is True


@pytest.mark.asyncio
async def test_adapter_real_evan_encoded_space_still_mentions(tmp_path, monkeypatch):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off", members=[OPS, EVAN],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN])
    text = f"{EVAN}%20"

    result = await adapter.send(ROOM, text)

    assert result.success
    content = adapter._client.calls[0][2]
    assert EVAN in content["m.mentions"].get("user_ids", [])
    assert f"matrix.to/#/{EVAN}" in content["body"] or f"matrix.to/#/{EVAN}" in content.get("formatted_body", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [f"{EVAN}&view=full", f"{EVAN}&foo"])
async def test_adapter_real_evan_query_parameter_still_mentions(tmp_path, monkeypatch, text):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off", members=[OPS, EVAN],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN])

    result = await adapter.send(ROOM, text)

    assert result.success
    content = adapter._client.calls[0][2]
    assert EVAN in content["m.mentions"].get("user_ids", [])
    assert f"matrix.to/#/{EVAN}" in content["body"] or f"matrix.to/#/{EVAN}" in content.get("formatted_body", "")


@pytest.mark.asyncio
async def test_adapter_preserves_full_mxid_discord_suffix_without_evan_pill(
    tmp_path, monkeypatch,
):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off",
        members=[OPS, EVAN, "@other:example.org"],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, "@other:example.org"])
    text = f"{EVAN}#1234"

    result = await adapter.send(ROOM, text)

    assert result.success
    content = adapter._client.calls[0][2]
    assert content["body"] == text
    assert EVAN not in content["m.mentions"].get("user_ids", [])
    assert f"matrix.to/#/{EVAN}" not in content.get("formatted_body", "")


@pytest.mark.asyncio
async def test_adapter_preserves_unicode_full_mxid_suffix_without_evan_pill(
    tmp_path, monkeypatch,
):
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="off",
        members=[OPS, EVAN, "@other:example.org"],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, "@other:example.org"])
    text = f"{EVAN}さん"

    result = await adapter.send(ROOM, text)

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    content = adapter._client.calls[0][2]
    assert EVAN not in content["m.mentions"].get("user_ids", [])
    assert content["body"] == text
    assert f"matrix.to/#/{EVAN}" not in content.get("formatted_body", "")


@pytest.mark.asyncio
async def test_adapter_trailing_underscore_is_not_evan_or_redirected(tmp_path, monkeypatch):
    other = "@evan_:other.example.org"
    adapter, _ = _adapter(
        tmp_path, monkeypatch, mode="on", members=[OPS, EVAN, other],
    )
    adapter._client = _FakeClientWithMembers([OPS, EVAN, other])

    result = await adapter.send(ROOM, "hello @evan_")

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]
    content = adapter._client.calls[0][2]
    assert EVAN not in content["m.mentions"].get("user_ids", [])
    assert other in content["m.mentions"]["user_ids"]
    assert "@evan_" in content["body"]
    assert "Evan_" not in content["body"]


@pytest.mark.asyncio
async def test_pm_ops_dm_redirect_has_no_alerts_copy(tmp_path, monkeypatch):
    from plugins.platforms.matrix.alert_routing import route_adapter_message

    adapter, _ = _adapter(tmp_path, monkeypatch, room=PM_OPS_DM)
    result = await adapter.send(ROOM, f"hello {EVAN}")

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [PM_OPS_DM]
    assert all(call[0] != ALERTS for call in adapter._client.calls)
    content = adapter._client.calls[0][2]
    assert content["m.mentions"] == {"user_ids": [PM]}

    routed = await route_adapter_message(
        adapter, PM_OPS_DM, content,
        metadata={"alert_redirect": True, "alert_route_checked": True},
    )
    assert routed is None
    assert len(adapter._client.calls) == 1


@pytest.mark.asyncio
async def test_two_person_room_with_evan_redirects_without_a_mention(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, members=[OPS, EVAN])
    result = await adapter.send(ROOM, "ordinary report")
    assert result.success
    assert adapter._client.calls[0][0] == ALERTS


@pytest.mark.asyncio
async def test_group_dm_with_three_members_keeps_original(tmp_path, monkeypatch):
    adapter, _ = _adapter(
        tmp_path, monkeypatch,
        members=[OPS, EVAN, "@third:example.org"],
    )
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        chat_type="dm", joined_member_count=3,
    ))

    result = await adapter.send(ROOM, "ordinary group report")

    assert result.success
    assert [call[0] for call in adapter._client.calls] == [ROOM]


@pytest.mark.asyncio
async def test_libby_is_not_redirected(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, seat="libby")
    result = await adapter.send(ROOM, f"hello {EVAN}")
    assert result.success
    assert adapter._client.calls[0][0] == ROOM
    assert EVAN in adapter._client.calls[0][2]["body"]


@pytest.mark.asyncio
async def test_adapter_membership_failure_uses_redacted_pm_fallback(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter._get_room_member_ids = AsyncMock(return_value=None)
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        chat_type="room", joined_member_count=None,
    ))

    result = await adapter.send(ROOM, "private ordinary body")

    assert result.success
    assert adapter._client.calls[0][0] == ALERTS
    content = adapter._client.calls[0][2]
    assert "private ordinary body" not in content["body"]
    assert content["m.mentions"] == {"user_ids": [PM]}


@pytest.mark.asyncio
async def test_adapter_log_mode_membership_failure_keeps_original_and_logs(tmp_path, monkeypatch):
    adapter, policy_path = _adapter(tmp_path, monkeypatch, mode="log")
    adapter._get_room_member_ids = AsyncMock(return_value=None)
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        chat_type="room", joined_member_count=None,
    ))

    result = await adapter.send(ROOM, "private ordinary body")

    assert result.success
    assert adapter._client.calls[0][0] == ROOM
    assert "private ordinary body" in adapter._client.calls[0][2]["body"]
    lines = policy_path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["rule"] == "check_error"
    assert "private ordinary body" not in lines[0]


@pytest.mark.asyncio
async def test_adapter_exempt_seat_does_not_require_membership(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, seat="pm")
    adapter._get_room_member_ids = AsyncMock(return_value=None)
    adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
        chat_type="room", joined_member_count=None,
    ))

    result = await adapter.send(ROOM, f"ordinary report {EVAN}")

    assert result.success
    assert adapter._client.calls[0][0] == ROOM
    assert EVAN in adapter._client.calls[0][2]["body"]


@pytest.mark.asyncio
async def test_edit_and_caption_redirect_as_text(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.edit_message(ROOM, "$old", f"updated {EVAN}")
    assert result.success
    assert adapter._client.calls[-1][0] == ALERTS
    result = await adapter._send_content_event(ROOM, {
        "msgtype": "m.image",
        "body": f"caption {EVAN}",
        "url": "mxc://example.org/private",
    })
    assert result.success
    room_id, _event_type, content = adapter._client.calls[-1]
    assert room_id == ALERTS
    assert content["msgtype"] == "m.text"
    assert "url" not in content
    assert EVAN not in content["body"]


@pytest.mark.asyncio
async def test_media_caption_mentions_match_text_content(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    adapter._client.upload_media = AsyncMock(return_value="mxc://example.org/media")

    result = await adapter._upload_and_send(
        ROOM, b"data", "file.txt", "text/plain", "m.image", caption=f"caption {PM}",
    )

    assert result.success
    assert adapter._client.calls[-1][2]["m.mentions"] == {"user_ids": [PM]}

    result = await adapter._upload_and_send(
        ROOM, b"data", "file.txt", "text/plain", "m.image", caption="plain caption",
    )

    assert result.success
    assert adapter._client.calls[-1][2]["m.mentions"] == {}


@pytest.mark.asyncio
async def test_long_message_chunks_are_all_redirected(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 500
    adapter._SPLIT_THRESHOLD = 400
    result = await adapter.send(ROOM, "x" * 600 + " " + EVAN)
    assert result.success
    assert len(adapter._client.calls) > 1
    for room_id, _event_type, content in adapter._client.calls:
        assert room_id == ALERTS
        assert content["m.mentions"] == {"user_ids": [PM]}
        assert EVAN not in content["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fill", ["x" * 1200, "界" * 400])
async def test_redirect_send_chunks_reserve_deputy_prefix(tmp_path, monkeypatch, fill):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 500

    result = await adapter.send(ROOM, fill + " " + EVAN)

    assert result.success
    assert len(adapter._client.calls) > 1
    for _room, _event_type, content in adapter._client.calls:
        assert adapter.message_len_fn(content["body"]) <= adapter.max_message_length
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES


@pytest.mark.asyncio
async def test_redirect_send_chunks_fit_serialized_event_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, "\x01" * 15000 + " " + EVAN)

    assert result.success
    assert len(adapter._client.calls) > 1
    for _room, _event_type, content in adapter._client.calls:
        assert adapter.message_len_fn(content["body"]) <= adapter.max_message_length
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES


@pytest.mark.asyncio
async def test_send_relation_metadata_is_included_in_event_budget(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    result = await adapter.send(ROOM, "*x* " * 2990, reply_to="$old")

    assert result.success
    assert adapter._client.calls
    for _room, _event_type, content in adapter._client.calls:
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES


@pytest.mark.asyncio
async def test_live_send_resolves_mentions_before_wire_sizing(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    monkeypatch.setattr(
        adapter, "_room_members_by_localpart", AsyncMock(return_value={"pm": [PM]}),
    )

    result = await adapter.send(ROOM, "Ā" * 7490 + " @pm")

    assert result.success, result.error
    payloads = [call[2] for call in adapter._client.calls]
    assert payloads
    assert all(len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES for payload in payloads)
    assert any(PM in (payload.get("m.mentions") or {}).get("user_ids", []) for payload in payloads)


@pytest.mark.asyncio
async def test_live_event_split_keeps_sequential_part_numbers(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    result = await adapter.send(ROOM, "Ж" * 9000)

    assert result.success, result.error
    payloads = [call[2] for call in adapter._client.calls]
    assert len(payloads) > 1
    assert all(len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES for payload in payloads)
    markers = [re.findall(r"\((\d+)/(\d+)\)", payload["body"]) for payload in payloads]
    assert all(len(parts) == 1 for parts in markers), markers
    assert [int(parts[0][0]) for parts in markers] == list(range(1, len(payloads) + 1))
    assert all(int(parts[0][1]) == len(payloads) for parts in markers)


@pytest.mark.asyncio
async def test_live_event_split_preserves_literal_part_like_suffix(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    result = await adapter.send(ROOM, "word " * 4000 + " (1/2)")

    assert result.success, result.error
    payloads = [call[2] for call in adapter._client.calls]
    assert len(payloads) > 1
    total = len(payloads)
    assert payloads[-1]["body"].endswith(f" (1/2) ({total}/{total})"), payloads[-1]["body"][-80:]


@pytest.mark.asyncio
async def test_live_send_non_ascii_matches_mautrix_wire_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    result = await adapter.send(ROOM, "Ā" * 7500, reply_to="$old")

    assert result.success, result.error
    payloads = [call[2] for call in adapter._client.calls]
    assert payloads
    assert all(payload["m.relates_to"]["m.in_reply_to"]["event_id"] == "$old" for payload in payloads)
    assert all(
        len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES
        for payload in payloads
    )


@pytest.mark.asyncio
async def test_live_redirect_non_ascii_matches_mautrix_wire_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, "Ā" * 7500 + " " + EVAN)

    assert result.success, result.error
    payloads = [call[2] for call in adapter._client.calls]
    assert payloads
    assert all(len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES for payload in payloads)
    assert all(payload["m.mentions"] == {"user_ids": [PM]} for payload in payloads)


@pytest.mark.asyncio
async def test_live_edit_non_ascii_matches_mautrix_wire_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    sent = await adapter.send(ROOM, "short")
    assert sent.success, sent.error
    assert sent.message_id is not None
    before = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "Ā" * 7500)

    assert edited.success, edited.error
    payloads = [call[2] for call in adapter._client.calls[before:]]
    assert payloads
    assert all(
        len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES
        for payload in payloads
    )


@pytest.mark.asyncio
async def test_event_bounded_redirect_preserves_fenced_markdown(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, "```text\n" + "x" * 12000 + "\n```\n" + EVAN)

    assert result.success
    assert len(adapter._client.calls) > 1
    for _room, _event_type, content in adapter._client.calls:
        assert content["body"].count("```") % 2 == 0
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES


@pytest.mark.asyncio
async def test_event_bounded_redirect_has_consistent_part_numbers(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    line = "The **quick** brown fox jumps over the *lazy* dog, and `code` too.\n"
    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, line * 600 + " " + EVAN)

    assert result.success
    bodies = []
    for _room, _event_type, content in adapter._client.calls:
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES
        bodies.append(content["body"])
    assert bodies
    markers = [re.findall(r"\((\d+)/(\d+)\)", body) for body in bodies]
    assert all(not parts for parts in markers)


@pytest.mark.asyncio
async def test_split_redirect_edit_chunks_fit_event_cap_without_truncation(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch)
    text = "\x01" * 15000 + " " + EVAN
    sent = await adapter.send(ROOM, text)
    assert sent.success and sent.message_id is not None
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, text)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert new_calls
    for _room, _event_type, content in new_calls:
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES
        assert adapter.message_len_fn(content["body"]) <= adapter.max_message_length
        new_body = content.get("m.new_content", content)["body"]
        assert adapter.message_len_fn(new_body) <= adapter.max_message_length
    assert sum(
        content.get("m.new_content", content)["body"].count("\x01")
        for _room, _event_type, content in new_calls
    ) == 15000


@pytest.mark.asyncio
async def test_unchanged_split_redirect_edit_reuses_chunk_targets(tmp_path, monkeypatch):
    line = "The **quick** brown fox jumps over the *lazy* dog, and `code` too.\n"
    adapter, _ = _adapter(tmp_path, monkeypatch)
    text = line * 600 + " " + EVAN
    sent = await adapter.send(ROOM, text)
    assert sent.success and sent.message_id is not None
    original_ids = [*sent.continuation_message_ids, sent.message_id]
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, text, finalize=True)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert len(new_calls) == len(original_ids)
    assert [
        call[2].get("m.relates_to", {}).get("event_id") for call in new_calls
    ] == original_ids


@pytest.mark.asyncio
async def test_unchanged_split_redirect_edit_preserves_markdown_formatting(tmp_path, monkeypatch):
    line = "The **quick** brown fox jumps over the *lazy* dog, and `code` too.\n"
    adapter, _ = _adapter(tmp_path, monkeypatch)
    text = line * 600 + " " + EVAN
    sent = await adapter.send(ROOM, text)
    assert sent.success and sent.message_id is not None
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, text, finalize=True)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    formatted_calls = [
        call[2] for call in new_calls
        if "quick" in call[2].get("m.new_content", call[2])["body"]
    ]
    assert formatted_calls
    assert all("formatted_body" in call["m.new_content"] for call in formatted_calls)
    assert all("quick" in call["body"] for call in formatted_calls)


@pytest.mark.asyncio
async def test_split_redirect_edit_chunks_reserve_deputy_prefix(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 500
    sent = await adapter.send(ROOM, "x" * 1200 + " " + EVAN)
    assert sent.success and sent.message_id is not None
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "y" * 1200 + " " + EVAN)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert new_calls
    for _room, _event_type, content in new_calls:
        assert adapter.message_len_fn(content["m.new_content"]["body"]) <= adapter.max_message_length
        assert adapter.message_len_fn(content["body"]) <= adapter.max_message_length
        assert _content_bytes(content) <= _MAX_CONTENT_BYTES


@pytest.mark.asyncio
async def test_redirect_header_stays_first_when_pm_is_in_body(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 500

    result = await adapter.send(ROOM, "x" * 1200 + " " + PM + " " + EVAN)

    assert result.success
    assert len(adapter._client.calls) > 1
    for _room, _event_type, content in adapter._client.calls:
        assert content["body"].splitlines()[0] == PM


def test_standalone_payloads_always_have_mentions():
    from plugins.platforms.matrix.adapter import _standalone_payloads

    payloads = _standalone_payloads("hello")
    assert payloads
    assert all(payload["m.mentions"] == {} for payload in payloads)
    payloads = _standalone_payloads(f"hello {EVAN}")
    assert all(payload["m.mentions"] == {"user_ids": [EVAN]} for payload in payloads)


@pytest.mark.asyncio
async def test_redirect_failure_retries_once_and_preserves_payload(tmp_path, monkeypatch):
    adapter, policy_path = _adapter(tmp_path, monkeypatch, fail=True)
    result = await adapter.send(ROOM, f"hello {EVAN}")
    assert not result.success
    assert len(adapter._client.calls) == 2
    undelivered = policy_path.with_name("alert-undelivered.jsonl")
    assert undelivered.exists()
    record = json.loads(undelivered.read_text(encoding="utf-8").splitlines()[-1])
    assert record["seat"] == "ops"
    assert PM in record["content"]["body"]


@pytest.mark.asyncio
async def test_adapter_redirect_resumes_only_undelivered_chunks(tmp_path, monkeypatch):
    adapter, policy_path = _adapter(tmp_path, monkeypatch)
    client = _FakeClient(fail_calls={2, 4})
    adapter._client = client
    adapter.max_message_length = 5
    adapter._SPLIT_THRESHOLD = 4

    result = await adapter.send(ROOM, f"hello {EVAN} " + "x" * 100)

    assert len(client.calls) == 4
    assert not result.success
    assert result.delivered_message_ids == ("$event1", "$event3")
    assert result.delivery == "partial"
    assert result.next_chunk_index == 2
    assert result.message_id == "$event3"
    assert result.continuation_message_ids == ("$event1",)
    assert result.raw_response["delivery"] == "partial"
    assert client.txn_ids[0] != client.txn_ids[1]
    assert client.txn_ids[1] == client.txn_ids[2]
    assert client.txn_ids[3] != client.txn_ids[1]
    assert client.txn_ids[0] not in client.txn_ids[2:]
    assert policy_path.with_name("alert-undelivered.jsonl").exists()


@pytest.mark.asyncio
async def test_encrypted_redirect_timeout_is_uncertain_not_retryable(tmp_path, monkeypatch):
    from gateway.platforms.base import SendResult

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")

    class ConnectError(Exception):
        pass

    adapter._encryption = True
    adapter._client = SimpleNamespace(crypto=SimpleNamespace(share_keys=AsyncMock()))
    adapter._send_room_message = AsyncMock(
        side_effect=[RuntimeError("timeout after request"), ConnectError("connect failed")],
    )

    result = await adapter._send_chunk(
        ROOM, {"body": "x"}, metadata={}, txn_id="txn", is_redirect=True,
        event_ids=[], ambiguous=False, index=0,
    )

    assert isinstance(result, SendResult)
    assert not result.success
    assert result.delivery == "uncertain"
    assert result.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{"is_approval_prompt": True}, {"kanban_notice": True}])
async def test_approval_and_kanban_notices_stay_in_their_room(tmp_path, monkeypatch, metadata):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    result = await adapter.send(ROOM, f"hello {EVAN}", metadata=metadata)
    assert result.success
    assert adapter._client.calls[0][0] == ROOM


@pytest.mark.asyncio
async def test_decision_exception_falls_back_to_pm(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)

    def _broken(*args):
        raise RuntimeError("decision broke")

    monkeypatch.setattr("gateway.alert_routing.evaluate_alert_route", _broken)
    result = await adapter.send(ROOM, f"hello {EVAN}")
    assert result.success
    assert adapter._client.calls[0][0] == ALERTS
    assert PM in adapter._client.calls[0][2]["body"]


@pytest.mark.asyncio
async def test_standalone_redirect_uses_pm_only(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    _adapter(tmp_path, monkeypatch)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$pm-event"

    result = await route_standalone_payload(
        PlatformConfig(enabled=True, token="token", extra={"homeserver": "https://matrix.example.org"}),
        ROOM,
        {"msgtype": "m.text", "body": f"hello {EVAN}", "m.mentions": {"user_ids": [EVAN]}},
        post=post,
    )
    assert result == ("$pm-event", None)
    assert sent[0][0] == ALERTS
    assert sent[0][1]["m.mentions"] == {"user_ids": [PM]}
    assert EVAN not in sent[0][1]["body"]


def _install_fake_aiohttp(
    monkeypatch, urls, *, fail_calls=(), members=None, member_status=200,
    member_requests=None, payloads=None,
):
    import aiohttp

    class Response:
        def __init__(self, status, event_id, payload=None):
            self.status = status
            self.event_id = event_id
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def json(self):
            if self.payload is not None:
                return self.payload
            return {"event_id": self.event_id}

        async def text(self):
            return "fake failure"

    state = {"calls": 0}
    joined_members = members if members is not None else [
        OPS, "@alice:example.org", "@third:example.org",
    ]

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        def get(self, url, **kwargs):
            if member_requests is not None:
                member_requests.append(url)
            payload = {"joined": {mxid: {} for mxid in joined_members}}
            return Response(member_status, "", payload)

        def put(self, url, **kwargs):
            state["calls"] += 1
            urls.append(url)
            if payloads is not None:
                payloads.append(kwargs.get("json"))
            status = 500 if state["calls"] in fail_calls else 200
            return Response(status, f"$event{state['calls']}")

    monkeypatch.setattr(aiohttp, "ClientSession", Session)


@pytest.mark.asyncio
async def test_send_then_edit_updates_redirect_without_duplicate(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    sent = await adapter.send(ROOM, f"hello {EVAN}")
    assert sent.success
    first_id = sent.message_id
    assert first_id is not None

    edited = await adapter.edit_message(ROOM, first_id, f"updated {EVAN}")

    assert edited.success
    assert len(adapter._client.calls) == 2
    room_id, _event_type, content = adapter._client.calls[-1]
    assert room_id == ALERTS
    assert content["m.relates_to"]["rel_type"] == "m.replace"
    assert content["m.relates_to"]["event_id"] == first_id
    assert content["m.mentions"] == {"user_ids": [PM]}
    assert EVAN not in content["body"]
    assert EVAN not in content["m.new_content"]["body"]


@pytest.mark.asyncio
async def test_split_redirect_edit_updates_every_chunk(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 50
    adapter._SPLIT_THRESHOLD = 40
    sent = await adapter.send(ROOM, "x" * 120 + " " + EVAN)

    assert sent.success
    assert sent.message_id is not None
    original_ids = [*sent.continuation_message_ids, sent.message_id]
    assert len(original_ids) > 1
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "y" * 120 + " " + EVAN)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert len(new_calls) == len(original_ids)
    assert [call[2]["m.relates_to"]["event_id"] for call in new_calls] == original_ids
    assert all(call[0] == ALERTS for call in new_calls)
    assert all(call[2]["m.mentions"] == {"user_ids": [PM]} for call in new_calls)


@pytest.mark.asyncio
async def test_split_redirect_edit_grows_logical_message(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 50
    adapter._SPLIT_THRESHOLD = 40
    sent = await adapter.send(ROOM, "x" * 120 + " " + EVAN)
    assert sent.success and sent.message_id is not None
    original_ids = [*sent.continuation_message_ids, sent.message_id]
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "y" * 300 + " " + EVAN)

    assert edited.success and edited.message_id is not None
    new_calls = adapter._client.calls[original_call_count:]
    edited_targets = [
        call[2]["m.relates_to"]["event_id"] for call in new_calls
        if "m.relates_to" in call[2]
    ]
    assert set(original_ids).issubset(edited_targets)
    assert len(new_calls) > len(original_ids)

    second_call_count = len(adapter._client.calls)
    again = await adapter.edit_message(ROOM, edited.message_id, "z" * 300 + " " + EVAN)
    assert again.success
    assert len(adapter._client.calls) > second_call_count


@pytest.mark.asyncio
async def test_split_redirect_edit_shrinks_logical_message(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 50
    adapter._SPLIT_THRESHOLD = 40
    sent = await adapter.send(ROOM, "x" * 120 + " " + EVAN)
    assert sent.success and sent.message_id is not None
    original_ids = [*sent.continuation_message_ids, sent.message_id]
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "y " + EVAN)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert [call[2]["m.relates_to"]["event_id"] for call in new_calls] == original_ids
    assert all("x" * 20 not in call[2]["m.new_content"]["body"] for call in new_calls)


@pytest.mark.asyncio
async def test_split_redirect_shrink_clears_surplus_mentions_and_primary(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 50
    adapter._SPLIT_THRESHOLD = 40
    sent = await adapter.send(ROOM, "x" * 120 + " " + EVAN)
    assert sent.success and sent.message_id is not None
    original_ids = [*sent.continuation_message_ids, sent.message_id]
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, "y " + EVAN)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    empty_calls = [call[2] for call in new_calls if not call[2]["m.new_content"]["body"]]
    assert empty_calls
    assert all(content["m.mentions"] == {} for content in empty_calls)
    nonempty_targets = [
        call[2]["m.relates_to"]["event_id"] for call in new_calls
        if call[2]["m.new_content"]["body"]
    ]
    assert nonempty_targets
    assert edited.message_id == nonempty_targets[-1]
    assert edited.message_id != original_ids[-1]


@pytest.mark.asyncio
async def test_split_redirect_edits_fit_event_budget(tmp_path, monkeypatch):
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES

    adapter, _ = _adapter(tmp_path, monkeypatch)
    line = "The **quick** brown fox jumps over the *lazy* dog, and `code` too.\n"
    sent = await adapter.send(ROOM, line * 600 + " " + EVAN)
    assert sent.success and sent.message_id is not None
    original_call_count = len(adapter._client.calls)

    edited = await adapter.edit_message(ROOM, sent.message_id, line * 800 + " " + EVAN)

    assert edited.success
    new_calls = adapter._client.calls[original_call_count:]
    assert new_calls
    sizes = [
        len(json.dumps(call[2], ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        for call in new_calls
    ]
    assert max(sizes) <= _MAX_CONTENT_BYTES, sizes


@pytest.mark.asyncio
async def test_split_redirect_event_cap_preserves_new_content_with_short_fallback(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    adapter, _ = _adapter(tmp_path, monkeypatch)
    adapter.max_message_length = 400
    marker = "QUOTE_MARKER"
    text = "x" * 100 + marker + "y" * 250
    monkeypatch.setattr(matrix_adapter, "_MAX_CONTENT_BYTES", 700)
    monkeypatch.setattr(
        "gateway.alert_routing.build_redirect_content",
        lambda *args, **kwargs: {"body": text, "m.mentions": {"user_ids": [PM]}},
    )
    context = {
        "policy": _policy(), "seat": "ops", "origin": {}, "source_room": {"id": ROOM},
        "room": ALERTS, "deputy": PM, "event_ids": ["$old"],
    }

    result = await adapter._edit_split_redirect(context, {"body": "ignored", "m.mentions": {}})

    assert result.success
    payloads = [call[2] for call in adapter._client.calls]
    assert any(marker in payload["m.new_content"]["body"] for payload in payloads)
    assert all(matrix_adapter._content_bytes(payload) <= 700 for payload in payloads)


@pytest.mark.asyncio
async def test_split_adapter_send_preserves_all_ids_for_cron_receipt(tmp_path, monkeypatch):
    from gateway import rich_sent_store
    from gateway.inbound_reply_context import record_cron_delivery

    adapter, _ = _adapter(tmp_path, monkeypatch, mode="off")
    adapter.max_message_length = 5
    adapter._SPLIT_THRESHOLD = 4
    result = await adapter.send(ROOM, "abcdefghij")
    assert result.success
    ids = [f"$event{index}" for index in range(1, len(adapter._client.calls) + 1)]
    assert len(ids) > 1

    seen = []
    monkeypatch.setattr(
        rich_sent_store, "record_marker",
        lambda chat, message_ids, key, value: seen.append((chat, list(message_ids), key, value)),
    )
    record_cron_delivery("matrix", ROOM, "Cronjob Response: report", result)

    assert len(seen) == 1
    assert set(filter(None, seen[0][1])) == set(ids)
    assert set(result.continuation_message_ids) == set(ids[:-1])


@pytest.mark.asyncio
async def test_standalone_two_person_room_redirects_without_a_mention(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    member_requests = []
    _install_fake_aiohttp(
        monkeypatch, urls, members=[OPS, EVAN], member_requests=member_requests,
    )
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(pconfig, ROOM, "ordinary report")

    assert result["success"] is True
    assert len(member_requests) == 1
    assert member_requests[0].endswith("/joined_members")
    assert urls
    assert all("gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o" in url for url in urls)


@pytest.mark.asyncio
async def test_standalone_membership_failure_uses_redacted_pm_fallback(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    payloads = []
    member_requests = []
    _install_fake_aiohttp(
        monkeypatch, urls, member_status=500, member_requests=member_requests,
        payloads=payloads,
    )
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(pconfig, ROOM, "private ordinary body")

    assert result["success"] is True
    assert len(member_requests) == 1
    assert payloads
    assert all("private ordinary body" not in payload["body"] for payload in payloads)
    assert any("needs attention" in payload["body"] for payload in payloads)
    assert all(payload["m.mentions"] == {"user_ids": [PM]} for payload in payloads)


@pytest.mark.asyncio
async def test_standalone_split_send_preserves_all_event_ids(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch, mode="off")
    urls = []
    _install_fake_aiohttp(monkeypatch, urls)
    monkeypatch.setattr(matrix_adapter, "MATRIX_MAX_MESSAGE_LENGTH_CEILING", 5)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(pconfig, ROOM, "abcdefghij")

    assert result["success"] is True
    assert len(urls) > 1
    assert result["delivered_message_ids"] == [
        f"$event{index}" for index in range(1, len(urls) + 1)
    ]


@pytest.mark.asyncio
async def test_standalone_partial_split_preserves_landed_ids(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch, mode="off")
    urls = []
    _install_fake_aiohttp(monkeypatch, urls, fail_calls={2})
    monkeypatch.setattr(matrix_adapter, "MATRIX_MAX_MESSAGE_LENGTH_CEILING", 5)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(pconfig, ROOM, "abcdefghij")

    assert result.get("success") is not True
    assert result["delivery"] == "partial"
    assert result["delivered_message_ids"] == ["$event1"]


@pytest.mark.asyncio
async def test_standalone_redirect_failure_preserves_landed_chunk_ids(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    _install_fake_aiohttp(monkeypatch, urls, fail_calls={2, 4})
    monkeypatch.setattr(matrix_adapter, "MATRIX_MAX_MESSAGE_LENGTH_CEILING", 5)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, f"hello {EVAN} " + "x" * 100,
    )

    assert len(urls) == 4
    assert not result.get("success", False)
    assert result.get("delivery") == "partial"
    assert result.get("delivered_message_ids") == ["$event1", "$event3"]
    assert result["alert_redirect_state"]["delivery"] == "partial"


@pytest.mark.asyncio
async def test_standalone_redirect_chunks_have_distinct_stable_transaction_ids(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    _install_fake_aiohttp(monkeypatch, urls, fail_calls={2})
    monkeypatch.setattr(matrix_adapter, "MATRIX_MAX_MESSAGE_LENGTH_CEILING", 5)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, f"hello {EVAN} " + "x" * 100,
    )

    assert result["success"] is True
    assert len(urls) >= 4
    transactions = [url.rsplit("/", 1)[-1] for url in urls]
    # The first attempt stops at its failed second chunk; the retry resumes
    # at that same chunk with the same transaction id, never replaying chunk zero.
    assert transactions[0] != transactions[1]
    assert transactions[1] == transactions[2]
    assert transactions[2] != transactions[3]
    assert transactions[0] not in transactions[2:]
    retry = transactions[2:]
    assert len(set(retry)) == len(retry)


@pytest.mark.asyncio
async def test_standalone_redirect_chunks_fit_serialized_event_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    _adapter(tmp_path, monkeypatch)
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, "\x01" * 15000 + " " + EVAN,
    )

    assert result.get("success") is True
    assert len(payloads) > 1
    assert all(_content_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)


@pytest.mark.asyncio
async def test_standalone_redirect_uses_scoped_homeserver_fallback(tmp_path, monkeypatch):
    import agent.secret_scope
    from plugins.platforms.matrix import alert_routing as matrix_routing

    urls = []
    _install_fake_aiohttp(monkeypatch, urls)
    monkeypatch.setattr(
        agent.secret_scope, "get_secret",
        lambda name, default="": (
            "https://scoped.example.invalid" if name == "MATRIX_HOMESERVER" else default
        ),
    )
    pconfig = PlatformConfig(enabled=True, token="token", extra={})

    event_id = await matrix_routing._post_standalone(
        pconfig, ALERTS, {"body": "hello", "m.mentions": {}},
    )

    assert event_id == "$event1"
    assert urls[0].startswith("https://scoped.example.invalid/")


@pytest.mark.asyncio
async def test_redirect_result_carries_actual_destination_and_state(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)

    result = await adapter.send(ROOM, f"hello {EVAN}")

    assert result.success
    raw = result.raw_response
    assert raw["alert_redirect"] is True
    assert raw["alert_destination"] == {"platform": "matrix", "chat_id": ALERTS}
    assert raw["alert_redirect_state"]["delivery"] == "delivered"
    assert raw["alert_redirect_state"]["next_chunk_index"] == 1


@pytest.mark.asyncio
async def test_standalone_redirect_result_carries_actual_destination(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    _install_fake_aiohttp(monkeypatch, urls)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(pconfig, ROOM, f"hello {EVAN}")

    assert result["success"] is True
    assert result["chat_id"] == ALERTS
    assert result["alert_redirect"] is True
    assert result["alert_destination"] == {"platform": "matrix", "chat_id": ALERTS}
    assert result["alert_redirect_state"]["delivery"] == "delivered"
    assert result["alert_redirect_state"]["next_chunk_index"] == 1


@pytest.mark.asyncio
async def test_standalone_redirect_sizes_after_deputy_mention_replacement(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix import adapter as matrix_adapter
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    _adapter_path = _adapter(tmp_path, monkeypatch)
    policy_path = _adapter_path[1]
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    deputy = "@pm:" + "p" * 200 + ":example.org"
    policy["deputy"] = deputy
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    alert_routing._POLICY_CACHE.clear()
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, "\x01" * 8000 + " " + EVAN,
    )

    assert result["success"] is True
    assert payloads
    assert all(_content_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)
    assert all(payload["m.mentions"] == {"user_ids": [deputy]} for payload in payloads)
    assert all(EVAN not in json.dumps(payload, ensure_ascii=False) for payload in payloads)


@pytest.mark.asyncio
async def test_standalone_relation_metadata_is_included_in_cap(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix import adapter as matrix_adapter
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    _adapter_result = _adapter(tmp_path, monkeypatch, mode="off")
    policy_path = _adapter_result[1]
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    deputy = "@pm:" + "p" * 200 + ":example.org"
    policy["deputy"] = deputy
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    alert_routing._POLICY_CACHE.clear()
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, "\x01" * 8000 + " " + EVAN, thread_id="$thread-root",
    )

    assert result["success"] is True
    assert payloads
    assert all(_content_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)
    assert all(
        payload["m.relates_to"]["event_id"] == "$thread-root"
        for payload in payloads
    )


@pytest.mark.asyncio
async def test_standalone_redirect_actual_json_encoder_stays_within_cap(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _content_bytes

    _adapter(tmp_path, monkeypatch)
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, "界" * 8000 + " " + EVAN,
    )

    assert result["success"] is True
    assert payloads
    assert all(_content_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)
    assert all(
        len(json.dumps(payload).encode("utf-8")) <= _MAX_CONTENT_BYTES
        for payload in payloads
    )


@pytest.mark.asyncio
async def test_matrix_send_core_preserves_redirect_provenance():
    from gateway.outbound.senders import _matrix_send_core
    from gateway.platforms.base import SendResult

    class Adapter:
        async def send(self, chat_id, message, **kwargs):
            return SendResult(
                success=True, message_id="$event1",
                raw_response={
                    "alert_redirect": True,
                    "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
                    "alert_redirect_state": {"delivery": "delivered"},
                },
            )

    result = await _matrix_send_core(Adapter(), ROOM, "hello", [], {})

    assert result["chat_id"] == ALERTS
    assert result["alert_redirect"] is True
    assert result["alert_destination"] == {"platform": "matrix", "chat_id": ALERTS}
    assert result["alert_redirect_state"]["delivery"] == "delivered"


@pytest.mark.asyncio
async def test_prerouted_standalone_redirect_preserves_deputy_and_state(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )
    message = PM + "\n" + "x" * 20000
    metadata = {
        "alert_redirect": True, "alert_deputy": PM, "alert_route_checked": True,
        "cron": True, "job_id": "job-1",
    }

    result = await matrix_adapter._standalone_send(
        pconfig, ALERTS, message, routing_metadata=metadata,
    )

    assert result["success"] is True
    assert len(payloads) > 1
    assert all(payload["m.mentions"] == {"user_ids": [PM]} for payload in payloads)
    assert all(payload["body"].startswith(PM + "\n") for payload in payloads)
    assert result["alert_redirect_state"]["next_chunk_index"] == len(payloads)
    assert result["alert_redirect_state"]["delivered_message_ids"] == result["delivered_message_ids"]


def test_redirect_provenance_uses_raw_ids_when_result_tuple_is_empty():
    from gateway.platforms.base import SendResult
    from plugins.platforms.matrix.adapter import _with_redirect_provenance

    result = SendResult(
        success=False,
        raw_response={"delivery": "partial", "delivered_message_ids": ["$event1"]},
    )

    annotated = _with_redirect_provenance(result, ALERTS)

    assert annotated.raw_response["alert_redirect_state"]["delivered_message_ids"] == ["$event1"]


@pytest.mark.asyncio
async def test_send_via_adapter_preserves_redirect_destination(monkeypatch):
    from gateway.config import Platform
    from gateway.outbound import send as outbound
    from gateway.platforms.base import SendResult

    class Adapter:
        async def send(self, chat_id, content, metadata=None):
            return SendResult(
                success=True, message_id="$event1",
                raw_response={
                    "alert_redirect": True,
                    "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
                    "alert_redirect_state": {"delivery": "delivered"},
                },
            )

    adapter = Adapter()
    monkeypatch.setattr(outbound, "_live_adapter", lambda *args, **kwargs: (object(), adapter))

    async def dispatch(_runner, coro, *_args, **_kwargs):
        return await coro()

    monkeypatch.setattr(outbound, "_dispatch_on_gateway_loop", dispatch)
    result = await outbound._send_via_adapter(
        Platform.MATRIX, PlatformConfig(enabled=True, token="token"), ROOM, "hello",
    )

    assert result["chat_id"] == ALERTS
    assert result["alert_redirect"] is True


@pytest.mark.asyncio
async def test_matrix_send_core_routes_media_to_redirect_destination(tmp_path):
    from gateway.outbound.senders import _matrix_send_core
    from gateway.platforms.base import SendResult

    class Adapter:
        def __init__(self):
            self.media_chat_id = None
            self.media_metadata = None

        async def send(self, chat_id, message, **kwargs):
            return SendResult(
                success=True, message_id="$text",
                raw_response={
                    "alert_redirect": True,
                    "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
                    "alert_redirect_state": {"delivery": "delivered"},
                },
            )

        async def send_document(self, chat_id, path, **kwargs):
            self.media_chat_id = chat_id
            self.media_metadata = kwargs.get("metadata")
            return SendResult(success=True, message_id="$media")

    adapter = Adapter()
    media = tmp_path / "note.txt"
    media.write_text("attachment", encoding="utf-8")

    result = await _matrix_send_core(
        adapter, ROOM, "hello", [(str(media), False)], {"thread_id": "$original-thread"},
    )

    assert adapter.media_chat_id == ALERTS
    assert "thread_id" not in (adapter.media_metadata or {})
    assert result["chat_id"] == ALERTS
    assert result["alert_redirect"] is True


@pytest.mark.asyncio
async def test_redirected_text_drops_original_thread_relation(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch)

    result = await adapter.send(ROOM, f"hello {EVAN}", metadata={"thread_id": "$original-thread"})

    assert result.success
    content = adapter._client.calls[0][2]
    assert content["m.mentions"] == {"user_ids": [PM]}
    assert "m.relates_to" not in content


@pytest.mark.asyncio
async def test_standalone_redirect_drops_original_thread_relation(tmp_path, monkeypatch):
    from plugins.platforms.matrix import adapter as matrix_adapter

    _adapter(tmp_path, monkeypatch)
    urls = []
    payloads = []
    _install_fake_aiohttp(monkeypatch, urls, payloads=payloads)
    pconfig = PlatformConfig(
        enabled=True, token="token",
        extra={"homeserver": "https://matrix.example.org"},
    )

    result = await matrix_adapter._standalone_send(
        pconfig, ROOM, f"hello {EVAN}", thread_id="$original-thread",
    )

    assert result["success"] is True
    assert payloads
    assert all("m.relates_to" not in payload for payload in payloads)
