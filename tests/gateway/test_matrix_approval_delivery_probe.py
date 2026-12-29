"""Approval-card delivery probe (t_4cfd1800 ②).

A Matrix HTTP 200 was treated as delivered-for-good. The fleet post-mortem
found a card accepted at 16:00 UTC and never visible in /sync afterwards —
zero markers, zero pages. Read the receipted event back once after a short
delay: if it is decisively gone (mautrix raises with http_status 404/403),
stop pretending the card is alive — leave a WARNING naming the request and
post a plain-text, mention-bearing fallback. An inconclusive read-back
(network flake, 5xx) is also WARNING-visible but never re-sends: a duplicate
card is worse than a warning when the homeserver is merely flaky.

The fakes here mirror the real client contract (mautrix): ``get_event``
returns the deserialized Event on success and RAISES carrying ``http_status``
/``errcode`` for every non-2xx. There is no response object with a
``status_code`` to poll — faking one here once hid a probe that classified
every healthy card as inconclusive and every real 404 as a shrug.
"""
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.matrix.adapter import MatrixAdapter


def _adapter():
    adapter = MatrixAdapter(PlatformConfig(
        enabled=True, token="syt_test_token",
        extra={"homeserver": "https://matrix.example.org", "user_id": "@bot:example.org"}))
    adapter._user_id = "@bot:example.org"
    return adapter


class _RequestError(Exception):
    """Mirrors mautrix MatrixRequestError: non-2xx arrives as an exception."""

    def __init__(self, http_status, errcode):
        super().__init__(f"{http_status} {errcode}")
        self.http_status = http_status
        self.errcode = errcode


class _Client:
    def __init__(self, get_event):
        self._get_event = get_event
        self.mxid = "@bot:example.org"

    async def get_event(self, room_id, event_id):
        return await self._get_event(room_id, event_id)


def _arm(adapter, client):
    adapter._client = client
    adapter._approval_prompts_by_event["$card"] = SimpleNamespace(
        message_id="$card", request_id="req-1", requester_user_id="@evan:example.org")


def _event():
    # mautrix returns the deserialized Event itself on success — not a response envelope.
    return SimpleNamespace(type="m.room.message", event_id="$card")


def _failing(http_status):
    async def get_event(room, ev):
        raise _RequestError(http_status, "m_not_found" if http_status == 404 else "m_forbidden")
    return get_event


@pytest.mark.asyncio
async def test_card_still_readable_passes_silently(monkeypatch, caplog):
    adapter = _adapter()
    calls = []

    async def get_event(room, ev):
        calls.append((room, ev))
        return _event()

    _arm(adapter, _Client(get_event))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert calls == [("!room:example.org", "$card")]
    assert caplog.text == ""  # alive: no false alarm, no warning spam on healthy cards


@pytest.mark.asyncio
async def test_gone_404_warns_and_posts_plain_text_fallback(monkeypatch, caplog):
    adapter = _adapter()
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append((chat_id, content))
        return SimpleNamespace(success=True, message_id="$fallback")

    adapter.send = send
    _arm(adapter, _Client(_failing(404)))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert "req-1" in caplog.text and "vanished" in caplog.text
    assert len(sent) == 1 and "req-1" in sent[0][1]
    # The fallback must reach the human: attention token above the body, MXID-derived.
    assert sent[0][1].splitlines()[0].strip() == "@evan:example.org"


@pytest.mark.asyncio
async def test_forbidden_403_counts_as_gone(monkeypatch, caplog):
    adapter = _adapter()
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        return SimpleNamespace(success=True, message_id="$fallback")

    adapter.send = send
    _arm(adapter, _Client(_failing(403)))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert "vanished" in caplog.text and len(sent) == 1


@pytest.mark.asyncio
async def test_inconclusive_5xx_warns_but_never_resends(monkeypatch, caplog):
    adapter = _adapter()
    sent = []

    async def send(*a, **k):
        sent.append(a)
        return SimpleNamespace(success=True)

    adapter.send = send
    _arm(adapter, _Client(_failing(503)))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert "req-1" in caplog.text          # visible to audits...
    assert sent == []                       # ...but no duplicate card on a flaky server


@pytest.mark.asyncio
async def test_read_back_exception_is_inconclusive_not_gone(monkeypatch, caplog):
    adapter = _adapter()
    sent = []

    async def send(*a, **k):
        sent.append(a)

    adapter.send = send

    async def get_event(room, ev):
        raise TimeoutError("homeserver unreachable")

    _arm(adapter, _Client(get_event))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert "req-1" in caplog.text and sent == []


@pytest.mark.asyncio
async def test_fallback_send_failure_still_leaves_the_warning(monkeypatch, caplog):
    """The death marker must not depend on the fallback send succeeding."""
    adapter = _adapter()

    async def send(*a, **k):
        raise RuntimeError("room left")

    adapter.send = send
    _arm(adapter, _Client(_failing(404)))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$card", "req-1")
    assert "vanished" in caplog.text  # audit trail survives a dead fallback


@pytest.mark.asyncio
async def test_probe_skipped_once_the_prompt_is_resolved(monkeypatch, caplog):
    """A resolved/expired card is expected to stop mattering: no probe noise."""
    adapter = _adapter()
    adapter._client = _Client(lambda r, e: pytest.fail("must not read back"))
    monkeypatch.setattr(MatrixAdapter, "_APPROVAL_DELIVERY_PROBE_DELAY_S", 0)
    with caplog.at_level("WARNING"):
        await adapter._approval_delivery_probe("!room:example.org", "$gone-already", "req-9")
    assert caplog.text == ""


@pytest.mark.asyncio
async def test_successful_card_send_arms_the_probe(monkeypatch):
    adapter = _adapter()
    adapter._client = SimpleNamespace(mxid="@bot:example.org")
    armed = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        return SimpleNamespace(success=True, message_id="$card")

    async def _no_reactions(*a, **k):
        return None

    adapter.send = send
    adapter._send_reaction = _no_reactions
    monkeypatch.setattr(MatrixAdapter, "_schedule_approval_delivery_probe",
                        lambda self, chat_id, event_id, request_id: armed.append((chat_id, event_id, request_id)))
    prompt = SimpleNamespace(
        chat_id="!room:example.org", session_key="agent:main:matrix:!room:example.org",
        text="⚠️ Exec approval required", choices=("once", "deny"), smart_denied=False,
        request_id="req-1", metadata={}, attention=())
    result = await adapter._send_exec_approval_prompt(prompt)
    assert result.success
    assert armed == [("!room:example.org", "$card", "req-1")]
