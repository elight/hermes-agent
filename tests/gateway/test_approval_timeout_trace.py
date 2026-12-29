"""A timed-out approval must leave a durable death marker (gate deaths of 2026-12-03).

Three gates died with zero markers: the m.replace card edit was the only trace, and when the
run was no longer current — or the room was gone — the notice path fell silent at DEBUG level.
Audits and the stale-approval watchdog need one line that ALWAYS exists on timeout:
"Exec approval <request_id> timed out". Pinning: the marker fires before the run-still-current
gate, names the request, and a failed notice (edit AND fallback send) escalates to WARNING
instead of vanishing at DEBUG.
"""

from types import SimpleNamespace

import logging
import pytest

from gateway import run_turn_runner_approval_settle as settle_mod


class _Runner:
    def __init__(self, *, current: bool):
        self.scheduled = []
        self._ctx = SimpleNamespace(session_key="telegram:1", _run_still_current=lambda: current)

    def _schedule(self, coro, label):
        coro.close()
        self.scheduled.append(label)


def _capture_settle(monkeypatch):
    hooks = {}
    monkeypatch.setattr("tools.approval.register_gateway_settle", lambda sk, rid, fn: hooks.__setitem__(rid, fn))
    return hooks


def test_timeout_marker_is_written_even_when_the_run_moved_on(monkeypatch, caplog):
    """The silent skip: run no longer current used to erase every trace of the dead gate."""
    hooks = _capture_settle(monkeypatch)
    runner = _Runner(current=False)
    settle_mod.register_timeout_notice(runner, {"request_id": "r-dead"}, command="rm x", card_message_id="42")
    with caplog.at_level(logging.INFO, logger="gateway.run_turn_runner_approval_settle"):
        hooks["r-dead"]("timeout")
    assert [r for r in caplog.records if "Exec approval r-dead timed out" in r.getMessage()]
    assert runner.scheduled == []  # the gate stays skipped; only the marker is new


def test_timeout_marker_fires_for_a_current_run_too(monkeypatch, caplog):
    hooks = _capture_settle(monkeypatch)
    runner = _Runner(current=True)
    settle_mod.register_timeout_notice(runner, {"request_id": "r-live"}, command="rm x", card_message_id=None)
    with caplog.at_level(logging.INFO, logger="gateway.run_turn_runner_approval_settle"):
        hooks["r-live"]("timeout")
    assert [r for r in caplog.records if "Exec approval r-live timed out" in r.getMessage()]
    assert len(runner.scheduled) == 1  # notice still posted for a live run


@pytest.mark.parametrize("reason", ["answered", "interrupted", "notify_failed"])
def test_resolved_reasons_leave_no_timeout_marker(monkeypatch, caplog, reason):
    hooks = _capture_settle(monkeypatch)
    runner = _Runner(current=True)
    settle_mod.register_timeout_notice(runner, {"request_id": "r-ok"}, command="ls", card_message_id="7")
    with caplog.at_level(logging.INFO, logger="gateway.run_turn_runner_approval_settle"):
        hooks["r-ok"](reason)
    assert not [r for r in caplog.records if "timed out" in r.getMessage()]
    assert runner.scheduled == []


@pytest.mark.asyncio
async def test_dead_notice_path_warns_and_names_the_request(monkeypatch, caplog):
    """Room left / event gone: edit raises AND the fallback send raises. DEBUG hid the death."""

    class _DeadAdapter:
        def max_message_length_for_chat(self, chat_id):
            return 4096

        def message_len_fn_for_chat(self, chat_id):
            return len

        async def edit_message(self, chat_id, message_id, content):
            raise RuntimeError("M_UNRECOGNIZED")

        async def send(self, chat_id, content, metadata=None):
            raise RuntimeError("cannot send message to room: not joined")

    monkeypatch.setattr("gateway.bot_peer_notices.automatic_notices_allowed", lambda src: True)
    ctx = SimpleNamespace(_status_adapter=_DeadAdapter(), _status_chat_id="c", _status_thread_metadata=None,
                          source=None)
    with caplog.at_level(logging.DEBUG, logger="gateway.run_turn_runner_approval_settle"):
        await settle_mod._post_timeout_notice(ctx, "ls", "card-9", 300, request_id="r-gone")
    warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("r-gone" in m and "timed out" in m.lower() for m in warns), warns


@pytest.mark.asyncio
async def test_failed_card_edit_still_delivers_the_notice_as_a_reply(monkeypatch):
    """The in-thread reply is the visible death marker when the m.replace edit cannot land."""
    calls = []

    class _EditFailAdapter:
        def max_message_length_for_chat(self, chat_id):
            return 4096

        def message_len_fn_for_chat(self, chat_id):
            return len

        async def edit_message(self, chat_id, message_id, content):
            calls.append(("edit", message_id))
            return SimpleNamespace(success=False)

        async def send(self, chat_id, content, metadata=None):
            calls.append(("send", content))
            return SimpleNamespace(success=True)

    monkeypatch.setattr("gateway.bot_peer_notices.automatic_notices_allowed", lambda src: True)
    ctx = SimpleNamespace(_status_adapter=_EditFailAdapter(), _status_chat_id="c", _status_thread_metadata=None,
                          source=None)
    await settle_mod._post_timeout_notice(ctx, "ls", "card-9", 300, request_id="r1")
    assert [kind for kind, _ in calls] == ["edit", "send"]
