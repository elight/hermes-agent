"""Tests for Matrix outbound message length configuration (#53026)."""

import pytest

from gateway.config import PlatformConfig


def _make_adapter(**extra):
    from plugins.platforms.matrix.adapter import MatrixAdapter

    config = PlatformConfig(
        enabled=True,
        token="syt_test_token",
        extra={
            "homeserver": "https://matrix.example.org",
            "user_id": "@bot:example.org",
            **extra,
        },
    )
    return MatrixAdapter(config)


class TestMatrixMaxMessageLength:

    def test_extra_override(self):
        adapter = _make_adapter(max_message_length=12000)
        assert adapter.max_message_length == 12000
        assert adapter._SPLIT_THRESHOLD == 11900

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("MATRIX_MAX_MESSAGE_LENGTH", "9000")
        adapter = _make_adapter()
        assert adapter.max_message_length == 9000

    @pytest.mark.asyncio
    async def test_outbound_path_uses_adapter_configured_limit(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from gateway import alert_routing
        from gateway.config import Platform, PlatformConfig
        from gateway.outbound import send, senders
        from plugins.platforms.matrix.adapter import MatrixAdapter

        class Client:
            def __init__(self):
                self.calls = []

            async def send_message_event(self, room_id, event_type, content):
                self.calls.append((str(room_id), content))
                return f"$event{len(self.calls)}"

        monkeypatch.setattr(
            alert_routing, "policy_file_path", lambda: tmp_path / "missing-policy.json",
        )
        adapter = MatrixAdapter(PlatformConfig(
            enabled=True,
            token="token",
            extra={
                "homeserver": "https://matrix.example.org",
                "user_id": "@ops:example.org",
                "max_message_length": 500,
            },
        ))
        adapter._owner_profile = "ops"
        adapter._user_id = "@ops:example.org"
        adapter._encryption = False
        adapter._text_batch_delay_seconds = 0
        adapter._client = Client()
        adapter._resolve_room_identity = AsyncMock(return_value=SimpleNamespace(
            chat_type="room", joined_member_count=2,
        ))
        adapter._get_room_member_ids = AsyncMock(
            return_value=["@ops:example.org", "@alice:example.org"],
        )
        monkeypatch.setattr(senders, "_live_adapter", lambda *args, **kwargs: (object(), adapter))
        monkeypatch.setattr(send, "_platform_max_length", lambda _platform: 15000)

        result = await send._send_to_platform(
            Platform.MATRIX, SimpleNamespace(enabled=True), "!room:example.org", "x" * 600,
        )

        assert result["success"] is True
        assert len(adapter._client.calls) > 1


