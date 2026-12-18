"""Teardown drop window: an inbound after handler withdrawal is spooled and acknowledged.

2026-12-07 01:23:51, ~63 s into a gateway stop: ``[Matrix] Dropping inbound message: no gateway
message handler is installed on this adapter``. The handler is withdrawn before the adapters are
torn down (egress must stay up for already-admitted work), but a sync-based platform keeps
delivering already-fetched events for a tick — every stop had a multi-minute exposure. Since
t_d73cf27e a drain-window inbound is never silent: it is spooled (the boot recovery pass writes it
back into the session transcript), acknowledged in chat with reply-class text, and logged per event.
A never-wired adapter is still the loud once-per-adapter ERROR (#102260), untouched.
"""
import json
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.shutdown_flush import INBOUND_TEARDOWN_DROP_REASON, recover_pending_spool


class _Adapter(BasePlatformAdapter):  # type: ignore[misc]
    gateway_runner = None  # type: ignore[assignment]

    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id, "type": "group"}

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append({"chat_id": chat_id, "content": content})
        return SendResult(success=True, message_id="1")


def _event():
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100group", chat_type="group",
                           user_id="u1", user_name="alice")
    return MessageEvent(text="@ops please answer", source=source, message_id="m42")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _spool_payloads(home):
    return [json.loads(p.read_text()) for p in (home / "pending_messages").glob("pending-*.json")]


@pytest.mark.asyncio
async def test_drain_window_inbound_is_spooled_acknowledged_and_warned(home, caplog):
    adapter = _Adapter()
    adapter.gateway_runner = SimpleNamespace(_draining=True)
    adapter._message_handler = None

    await adapter.handle_message(_event())

    payloads = _spool_payloads(home)
    assert len(payloads) == 1
    assert payloads[0]["reason"] == INBOUND_TEARDOWN_DROP_REASON
    assert payloads[0]["data"]["text"] == "@ops please answer"
    assert payloads[0]["session_key"]
    assert len(adapter.sent) == 1 and adapter.sent[0]["chat_id"] == "-100group"
    assert "saved" in adapter.sent[0]["content"]
    assert any("Inbound during teardown" in r.message and r.levelname == "WARNING"
               for r in caplog.records)


@pytest.mark.asyncio
async def test_spooled_teardown_drop_replays_into_the_transcript_at_boot(home):
    """The boot recovery pass (generic pending lane) must accept the payload without new code."""
    adapter = _Adapter()
    adapter.gateway_runner = SimpleNamespace(_draining=True)
    adapter._message_handler = None
    await adapter.handle_message(_event())

    appended = []
    fake = SimpleNamespace(messages=SimpleNamespace(append=lambda sid, msg: appended.append((sid, msg))))

    recovered, held_back = recover_pending_spool(
        fake, session_resolver=lambda key, *, not_after=None: ("sess-boot-1", fake))

    assert recovered == 1 and not held_back
    assert appended == [("sess-boot-1", appended[0][1])]
    assert appended[0][1].content == "@ops please answer"
    assert list((home / "pending_messages").glob("pending-*.json")) == []  # consumed on success


@pytest.mark.asyncio
async def test_never_wired_adapter_keeps_the_loud_once_error_not_the_teardown_path(home, caplog):
    """Not draining (misconfig / unwired): unchanged #102260 behaviour, no spool, no ack."""
    adapter = _Adapter()
    adapter.gateway_runner = SimpleNamespace(_draining=False)
    adapter._message_handler = None

    await adapter.handle_message(_event())
    await adapter.handle_message(_event())

    assert not (home / "pending_messages").exists() or not _spool_payloads(home)
    assert adapter.sent == []
    errors = [r for r in caplog.records if "no gateway message handler is installed" in r.message]
    assert len(errors) == 1  # once per adapter, unchanged


@pytest.mark.asyncio
async def test_no_runner_at_all_is_not_treated_as_teardown(home, caplog):
    """An adapter with no runner wired is a wiring defect, not a teardown: no spool, no ack."""
    adapter = _Adapter()  # gateway_runner defaults to None on the class
    adapter._message_handler = None

    await adapter.handle_message(_event())

    assert adapter.sent == []
    assert not (home / "pending_messages").exists() or not _spool_payloads(home)
    assert any("no gateway message handler is installed" in r.message for r in caplog.records)
