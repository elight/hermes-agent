"""The ``prompt.submit`` receipt stamp + INFO line at ws message receipt (t_23753f55).

The voice lane's 11.7 s dead gap (transcript back -> first turn activity, wiki
voice-gap-server-side-2026-12-09 fix 3) had NO server-side timestamp at ws message
receipt, so the renderer / ws-hop / dispatch-queue parts were inseparable. One INFO
line here, and the gateway admission line in ``gateway.session_controls`` carrying the
same ``corr`` id, split the leg. The stamp is a private JSON-RPC ENVELOPE key applied
server-side AFTER parse (a client-supplied ``_ws_corr`` never survives; params are never
touched), and only on the session-authority path, so the closed param contracts are
untouched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from tests.waiting import async_wait_until
from tui_gateway import ws as ws_mod

_CORR_RE = re.compile(r"corr=([0-9a-f]{10})\b")


class _ScriptedWS:
    """Fake starlette WebSocket whose inbound is a queue; ``None`` means "client disconnect"."""

    def __init__(self, inbound: asyncio.Queue) -> None:
        self._inbound = inbound
        self.sent: list[dict] = []

    async def accept(self):
        pass

    async def send_text(self, line):
        self.sent.append(json.loads(line))

    async def receive_text(self):
        frame = await self._inbound.get()
        if frame is None:
            raise ws_mod._WebSocketDisconnect()
        return frame if isinstance(frame, str) else json.dumps(frame)

    async def close(self, code=1001, reason=""):
        self._inbound.put_nowait(None)


class _RecordingAuthorityConnection:
    """Stands in for ``AuthorityConnection``: records the frame the reader forwarded."""

    def __init__(self) -> None:
        self.actor = type("A", (), {"profile_id": "p"})()
        self.seen: list[dict] = []

    async def dispatch(self, request):
        self.seen.append(request)
        return {"jsonrpc": "2.0", "result": {"ok": True}, "id": request.get("id")}

    def awaits_profile_start(self, req, held):
        return None

    async def close(self):
        pass


def _submit_frame(req_id="ps-1", **params) -> str:
    frame = {"jsonrpc": "2.0", "id": req_id, "method": "prompt.submit",
             "params": {"session_id": "sid-1", "submission_id": "sub-1", "text": "hello world"}}
    frame["params"].update(params)
    return json.dumps(frame)


async def _run_one_frame(monkeypatch, frame: str) -> tuple[_RecordingAuthorityConnection, _ScriptedWS]:
    """One inbound frame through handle_ws, forwarded through the recording authority
    connection, then the client leaves. Returns the recorder (with the forwarded frame)."""
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)
    recorder = _RecordingAuthorityConnection()
    monkeypatch.setattr(ws_mod, "_authority_connection", lambda *a, **k: recorder)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        inbound.put_nowait(frame)
        await async_wait_until(lambda: any(m.get("id") == "ps-1" for m in ws.sent),
                               what="reply to the inbound frame")
        inbound.put_nowait(None)
        await async_wait_until(lambda: task.done(), timeout=30.0, what="handler exit")
        await task

    await asyncio.wait_for(main(), timeout=60.0)
    return recorder, ws


def test_prompt_submit_is_stamped_and_logged_once(monkeypatch, caplog):
    """Receipt proof: the forwarded frame carries a server-minted envelope corr, params stay
    untouched, AND one INFO line names the same corr — that pair is what splits the 11.7 s leg."""
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")
    recorder, _ws = asyncio.run(_run_one_frame(monkeypatch, _submit_frame(voice_turn=True)))

    forwarded = recorder.seen[0]
    stamped = forwarded["_ws_corr"]
    assert re.fullmatch(r"[0-9a-f]{10}", stamped)
    assert "_ws_corr" not in forwarded["params"], "the stamp rides the envelope, never params"

    receipts = [r for r in caplog.records
                if r.name == "tui_gateway.ws" and "prompt.submit received" in r.getMessage()]
    assert len(receipts) == 1, caplog.text
    line = receipts[0].getMessage()
    logged = _CORR_RE.search(line)
    assert logged is not None and logged.group(1) == stamped, "log corr must match the stamped id"
    assert "session=sid-1" in line and "chars=11" in line and "voice=1" in line
    assert "hello world" not in line, "the user's words never ride the log line"


def test_non_submit_frames_are_never_stamped_or_logged(monkeypatch, caplog):
    """Volume guard: heartbeat-adjacent ordinary RPCs keep zero INFO receipt lines and no
    private key — only the turn-bearing verb is observed."""
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")
    recorder, _ws = asyncio.run(_run_one_frame(
        monkeypatch, json.dumps({"jsonrpc": "2.0", "id": "ps-1", "method": "session.info",
                                 "params": {"session_id": "sid-1"}})))

    assert "_ws_corr" not in recorder.seen[0]
    assert not [r for r in caplog.records
                if r.name == "tui_gateway.ws" and "prompt.submit received" in r.getMessage()]


def test_client_supplied_corr_never_survives(monkeypatch, caplog):
    """The stamp is server authority applied AFTER parse: a forged envelope ``_ws_corr`` on
    the wire is overwritten, so corr always names a frame this server actually received."""
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")
    forged = json.dumps({"jsonrpc": "2.0", "id": "ps-1", "method": "prompt.submit",
                         "_ws_corr": "forged-abc",
                         "params": {"session_id": "sid-1", "submission_id": "sub-1",
                                    "text": "hello world"}})
    recorder, _ws = asyncio.run(_run_one_frame(monkeypatch, forged))

    stamped = recorder.seen[0]["_ws_corr"]
    assert stamped != "forged-abc"
    assert re.fullmatch(r"[0-9a-f]{10}", stamped)


def test_non_dict_params_never_raise_at_receipt(monkeypatch, caplog):
    """Receipt stamping must not crash on a malformed frame — the authority refuses it with
    ``invalid_params`` downstream; the receipt line still lands (a refusing prompt.submit is
    also a data point on the leg)."""
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")
    recorder, _ws = asyncio.run(_run_one_frame(
        monkeypatch, json.dumps({"jsonrpc": "2.0", "id": "ps-1", "method": "prompt.submit",
                                 "params": "not-a-dict"})))

    assert recorder.seen[0]["params"] == "not-a-dict"
    receipts = [r for r in caplog.records
                if r.name == "tui_gateway.ws" and "prompt.submit received" in r.getMessage()]
    assert len(receipts) == 1 and "corr=" in receipts[0].getMessage()
