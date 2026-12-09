"""Approval prompts must open with a line-1 mention of a named human (audit 2026-11-28).

The Nov-28 Matrix audit found 173 of 185 gate events invisible to the human who had to answer
them: cards opened with the command fence, carried no mention, and mention-pinned rooms never
pinged. These tests pin the attention line: identity resolution order (metadata requester →
pending entry's requester → named approvers, never ``*``), and that a mention-capable adapter
receives the tokens and renders them on line 1 — on both the button card and the text fallback.
Platforms that do not advertise ``approval_attention_mentions`` must be untouched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import gateway.run as gateway_run  # module-level import on purpose; see observability suite
from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner

SESSION = "agent:main:matrix:room:!r"
APPROVAL = {"command": "rm -rf /tmp/x", "description": "recursive delete", "request_id": "req-1"}


def _runner(adapter, metadata, monkeypatch, home):
    (home / "config.yaml").write_text("display: {}")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setattr("gateway.platforms.base_exec_approval.approval_timeout_seconds", lambda: 300)
    runner = object.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(**{
        "_status_adapter": adapter, "_status_chat_id": "C1", "_status_thread_metadata": metadata,
        "session" + "_key": SESSION})
    runner._schedule = lambda coro, _label: SimpleNamespace(result=lambda timeout=None, _r=asyncio.run(coro): _r)
    runner._close_native_stream_boundary = lambda _why: None
    return runner


class _AttentionCardAdapter:
    """A button adapter for a platform that turns attention tokens into native mentions."""

    typed_command_prefix = "/"
    approval_attention_mentions = True

    def __init__(self):
        self.card_kwargs: dict[str, Any] = {}

    def pause_typing_for_chat(self, chat_id: str) -> None:
        return None

    async def send_exec_approval(self, *a: Any, **k: Any) -> SendResult:
        self.card_kwargs = k
        return SendResult(success=True, message_id="card-1")

    async def send(self, chat_id: str, message: str, **k: Any) -> SendResult:
        return SendResult(success=True, message_id="m2")


class _PlainAdapter(_AttentionCardAdapter):
    """Same platform capability, no button card: the text fallback must carry the mention too."""

    def __init__(self):
        super().__init__()
        self.sent: list[str] = []

    async def send_exec_approval(self, *a: Any, **k: Any) -> SendResult:
        self.card_kwargs = k
        return SendResult(success=False, error="Not connected")

    async def send(self, chat_id: str, message: str, **k: Any) -> SendResult:
        self.sent.append(message)
        return SendResult(success=True, message_id="t1")


def test_attention_prefers_the_turn_requester(tmp_path, monkeypatch):
    adapter = _AttentionCardAdapter()
    runner = _runner(adapter, {"requester_user_id": "@evan:matrix.example"}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.card_kwargs.get("attention") == ("@evan:matrix.example",)


def test_attention_falls_back_to_the_pending_authority(tmp_path, monkeypatch):
    """No metadata requester (cron/wake turns): the queued entry's authority names the human.

    ``*`` means "anyone admitted" — not a person — and must never become a mention."""
    rows = [{"request_id": "other", "requester_id": ""},
            {"request_id": "req-1", "requester_id": "", "approvers": ["@evan:matrix.example", "*"]}]
    monkeypatch.setattr("tools.approval.list_gateway_approval_authority", lambda sk: rows)
    adapter = _AttentionCardAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.card_kwargs.get("attention") == ("@evan:matrix.example",)


def test_attention_names_the_requester_over_the_approvers(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.approval.list_gateway_approval_authority",
                        lambda sk: [{"request_id": "req-1", "requester_id": "@asker:m", "approvers": ["@boss:m"]}])
    adapter = _AttentionCardAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.card_kwargs.get("attention") == ("@asker:m",)


def test_attention_is_empty_when_nobody_is_named(tmp_path, monkeypatch):
    """``approvers: ["*"]`` (the default) names no one: no line, no invented mention."""
    monkeypatch.setattr("tools.approval.list_gateway_approval_authority",
                        lambda sk: [{"request_id": "req-1", "requester_id": "", "approvers": ["*"]}])
    adapter = _AttentionCardAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.card_kwargs.get("attention") == ()


def test_attention_survives_an_authority_lookup_failure(tmp_path, monkeypatch):
    def _boom(session_key):
        raise RuntimeError("queue gone")

    monkeypatch.setattr("tools.approval.list_gateway_approval_authority", _boom)
    adapter = _AttentionCardAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))  # must not raise: the prompt still goes out
    assert adapter.card_kwargs.get("attention") == ()


def test_text_fallback_opens_with_the_mention_line(tmp_path, monkeypatch):
    """The plain-text path has no card to decorate; the mention must be line 1 of the sent text."""
    monkeypatch.setattr("tools.approval.list_gateway_approval_authority",
                        lambda sk: [{"request_id": "req-1", "requester_id": "@evan:matrix.example"}])
    adapter = _PlainAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.sent, "text fallback did not send"
    assert adapter.sent[0].splitlines()[0].strip() == "@evan:matrix.example"


def test_adapters_without_mention_support_are_untouched(tmp_path, monkeypatch):
    """No ``approval_attention_mentions`` (Telegram etc.): no attention kwarg content, no prepended line."""

    class _NoMentionAdapter(_AttentionCardAdapter):
        approval_attention_mentions = False

    monkeypatch.setattr("tools.approval.list_gateway_approval_authority",
                        lambda sk: [{"request_id": "req-1", "requester_id": "@evan:matrix.example"}])
    adapter = _NoMentionAdapter()
    runner = _runner(adapter, {}, monkeypatch, tmp_path)
    runner._approval_notify_sync(dict(APPROVAL))
    assert adapter.card_kwargs.get("attention", ()) == ()


def _matrix_adapter(**extra):
    from gateway.config import PlatformConfig
    from plugins.platforms.matrix.adapter import MatrixAdapter

    adapter = MatrixAdapter(PlatformConfig(
        enabled=True, token="syt_test_token",
        extra={"homeserver": "https://matrix.example.org", "user_id": "@bot:example.org", **extra}))
    adapter._user_id = "@bot:example.org"
    adapter._client = SimpleNamespace(mxid="@bot:example.org")
    return adapter


def _capture_prompt_send(adapter):
    sent: list[str] = []

    async def _send(chat_id, text, metadata=None, **kw):
        sent.append(text)
        return SendResult(success=True, message_id="$ev")

    async def _no_reactions(*a, **k):
        return None

    adapter.send = _send
    adapter._send_reaction = _no_reactions
    return sent


def _approval_prompt(**over):
    from gateway.platforms.base import ExecApprovalPrompt

    fields = dict(chat_id="!room:example.org", session_key=SESSION, text="\u26a0\ufe0f Exec approval required",
                  actions=[("Approve once", "once", "primary"), ("Deny", "deny", "danger")],
                  command="rm -rf /tmp/x", description="recursive delete", smart_denied=False,
                  request_id="req-1")
    fields.update(over)
    return ExecApprovalPrompt(**fields)


@pytest.mark.asyncio
async def test_matrix_card_renders_attention_on_line_1():
    adapter = _matrix_adapter()
    sent = _capture_prompt_send(adapter)
    result = await adapter._send_exec_approval_prompt(_approval_prompt(attention=("@evan:example.org",)))
    assert result.success
    assert sent[0].splitlines()[0].strip() == "@evan:example.org"
    # The mention sits ABOVE the prompt body: pinned/push clients key on the opening line.
    assert sent[0].index("@evan:example.org") < sent[0].index("\u26a0\ufe0f")


@pytest.mark.asyncio
async def test_matrix_card_uses_pinned_handles_when_no_identity_is_known():
    adapter = _matrix_adapter(approval_mention_handles="@evan")
    sent = _capture_prompt_send(adapter)
    await adapter._send_exec_approval_prompt(_approval_prompt())  # prompt.attention empty
    assert sent[0].splitlines()[0].strip() == "@evan"


@pytest.mark.asyncio
async def test_matrix_card_is_unchanged_when_nobody_is_named():
    adapter = _matrix_adapter()
    sent = _capture_prompt_send(adapter)
    await adapter._send_exec_approval_prompt(_approval_prompt())
    assert not sent[0].startswith("@")


def test_matrix_declares_attention_mentions_and_exposes_configured_handles():
    from gateway.config import PlatformConfig
    from plugins.platforms.matrix.adapter import MatrixAdapter

    assert MatrixAdapter.approval_attention_mentions is True
    pinned = MatrixAdapter(PlatformConfig(
        enabled=True, token="syt", extra={"homeserver": "https://m", "user_id": "@bot:m",
                                          "approval_mention_handles": "@evan, @ops:other.example"}))
    assert set(pinned.approval_attention_handles) == {"@evan", "@ops:other.example"}
    assert _matrix_adapter().approval_attention_handles == ()
