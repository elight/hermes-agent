"""Kanban notices are explicit exemptions from unsolicited-alert redirects."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_kanban_notifier_marks_notice_metadata(monkeypatch):
    from gateway.kanban_watchers_notifier import _KanbanNotification
    import gateway.warning_notifications as warnings

    sent = []

    class Adapter:
        async def send(self, chat_id, message, metadata=None):
            sent.append((chat_id, message, metadata))
            return SimpleNamespace(success=True)

    async def present(callback, **kwargs):
        await callback()
        return True

    monkeypatch.setattr(warnings, "present_notification", present)
    notification = SimpleNamespace(
        sub={"chat_id": "!room:example.org", "delivery_metadata": {}},
        adapter=Adapter(),
        platform_str="matrix",
        task_id="task-1",
        board_slug="hermes-agent",
    )
    event = SimpleNamespace(kind="status", payload={})
    assert await _KanbanNotification._send_event(notification, event, "notice") is True
    assert sent[0][2]["kanban_notice"] is True
