"""ADR-293 raw perf-telemetry acceptance tests (the ADR's forward ``checks:`` pointer).

Pinned contract (Decisions 1-3 + the card's acceptance list):
  (a) gate OFF default — zero telemetry lines, negligible hot-path cost;
  (b) ``HERMES_PERF_TELEMETRY`` truthy is the SOLE trigger, global log level untouched;
  (c) ``logging.level: debug`` alone produces NO records;
  (d) a late pool-thread RPC reply closes at the response write and still reports nonzero ms;
  (e) query strings never reach ``op``;
  (f) a stream produces ONE aggregate record, never per-delta lines;
plus the amended Decision 3 line shape: every record starts ``ts=<RFC3339Nano UTC Z>`` then the
logfmt fields, on a dedicated capped file that never shares agent.log's budget.
"""

import contextlib
import json
import logging
import re
import time

import pytest

import perf_telemetry

_TS_LINE_RE = re.compile(r"^ts=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z ")


class _Capture(logging.Handler):
    """Collects the telemetry logger's records (formatted exactly as the file line would be)."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.records = []
        self.formatter = perf_telemetry.TelemetryLogfmtFormatter()

    def emit(self, record):
        self.records.append(self.formatter.format(record))

    def lines(self):
        return list(self.records)


@pytest.fixture
def capture(monkeypatch):
    """Enable the knob without touching the filesystem: capture at the logger, skip the file install.

    Sets up the same IN-MEMORY state ``install()`` establishes (the logger's own INFO level —
    Decision 1's decoupling means telemetry must emit even where the root level is WARNING) minus
    the file handler; the dedicated file test exercises the real ``install()`` end-to-end.
    """
    monkeypatch.setattr(perf_telemetry, "ENABLED", True)
    monkeypatch.setattr(perf_telemetry, "_installed", True)  # skip install(); capture stands in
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
def off(monkeypatch):
    monkeypatch.setattr(perf_telemetry, "ENABLED", False)
    sink = _Capture()
    logger = logging.getLogger(perf_telemetry.TELEMETRY_LOGGER_NAME)
    logger.addHandler(sink)
    try:
        yield sink
    finally:
        logger.removeHandler(sink)


class _Transport:
    perf_proto = "ws"

    def __init__(self, peer="10.0.0.9:51234"):
        self._peer = peer

    def write(self, frame):
        return True


# ── (a)(c) gate OFF is silent ────────────────────────────────────────────────


def test_gate_off_produces_zero_records_across_every_completion_point(off):
    t0 = perf_telemetry.now()
    assert t0 is None  # hooks do not even read the clock when the gate is off
    perf_telemetry.finish_stdio(None, {"id": 1, "method": "sessions.list"}, {"result": {}})
    perf_telemetry.finish_ws(None, {"id": 1, "method": "ping"}, {"result": {}}, _Transport())
    perf_telemetry.finish_pool(None, "session.prompt", _Transport(), {"result": {}})
    perf_telemetry.finish_relay(None, "send_message", "telegram:bot1", "ok")
    perf_telemetry.finish_http(None, surface="dashboard", path="/api/x", route=None,
                               conn="127.0.0.1", status=200)
    perf_telemetry.finish_stream(None, proto="ws", surface="s", op="turn", conn="c",
                                 first_byte_s=None, frames=0)
    assert off.lines() == []


def test_debug_log_level_alone_is_not_a_trigger(off):
    # Decision 1: ``logging.level: debug`` does not enable telemetry. The knob is read from the
    # env at import; the gate check itself must ignore the effective level entirely.
    root_level = logging.getLogger().level
    logging.getLogger().setLevel(logging.DEBUG)
    try:
        perf_telemetry.finish_stdio(perf_telemetry.now(), {"id": 1, "method": "ping"},
                                    {"result": {}})
        assert off.lines() == []
    finally:
        logging.getLogger().setLevel(root_level)


def test_gate_off_hot_path_is_a_boolean_not_a_pipeline(off):
    # 100k exchanges through now()+finish_ws() must stay far below any loop-visible cost.
    start = time.monotonic()
    for _ in range(100_000):
        t0 = perf_telemetry.now()
        perf_telemetry.finish_ws(t0, {"id": 1, "method": "ping"}, {"result": {}}, _Transport())
    assert time.monotonic() - start < 0.5
    assert off.lines() == []


# ── (b) the knob is the sole trigger; the global level is untouched ──────────


def test_knob_on_emits_and_leaves_the_global_level_alone(capture):
    root_level = logging.getLogger().level
    assert logging.getLogger(perf_telemetry.TELEMETRY_LOGGER_NAME).level == logging.INFO

    perf_telemetry.finish_stdio(0.0, {"id": 7, "method": "sessions.list"}, {"result": {}})
    lines = capture.lines()
    assert len(lines) == 1
    line = lines[0]
    assert _TS_LINE_RE.match(line), line
    assert "proto=stdio" in line and "surface=tui_gateway.rpc" in line
    assert "op=sessions.list" in line and "kind=request" in line and "status=ok" in line
    assert "ms=" in line and "conn=" in line
    assert logging.getLogger().level == root_level  # telemetry never raises the global level


# ── Decision 3: line shape (amendment: ts FIRST, RFC3339Nano UTC) ────────────


def test_every_line_starts_with_rfc3339nano_ts(capture):
    perf_telemetry.finish_ws(0.0, {"id": 1, "method": "ping"}, {"result": {}}, _Transport())
    perf_telemetry.finish_http(0.0, surface="dashboard", path="/api/health", route="/api/health",
                               conn="127.0.0.1", status=200)
    lines = capture.lines()
    assert len(lines) == 2
    for line in lines:
        assert _TS_LINE_RE.match(line), line
        stamp = line.split(" ", 1)[0][len("ts="):]
        assert stamp.endswith("Z")
        # Parseable as UTC (accept any fractional width the sample shows).
        parsed = time.strptime(stamp.rstrip("Z").split(".")[0], "%Y-%m-%dT%H:%M:%S")
        assert parsed.tm_year >= 2026


def test_failing_rpc_records_status_error(capture):
    # A fast-but-failing op is a hotspot too: it must not read as clean.
    perf_telemetry.finish_ws(0.0, {"id": 1, "method": "session.prompt"},
                             {"error": {"code": -32000}}, _Transport())
    assert "status=error" in capture.lines()[0]


# ── (d) late pool replies close at the response WRITE with nonzero ms ────────


def test_late_pool_reply_reports_the_full_round_trip(capture):
    # The pool seam's contract: t0 is the DISPATCH stamp; finish_pool fires at the worker's
    # response write, minutes later for a long handler. ms = queue + handler + write.
    t_submit = time.monotonic() - 12.34
    # health: allow HX013 -- the elapsed gap IS the behaviour under test: a late close must report the full round trip, not ~0 ms
    time.sleep(0.05)  # the "worker" runs after dispatch already returned
    perf_telemetry.finish_pool(t_submit, "session.prompt", _Transport(), {"result": {}})
    line = capture.lines()[0]
    ms = float(re.search(r"\bms=([\d.]+)", line).group(1))
    assert ms >= 12_340  # covers the queue wait closed at the write, not ~0 ms at dispatch return
    assert "op=session.prompt" in line


def test_real_pool_dispatch_writes_telemetry_after_the_reply(monkeypatch, capture):
    # Same harness as tests/tui_gateway/test_rpc_dispatch_pool_errors.py: a slow pool handler
    # answers long after dispatch() returned; the telemetry record must still carry its ms.
    from concurrent.futures import ThreadPoolExecutor

    from tui_gateway import server

    def handler(rid, params):
        # health: allow HX013 -- the delay IS the behaviour under test: the reply must land after dispatch returned
        time.sleep(0.05)
        return {"jsonrpc": "2.0", "id": rid, "result": {}}

    monkeypatch.setitem(server._methods, "test.late_reply", handler)
    monkeypatch.setattr(server, "_LONG_HANDLERS", {"test.late_reply"})
    transport = _Transport()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(server, "_pool", pool)
        assert server.dispatch({"id": "r1", "method": "test.late_reply"}, transport) is None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not capture.lines():
            time.sleep(0.01)
    lines = capture.lines()
    assert len(lines) == 1, lines
    ms = float(re.search(r"\bms=([\d.]+)", lines[0]).group(1))
    assert ms >= 40  # nonzero and at least the handler's own sleep
    assert "op=test.late_reply" in lines[0] and "proto=ws" in lines[0]


# ── (e) query strings never ride ─────────────────────────────────────────────


def test_query_string_and_dynamic_segments_are_stripped_from_op(capture):
    perf_telemetry.finish_http(0.0, surface="dashboard",
                               path="/api/sessions/20261209_120000_abcdef?token=***",
                               route=None, conn="127.0.0.1", status=200)
    perf_telemetry.finish_http(0.0, surface="api_server",
                               path="/p/work/v1/models/some/slug/model-x?api_key=***",
                               route=None, conn="10.0.0.2", status=200)
    first, second = capture.lines()
    assert "op=/api/sessions/*" in first and "?" not in first and "sekret" not in first
    assert "op=/p/*" in second and "?" not in second and "hunter2" not in second


def test_normalize_op_folds_profile_prefix_model_slug_and_ids():
    assert perf_telemetry.normalize_op("/p/work/api/sessions?x=1") == "/p/*/api/sessions"
    assert perf_telemetry.normalize_op("/v1/models/claude-opus-4-5") == "/v1/models/*"
    assert perf_telemetry.normalize_op("/api/kanban/tasks/20261209_120000_abcdef") == "/api/kanban/tasks/*"
    assert perf_telemetry.normalize_op("/api/plugins/31337/feed") == "/api/plugins/*/feed"
    assert perf_telemetry.normalize_op("/api/health#frag") == "/api/health"
    assert perf_telemetry.normalize_op("/api/static_routes/stable-list") == "/api/static_routes/stable-list"


# ── (f) one aggregate per stream ─────────────────────────────────────────────


def test_turn_stream_emits_one_aggregate_not_per_delta_records(capture):
    from tui_gateway.stream_segments import TurnSegments

    segments = TurnSegments()
    for i in range(200):  # 200 coalesced token deltas -> ZERO per-frame records
        segments.delta(f"chunk-{i} ")
    perf_telemetry.note_turn_stream_closed(segments, "sess-42", {"transport": _Transport()})
    lines = capture.lines()
    assert len(lines) == 1, lines
    line = lines[0]
    assert "kind=stream" in line and "frames=200" in line and "proto=ws" in line
    assert "conn=sess-42" in line
    ttfb = float(re.search(r"\bttfb_ms=([\d.]+)", line).group(1))
    total = float(re.search(r"\bms=([\d.]+)", line).group(1))
    assert 0 <= ttfb <= total


def test_sse_stream_on_real_server_reports_frames_and_ttfb(capture):
    """Round-1 review: a REAL aiohttp TestServer whose handler prepares and writes every frame
    INSIDE itself (the shape of _prepare_sse_response). The e74a326fad middleware wrapped
    write/write_eof only after the handler returned and recorded frames=0 with no ttfb_ms —
    this test fails on that head and pins the prepare-time wrap. One aggregate, never per-frame.
    """
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from gateway.platforms.api_server_perf import api_perf_middleware, build_api_app

    frames_at_first_write = []

    async def _go():
        async def handler(request):
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for i in range(12):
                await resp.write(f"data: frame {i}\n\n".encode())
                if not frames_at_first_write:
                    frames_at_first_write.append(len(capture.lines()))  # nothing logged mid-stream
                await asyncio.sleep(0.05)  # health: allow HX013 -- the spread IS the behaviour under test: ttfb_ms must be measured strictly inside the stream window
            await resp.write_eof()
            return resp

        app = build_api_app(middlewares=[api_perf_middleware])
        app.router.add_post("/v1/chat/completions", handler)
        async with TestClient(TestServer(app)) as client:
            async with client.post("/v1/chat/completions") as resp:
                assert resp.status == 200
                return (await resp.read()).count(b"data: frame")

    frames_seen = asyncio.run(_go())
    assert frames_seen == 12  # the client really got the stream the record claims to measure
    assert frames_at_first_write == [0], frames_at_first_write
    lines = [ln for ln in capture.lines() if "surface=api_server" in ln]
    assert len(lines) == 1, lines
    line = lines[0]
    assert "kind=stream" in line and "frames=12" in line
    assert "op=/v1/chat/completions" in line and "status=ok" in line
    ttfb = float(re.search(r"\bttfb_ms=([\d.]+)", line).group(1))
    total = float(re.search(r"\bms=([\d.]+)", line).group(1))
    assert 0 <= ttfb < total, line


def test_sse_handler_crash_reports_one_error_stream_record(capture):
    """A stream that dies mid-body is a hotspot too: exactly ONE record, kind=stream,
    status=error, and the frames already flushed still count."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from gateway.platforms.api_server_perf import api_perf_middleware, build_api_app

    async def _go():
        async def handler(request):
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(b"data: one\n\n")
            await resp.write(b"data: two\n\n")
            raise RuntimeError("mid-stream boom")

        app = build_api_app(middlewares=[api_perf_middleware])
        app.router.add_post("/v1/responses", handler)
        async with TestClient(TestServer(app)) as client:
            with contextlib.suppress(Exception):  # a cut mid-stream reply may surface either way
                await client.post("/v1/responses")

    asyncio.run(_go())
    lines = [ln for ln in capture.lines() if "surface=api_server" in ln]
    assert len(lines) == 1, lines
    line = lines[0]
    assert "kind=stream" in line and "status=error" in line and "frames=2" in line


def test_sse_writes_emit_nothing_until_the_stream_closes(off):
    # Gate-off pass-through: no state box, no wrap, nothing logged. (The knob-ON batching is
    # pinned structurally by the one-line assertions in the real-server tests above.)
    import asyncio

    from gateway.platforms.api_server_perf import api_perf_middleware

    calls = []

    class _Resp:
        status = 200
        content_type = "application/json"

        async def write(self, data):
            calls.append(data)

    class _MatchInfo:
        route = None

    class _Req:
        path = "/v1/chat/completions"
        remote = None
        match_info = _MatchInfo()

    async def handler(request):
        return _Resp()

    resp = asyncio.run(api_perf_middleware(_Req(), handler))
    assert resp.status == 200  # gate off: middleware passes through, wraps nothing
    assert off.lines() == []


def test_gate_off_builds_a_plain_app_without_the_prepare_hook(off):
    """Decision 1: with the knob off there is no telemetry surface at all — the
    on_response_prepare hook is not even registered."""
    from aiohttp import web

    from gateway.platforms.api_server_perf import build_api_app

    app = build_api_app(middlewares=[])
    assert len(list(app.on_response_prepare)) == 0
    assert isinstance(app, web.Application)


def test_dashboard_sse_route_records_event_count_not_a_timed_request(capture):
    """Round-1 review: through BaseHTTPMiddleware, call_next returns Starlette's
    _StreamingResponse wrapper whose media_type attribute is None — the e74a326fad check
    (media_type == "text/event-stream") could never fire and timed every dashboard stream as
    kind=request. This drives the REAL production middleware through a real FastAPI stack and
    asserts the header-based check: SSE → kind=event-count, no ms (out-of-scope rule: header
    time says nothing about a stream's duration)."""
    import asyncio

    asyncio.run(_drive_dashboard_sse_route(capture))


async def _drive_dashboard_sse_route(capture):
    import httpx
    from fastapi.responses import StreamingResponse

    from hermes_cli import web_server as W

    probe_path = "/__perf_telemetry_sse_probe"

    async def _sse_probe():
        async def gen():
            yield b"data: one\n\n"
            yield b"data: two\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    W.app.get(probe_path)(_sse_probe)
    # Hoist above the SPA-fallback {path:path} catch-alls (427 import-time routes; a late
    # appended one is shadowed and 404s before ever reaching the handler).
    W.app.router.routes.insert(0, W.app.router.routes.pop())

    try:
        # Loopback base_url so the Host-header boundary middleware accepts it (the self-test
        # precedent); the session header answers the auth middleware the SPA itself uses.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=W.app),
                                     base_url="http://127.0.0.1") as client:
            async with client.stream("GET", probe_path,
                                     headers={W._SESSION_HEADER_NAME: W._SESSION_TOKEN}) as resp:
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                assert resp.status_code == 200
    finally:
        W.app.router.routes[:] = [r for r in W.app.router.routes
                                  if getattr(r, "path", None) != probe_path]
    assert b"data: one" in body  # the stream really streamed through the real middleware stack
    lines = [ln for ln in capture.lines() if probe_path in ln]
    assert len(lines) == 1, lines
    assert "surface=dashboard" in lines[0] and "kind=event-count" in lines[0]
    assert " ms=" not in lines[0], lines[0]  # timed-at-header would be the bug
    assert "status=200" in lines[0]


