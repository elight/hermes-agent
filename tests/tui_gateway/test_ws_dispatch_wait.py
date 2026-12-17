"""The ws lane's per-method lane wait (card t_10431cf3): receive stamp → dispatch start.

The Dec-15 night (5 open sockets, 1-5 s ancillary polls) pinned ``session.list``
p95 above the 30 s histogram ceiling while the host idled. The duration
histogram reports queue+run fused; the dispatch-wait family separates them
(perf-telemetry doctrine: both stamps already exist, the export is a
subtraction). ``handle_ws``'s read loop stamps the frame at arrival (the
ADR-293 honest clock), ``_dispatch_one`` binds that receipt and stamps dispatch
entry, and the close helpers emit ``kind=dispatch-wait`` under the same label
set as the duration family — so a storm reads as ``op=``-level wait vs run
without per-request rid forensics.

Harness mirrors ``test_ws_concurrent_reads``: the real ``handle_ws`` dispatcher,
with only ``_dispatch_request`` replaced by a gated stand-in.
"""
import asyncio
import json
import logging
import re

import pytest

import perf_metrics
import perf_telemetry
from tui_gateway import server
from tui_gateway import ws as ws_mod

# Identity source: the kernel's cgroup placement of the process (t_e6042319
# decision A, completed by t_3fe745ab — the argv subcommand tail was a leaky
# proxy); measured LIVE from /proc/<MainPID>/cgroup of the gateway unit.
_GATEWAY_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                   "hermes-gateway.service")
_FIXTURE_PROC = "gateway"


class Socket:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.sent = []

    async def accept(self):
        pass

    async def send_text(self, line):
        self.sent.append(json.loads(line))

    async def receive_text(self):
        item = await self.inbound.get()
        if item is None:
            raise ws_mod._WebSocketDisconnect()
        return json.dumps(item)

    async def close(self):
        pass


@pytest.fixture
def metrics(monkeypatch, tmp_path):
    """Fresh registry per test, writer thread suppressed; proc="gateway" identity."""
    cgroup = tmp_path / "cgroup.txt"
    cgroup.write_text(_GATEWAY_CGROUP + "\n", encoding="utf-8")
    monkeypatch.setattr(perf_metrics, "_CGROUP_PATH", str(cgroup))
    perf_metrics.reset()
    monkeypatch.setattr(perf_metrics, "_writer_started", True)
    yield perf_metrics
    perf_metrics.reset()


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.records = []
        self._fmt = perf_telemetry.TelemetryLogfmtFormatter()

    def emit(self, record):
        self.records.append(self._fmt.format(record))

    def lines(self):
        return list(self.records)


@pytest.fixture
def capture(monkeypatch):
    """Raw-log half: knob on, capture at the telemetry logger, no file install."""
    monkeypatch.setattr(perf_telemetry, "ENABLED", True)
    monkeypatch.setattr(perf_telemetry, "_installed", True)
    sink = _Capture()
    logger = logging.getLogger(perf_telemetry.TELEMETRY_LOGGER_NAME)
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(sink)
    try:
        yield sink
    finally:
        logger.removeHandler(sink)
        logger.setLevel(old_level)


@pytest.fixture
def rig(monkeypatch):
    gates, log = {}, []

    async def dispatch(authority, req, method, transport):
        log.append(f"start:{req['id']}")
        gate = gates.get(method)
        if gate is not None:
            await gate.wait()
        log.append(f"done:{req['id']}")
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    monkeypatch.setattr(ws_mod, "_dispatch_request", dispatch)
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)
    monkeypatch.setattr(server, "_ensure_skin_watcher", lambda: None)
    monkeypatch.setattr(server, "_ensure_lease_watcher", lambda: None)
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)
    monkeypatch.setattr(server, "_close_sessions_for_transport",
                        lambda transport, end_reason: (log.append("teardown"), (0, 0))[1])
    return Socket(), gates, log


