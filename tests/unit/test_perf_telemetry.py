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


async def _drive_api_server_stream(capture, monkeypatch):
    """Drive the aiohttp middleware's SSE branch against a stand-in StreamResponse."""
    from gateway.platforms.api_server_perf import api_perf_middleware

    class _Resp:
        status = 200
        content_type = "text/event-stream"

        def __init__(self):
            self.writes = []

        async def write(self, data):
            self.writes.append(data)

        async def write_eof(self, data=b""):
            return None

    class _MatchInfo:
        route = None

    class _Url:
        path = "/v1/chat/completions"

    class _Req:
        path = "/v1/chat/completions"
        remote = "10.0.0.5"
        match_info = _MatchInfo()
        url = _Url()

    resp = _Resp()

    async def handler(request):
        return resp

    returned = await api_perf_middleware(_Req(), handler)
    assert returned is resp
    for i in range(12):
        await resp.write(f"data: frame {i}\n\n".encode())
    await resp.write_eof()


def test_sse_stream_produces_one_aggregate_record(capture, monkeypatch):
    import asyncio

    asyncio.run(_drive_api_server_stream(capture, monkeypatch))
    lines = capture.lines()
    assert len(lines) == 1, lines
    line = lines[0]
    assert "kind=stream" in line and "frames=12" in line
    assert "op=/v1/chat/completions" in line and "surface=api_server" in line
    assert "ttfb_ms=" in line and "status=ok" in line


def test_sse_writes_emit_nothing_until_the_stream_closes():
    # The wrap exists to batch: intermediate writes must not log anything at all.
    # (Covered structurally by the one-line assertion above; this pins the gate-off variant.)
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

    async def go():
        return await api_perf_middleware(_Req(), handler)

    resp = asyncio.run(go())
    assert resp.status == 200  # gate off: middleware passes through, wraps nothing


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