# ── relay: send stamp → settle result ────────────────────────────────────────


def test_relay_round_trip_records_settle_status(capture):
    class _Relay:
        _platform = "telegram"
        _bot_id = "bot1"

    t0 = time.monotonic() - 0.5
    perf_telemetry.finish_relay(t0, _Relay(), {"op": "send_message"}, "ok")
    perf_telemetry.finish_relay(time.monotonic(), _Relay(), {}, "timeout")
    ok, timeout = capture.lines()
    assert "proto=relay" in ok and "op=send_message" in ok and "status=ok" in ok
    assert "conn=telegram:bot1" in ok
    assert "status=timeout" in timeout and "op=<no-op>" in timeout
    assert float(re.search(r"\bms=([\d.]+)", ok).group(1)) >= 500


def test_parse_error_is_a_kind_error_record(capture):
    perf_telemetry.emit_error(proto="stdio", surface="tui_gateway.rpc",
                              op="<parse-error>", conn="pid9")
    line = capture.lines()[0]
    assert "kind=error" in line and "op=<parse-error>" in line and "status=error" in line


# ── notifications/push lanes: kind=event-count, no ms ────────────────────────


def test_notification_is_an_event_count_without_ms(capture):
    perf_telemetry.finish_ws(0.0, {"method": "event.ping"}, None, _Transport())
    perf_telemetry.finish_stdio(0.0, {"method": "event.ping"}, None)
    lines = capture.lines()
    assert len(lines) == 2
    for line in lines:
        assert "kind=event-count" in line and "ms=" not in line


