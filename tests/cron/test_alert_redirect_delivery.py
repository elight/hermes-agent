"""Cron bookkeeping must follow an alert redirect, never the original room."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from cron import scheduler_delivery as sd
from gateway import rich_sent_store
from gateway.inbound_reply_context import record_cron_delivery
from gateway.platforms.base import SendResult

EVAN = "@evan:llmbox.tail291e4.ts.net"
OPS = "@ops:llmbox.tail291e4.ts.net"
ROOM = "!room:example.org"
ALERTS = "!alerts:example.org"
WRAPPED = f"Cronjob Response: Disk watch\nprivate body {EVAN}"


def _target(**overrides):
    values = {
        "job": {"id": "job-1", "name": "Disk watch"},
        "is_relay": False,
        "platform_name": "matrix",
        "chat_id": ROOM,
        "where": f"matrix:{ROOM}",
        "standalone_in_flight": False,
        "mirror_this_target": True,
        "mirror_text": WRAPPED,
        "origin_user_id": OPS,
        "thread_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_redirected_receipt_is_not_written_to_original_room(monkeypatch):
    markers = []
    monkeypatch.setattr(
        rich_sent_store, "record_marker", lambda *args: markers.append(args)
    )
    result = SendResult(
        success=True,
        message_id="$event1",
        raw_response={
            "alert_redirect": True,
            "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
            "alert_redirect_state": {"delivery": "delivered"},
        },
    )

    record_cron_delivery("matrix", ROOM, WRAPPED, result)

    assert markers == []


def test_redirected_standalone_result_suppresses_original_room_bookkeeping(monkeypatch):
    markers = []
    mirrors = []
    monkeypatch.setattr(
        rich_sent_store, "record_marker", lambda *args: markers.append(args)
    )
    import gateway.mirror

    monkeypatch.setattr(
        gateway.mirror,
        "mirror_to_session",
        lambda *args, **kwargs: mirrors.append((args, kwargs)) or True,
    )

    def redirected_send(_target, _content, _media_files):
        return {
            "success": True,
            "platform": "matrix",
            "chat_id": ALERTS,
            "message_id": "$event1",
            "alert_redirect": True,
            "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
            "alert_redirect_state": {"delivery": "delivered"},
        }, None

    monkeypatch.setattr(sd, "_standalone_send", redirected_send)
    target = _target()

    assert sd._deliver_standalone(cast(Any, target), WRAPPED, [], [], []) is True
    assert markers == []
    assert mirrors == []


def test_redirect_state_suppresses_live_session_seed_and_mirror(monkeypatch):
    mirrors = []
    import gateway.mirror

    monkeypatch.setattr(
        gateway.mirror,
        "mirror_to_session",
        lambda *args, **kwargs: mirrors.append((args, kwargs)) or True,
    )
    target = _target(
        origin={},
        opened_thread_id=None,
        in_channel_surface=False,
        inchannel_continuable=False,
        is_dm_target=False,
        redirect_state={
            "alert_redirect": True,
            "alert_destination": {"platform": "matrix", "chat_id": ALERTS},
            "alert_redirect_state": {"delivery": "delivered"},
        },
    )

    sd._seed_live_delivery_sessions(cast(Any, target), "$event1")

    assert mirrors == []
