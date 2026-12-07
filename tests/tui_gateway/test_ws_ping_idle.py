"""Regression tests for the server-side heartbeat-idle dead-peer backstop.

TCP/protocol keepalives cannot see through an overlay network: on Tailscale the socket terminates at
the local daemon, so probes keep succeeding after the far app is gone, ``receive_text`` never sees
EOF, and ``handle_ws``'s disconnect teardown (detach, orphan reap, notification-poller stop) never
runs. The 2026-12-06 flap incident measured ~17 such half-open legs from ONE desktop, each pinning a
session and its ``tui-notif-poller-<sid>`` thread (serve_threads 109 -> 213 in 3h, load-independent).

The fix: a client that has proven it heartbeats (``gateway.ping`` from desktop/web, bare ``ping``
from Vory — the ``_WS_READER_HEARTBEAT_RESULTS`` table) and then delivers NOTHING for
``_WS_PING_IDLE_S`` has a dead leg — the server closes it so the existing teardown/reap/reattach
machinery runs. Clients that never ping are left exactly as before.
"""

from __future__ import annotations

import asyncio
import json

from tests.waiting import async_wait_until
from tui_gateway import server
from tui_gateway import ws as ws_mod


def _idle(monkeypatch, idle_s: float = 0.2, check_s: float = 0.02) -> None:
    """Shorten the watchdog for the test; the watchdog re-reads these module globals per wake."""
    monkeypatch.setattr(ws_mod, "_WS_PING_IDLE_S", idle_s)
    monkeypatch.setattr(ws_mod, "_WS_PING_IDLE_CHECK_S", check_s)
    # Keep the grace-reap Timer disabled: detached sessions must not fire _reap after the test ends.
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)


def _ping_frame(req_id="hb-1", method="gateway.ping") -> str:
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": {}})


class _ScriptedWS:
    """Fake starlette WebSocket whose inbound is a queue; ``None`` means "client disconnect".

    ``close(code, reason)`` records the close like starlette would and wakes the parked reader, so
    the watchdog's close unblocks ``receive_text`` exactly as a real socket close does."""

    def __init__(self, inbound: asyncio.Queue) -> None:
        self._inbound = inbound
        self.close_calls: list[tuple[int, str]] = []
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
        self.close_calls.append((code, reason))
        self._inbound.put_nowait(None)


def test_pinging_client_that_goes_silent_has_its_leg_closed(monkeypatch):
    """The leak scenario: a desktop reconnects and the OLD leg never EOFs. Once a proven-pinging
    client has been silent past the deadline, the server closes the leg (1011) so handle_ws's
    finally runs the disconnect teardown."""
    _idle(monkeypatch)
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        inbound.put_nowait(_ping_frame())  # proves the client pings... then never sends again
        await asyncio.wait_for(task, timeout=3.0)  # returns once the watchdog closes the leg

    asyncio.run(main())
    # First close is the watchdog's 1011; a later 1001 is the ordinary handler-exit cleanup.
    assert ws.close_calls and ws.close_calls[0][0] == 1011


def test_vory_bare_ping_arms_the_watchdog_too(monkeypatch):
    """Vory heartbeats with bare ``ping``, not ``gateway.ping`` (the #175 reader table). The
    heartbeat-silence reaper must arm on that shape as well — a Vory zombie leg pins a session and
    its poller thread exactly like a desktop one (review finding, t_c137161f)."""
    _idle(monkeypatch)
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        inbound.put_nowait(_ping_frame(method="ping"))  # proves the client pings... then silence
        await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(main())
    assert ws.close_calls and ws.close_calls[0][0] == 1011
    # The merged reader kept the table's reply shape for bare ping ({"pong": true}, methods_voice).
    assert any(msg.get("result") == {"pong": True} for msg in ws.sent)


def test_client_that_never_pings_is_never_idle_closed(monkeypatch):
    """Pre-fix compatibility: a non-ping client (legacy/third-party) may idle arbitrarily long; the
    watchdog must not fabricate a close for it."""
    _idle(monkeypatch, idle_s=0.1)
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        # health: allow HX013 -- zero inbound frames for 5x the deadline IS the behaviour under test
        await asyncio.sleep(0.5)
        inbound.put_nowait(None)  # client leaves on its own
        await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(main())
    # A normal handler exit records one 1001 cleanup close; the watchdog's 1011 must be absent.
    assert 1011 not in [code for code, _ in ws.close_calls]