def test_pool_lane_reply_is_not_double_recorded(capture):
    # finish_ws sees resp=None with an id when the pool owns the exchange: no record here.
    perf_telemetry.finish_ws(0.0, {"id": 9, "method": "session.prompt"}, None, _Transport())
    assert capture.lines() == []


# ── dedicated file + rotation budget (Decision 3) ────────────────────────────


def test_records_land_in_their_own_file_with_logfmt_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(perf_telemetry, "ENABLED", True)
    monkeypatch.setattr(perf_telemetry, "_installed", False)
    root_level = logging.getLogger().level
    try:
        assert perf_telemetry.install(log_dir=tmp_path) is True
        assert logging.getLogger().level == root_level  # install never raises the global level
        sink = logging.getLogger(perf_telemetry.TELEMETRY_LOGGER_NAME)
        assert sink.propagate is False  # never a copy into root's handlers (stdout is the RPC pipe)
        perf_telemetry.finish_http(0.0, surface="dashboard", path="/api/health",
                                   route="/api/health", conn="127.0.0.1", status=200)
        import hermes_logging

        hermes_logging.flush_log_queue()
        lines = (tmp_path / perf_telemetry.LOG_FILENAME).read_text().splitlines()
    finally:
        monkeypatch.setattr(perf_telemetry, "_installed", False)
    assert len(lines) == 1
    assert _TS_LINE_RE.match(lines[0]), lines[0]
    fields = dict(pair.split("=", 1) for pair in lines[0].split()[1:])
    assert fields["proto"] == "http" and fields["status"] == "200"
    assert json.dumps(fields)  # logfmt values are single-token; nothing broke the line shape
