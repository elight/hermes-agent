"""Matrix outbound alert-routing tests using a fake homeserver."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig

EVAN = "@evan:llmbox.tail291e4.ts.net"
PM = "@pm:llmbox.tail291e4.ts.net"
OPS = "@ops:llmbox.tail291e4.ts.net"
ALERTS = "!gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o"
ROOM = "!room:llmbox.tail291e4.ts.net"


class _FakeClient:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []

    async def send_message_event(self, room_id, event_type, content):
        self.calls.append((str(room_id), event_type, deepcopy(content)))
        if self.fail:
            raise RuntimeError("matrix unavailable")
        return f"$event{len(self.calls)}"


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


def _adapter(tmp_path, monkeypatch, *, mode="on", seat="ops", members=None, fail=False):
    from gateway import alert_routing
    from plugins.platforms.matrix.adapter import MatrixAdapter

    policy_path = tmp_path / "state" / "alert-routing.json"
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(json.dumps(_policy(mode)), encoding="utf-8")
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
async def test_two_person_room_with_evan_redirects_without_a_mention(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, members=[OPS, EVAN])
    result = await adapter.send(ROOM, "ordinary report")
    assert result.success
    assert adapter._client.calls[0][0] == ALERTS


@pytest.mark.asyncio
async def test_libby_is_not_redirected(tmp_path, monkeypatch):
    adapter, _ = _adapter(tmp_path, monkeypatch, seat="libby")
    result = await adapter.send(ROOM, f"hello {EVAN}")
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