def test_non_heartbeat_frames_never_arm_the_watchdog(monkeypatch):
    """Arm-condition mutation guard (t_1b49b67b): any inbound frame refreshes ``last_inbound``, but
    ONLY a ``_WS_READER_HEARTBEAT_RESULTS`` method may set ``ping_seen``. The never-pings test sends
    zero frames, so it cannot see a mutant that arms on *any* frame; this one drives an ordinary
    (non-heartbeat) request through the full reader->dispatcher->reply lane, then goes silent far
    past the deadline. A watchdog armed by ordinary frames would 1011 this leg like a zombie."""
    _idle(monkeypatch, idle_s=1.0, check_s=0.02)
    clock = _FakeClock()
    monkeypatch.setattr(ws_mod, "time", clock)
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        inbound.put_nowait(json.dumps(
            {"jsonrpc": "2.0", "id": "nh-1", "method": "ping.not.really", "params": {}}))
        # Match the reply by request id (gateway.ready also lands in ws.sent): proof the frame ran
        # the whole lane — activity-stamped, replied -32601 — and still did not arm the reaper.
        await async_wait_until(lambda: any(m.get("id") == "nh-1" for m in ws.sent),
                               what="non-heartbeat reply nh-1")
        clock.advance(5.0)  # 5x the fake-time deadline of silence after an ordinary frame
        # health: allow HX013 -- the silence window past the deadline IS the behaviour under test
        await asyncio.sleep(0.1)  # ~5 watchdog wakes at the 0.02s real check interval
        assert 1011 not in [code for code, _ in ws.close_calls], \
            "ordinary frames must never arm the heartbeat-silence reaper"
        inbound.put_nowait(None)  # client leaves on its own
        await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(main())
    assert 1011 not in [code for code, _ in ws.close_calls]


class _FakeClock:
    """Monkeypatched over ws_mod.time: ws.py touches only ``time.monotonic()`` (init, note_inbound,
    the watchdog, and the throttled dashboard touch), so a stepped clock makes idle-deadline behavior
    deterministic — wall-clock margins flake on a loaded CI box where the loop stalls for ~seconds."""

    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def test_healthy_ping_cadence_keeps_the_leg_open(monkeypatch):
    """note_inbound refreshes the clock: repeated gaps of 0.6x the deadline — each individually
    below it — never close the leg, and the deadline arms only after the FIRST inbound frame (a
    connect-then-think client is safe). Then a final full-deadline silence closes it, proving the
    watchdog stayed armed and live throughout."""
    _idle(monkeypatch, idle_s=1.0)
    clock = _FakeClock()
    monkeypatch.setattr(ws_mod, "time", clock)
    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)

    async def main():
        task = asyncio.create_task(ws_mod.handle_ws(ws))
        for i in range(5):  # ping every 0.6*deadline of fake time; watchdog wakes on real 0.02s
            inbound.put_nowait(_ping_frame(f"hb-{i}"))
            # Condition-based: the handler replies to every ping after stamping last_inbound.
            await async_wait_until(lambda n=i + 1: len(ws.sent) >= n, what=f"ping reply hb-{i}")
            clock.advance(0.6)
        assert 1011 not in [code for code, _ in ws.close_calls], "0.6x gaps must never trip the deadline"
        clock.advance(1.1)  # final ping + past the full deadline: now it is a zombie
        await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(main())
    assert ws.close_calls and ws.close_calls[0][0] == 1011


def test_idle_close_runs_disconnect_teardown_for_the_pinned_session(monkeypatch):
    """The point of the fix: the close reaches ``handle_ws``'s finally, so
    ``_close_sessions_for_transport`` detaches the pinned session — making it reaper-eligible and
    stopping its notification poller — instead of the zombie leg pinning it forever."""

    def _fake_finalize(s, end_reason="tui_close"):
        pass

    _idle(monkeypatch)
    monkeypatch.setattr(server, "_finalize_session", _fake_finalize)

    created: list = []
    real_transport = ws_mod.WSTransport
    monkeypatch.setattr(
        ws_mod, "WSTransport",
        lambda ws, loop, **kw: created.append(real_transport(ws, loop, **kw)) or created[-1],
    )

    inbound: asyncio.Queue = asyncio.Queue()
    ws = _ScriptedWS(inbound)
    server._sessions.clear()
    server._live_transports.clear()
    final_rec: dict = {"_gone": True}

    async def main():
        try:
            task = asyncio.create_task(ws_mod.handle_ws(ws))
            # Seed a session bound to the live transport, as the real open path would.
            deadline = asyncio.get_running_loop().time() + 2.0
            while not created:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("transport never constructed")
                await asyncio.sleep(0.005)
            server._sessions["idle_leak_sid"] = {"transport": created[0], "session_key": "k"}
            inbound.put_nowait(_ping_frame())
            # Teardown runs the real _close_sessions_for_transport (to_thread legs included);
            # under the isolated test HOME that is slower than the watchdog itself.
            await asyncio.wait_for(task, timeout=10.0)
            final_rec.clear()
            final_rec.update(server._sessions.get("idle_leak_sid") or {"_gone": True})
        finally:
            server._sessions.clear()
            server._live_transports.clear()

    asyncio.run(main())
    # First close is the watchdog's 1011; a later 1001 is the ordinary handler-exit cleanup.
    assert ws.close_calls and ws.close_calls[0][0] == 1011
    # The teardown parked the session on the detached sentinel (grace=0 skips the reap Timer), so it
    # is now orphan-reaper-eligible instead of pinned to the dead transport forever.
    assert final_rec.get("transport") is server._detached_ws_transport