def rpc(req_id, method):
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": {}}


async def settle(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def _count(text, family, op, status_class="ok"):
    base = (f'proto="ws",surface="tui_gateway.rpc",op="{op}",status_class="{status_class}"'
            f',proc="{_FIXTURE_PROC}"')
    line = next((ln for ln in text.splitlines()
                 if ln.startswith(f"{family}_count{{{base}}}")), None)
    return None if line is None else int(line.rsplit(" ", 1)[1])


@pytest.mark.asyncio
async def test_serial_lane_queueing_lands_on_the_dispatch_wait_family(rig, metrics, capture):
    """One held control parks ``session.list`` in the serial lane; the parked frame
    reports its wait on the dispatch-wait family — with the queueing as the wait,
    not a small ``ms`` pretending the frame ran instantly (the storm's exact shape)."""
    socket, gates, log = rig
    hold = asyncio.Event()
    gates["slow.hold"] = hold
    task = asyncio.create_task(ws_mod.handle_ws(socket))
    assert await settle(lambda: socket.sent), socket.sent  # gateway.ready
    await socket.inbound.put(rpc(1, "slow.hold"))
    assert await settle(lambda: "start:1" in log)
    await socket.inbound.put(rpc(2, "session.list"))  # parks behind the held control
    await asyncio.sleep(0.3)  # health: allow HX013 -- the lane parking IS the behaviour under test: this beat is the wait the export must report
    hold.set()
    assert await settle(lambda: any(f.get("id") == 2 for f in socket.sent))
    socket.inbound.put_nowait(None)
    await asyncio.wait_for(task, timeout=5)

    waits = [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    by_op = {re.search(r"op=(\S+)", ln).group(1): ln for ln in waits}
    assert "session.list" in by_op, capture.lines()
    assert "slow.hold" in by_op  # every dispatched frame carries its own wait
    parked = re.search(r" ms=([\d.]+)", by_op["session.list"])
    assert parked is not None, by_op["session.list"]
    parked_ms = float(parked.group(1))
    assert parked_ms >= 250.0, by_op["session.list"]
    line = by_op["session.list"]
    assert "proto=ws" in line and "surface=tui_gateway.rpc" in line
    assert "conn=" in line  # the join key: perf rows' conn= names the same peer
    # The metrics half (always on) counts exactly ONE wait and ONE duration per op.
    text = metrics.render()
    assert _count(text, "hermes_perf_dispatch_wait_seconds", "session.list") == 1
    assert _count(text, "hermes_perf_request_duration_seconds", "session.list") == 1
    assert _count(text, "hermes_perf_dispatch_wait_seconds", "slow.hold") == 1


@pytest.mark.asyncio
async def test_a_refused_exchange_waits_on_the_error_side_too(rig, metrics, capture, monkeypatch):
    """Lane wait is measured BEFORE the outcome exists; a frame that queued and then
    got an error reply still reports its wait under status_class="error" — the same
    label contract the http pair pins."""
    socket, _gates, _log = rig

    async def erroring(authority, req, method, transport):
        return {"jsonrpc": "2.0", "id": req["id"], "error": {"code": 4001, "message": "no"}}

    monkeypatch.setattr(ws_mod, "_dispatch_request", erroring)
    task = asyncio.create_task(ws_mod.handle_ws(socket))
    assert await settle(lambda: socket.sent)
    await socket.inbound.put(rpc(1, "config.get"))
    assert await settle(lambda: any(f.get("id") == 1 for f in socket.sent))
    socket.inbound.put_nowait(None)
    await asyncio.wait_for(task, timeout=5)
    waits = [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    assert len(waits) == 1, capture.lines()
    assert 'op="config.get"' in waits[0] or "op=config.get" in waits[0]
    assert "status=error" in waits[0]
    assert _count(metrics.render(), "hermes_perf_dispatch_wait_seconds",
                  "config.get", status_class="error") == 1
