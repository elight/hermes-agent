"""Outbound session mirrors must follow redirect provenance, not the original target."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from gateway.outbound import send as outbound

ROOM = "!room:example.org"
ALERTS = "!alerts:example.org"


def _run_handle(monkeypatch, send_result):
    mirrors = []

    async def fake_send(*args, **kwargs):
        return send_result

    def fake_mirror(*args, **kwargs):
        mirrors.append((args, kwargs))
        return True

    monkeypatch.setattr(outbound, "prepare_send_message_platforms", lambda: None)
    monkeypatch.setattr(outbound, "_resolve_tool_target", lambda *args: ("matrix", ROOM, None, None))
    monkeypatch.setattr(outbound, "_resolve_platform_config", lambda *args: (None, SimpleNamespace(), None, None))
    monkeypatch.setattr(outbound, "_authorize_relay_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(outbound, "_maybe_skip_cron_duplicate_send", lambda *args: None)
    monkeypatch.setattr(outbound, "_send_to_platform", fake_send)
    monkeypatch.setattr(outbound, "_mirror_sent_message", fake_mirror)
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: SimpleNamespace())
    monkeypatch.setattr("model_tools._run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr("tools.interrupt.is_interrupted", lambda: False)
    monkeypatch.setattr(
        "gateway.platforms.base.BasePlatformAdapter.extract_media",
        lambda message: ([], message),
    )
    monkeypatch.setattr(
        "gateway.platforms.base.BasePlatformAdapter.filter_media_delivery_paths",
        lambda media, dropped=None: media,
    )

    raw = outbound._handle_send({"target": f"matrix:{ROOM}", "message": "hello"})
    return json.loads(raw), mirrors


def test_redirected_send_suppresses_original_room_mirror(monkeypatch):
    result, mirrors = _run_handle(monkeypatch, {
        "success": True,
        "platform": "matrix",
        "chat_id": ALERTS,
        "message_id": "$event1",
        "alert_redirect": True,
        "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
        "alert_redirect_state": {"delivery": "delivered"},
    })

    assert result["success"] is True
    assert result.get("mirrored") is not True
    assert mirrors == []


def test_ordinary_send_keeps_session_mirror(monkeypatch):
    result, mirrors = _run_handle(monkeypatch, {
        "success": True,
        "platform": "matrix",
        "chat_id": ROOM,
        "message_id": "$event1",
    })

    assert result["mirrored"] is True
    assert mirrors == [(('matrix', ROOM, 'hello', None), {})]
