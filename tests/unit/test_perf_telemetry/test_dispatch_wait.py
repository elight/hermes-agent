"""The dispatch pair (card t_e93030ef): receive stamp vs handler-start.

Split out of ``tests/unit/test_perf_telemetry.py`` (FILE_LINES cap; the folder
shape is the house remedy). The gateway's sidebar polls measured p95 19.2 s
while the request sat ZERO seconds in the fan-out lane: the exchange histogram
alone cannot say whether the burn sat BEFORE the handler body (auth, lane
admission, the anyio handoff) or INSIDE it (exec under interpreter contention).
The dispatch pair closes that gap: the middleware binds the receive stamp, the
route handler stamps its own first line, and the gap lands on a family of its
own so before/after windows split wait vs run without per-request forensics.

Harness (capture/metrics/_count) mirrors the parent module's — self-contained
by package law; the parent keeps its copy for the exchange/stream contract.
"""

import logging
import re
import time

import pytest

import perf_metrics
import perf_telemetry

GATEWAY_ARGV = ["hermes", "gateway", "run"]
_FIXTURE_PROC = "gateway"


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
    """Enable the knob without touching the filesystem: capture at the logger, skip the file install."""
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
def metrics(monkeypatch):
    """Fresh registry per test, writer thread suppressed; proc="gateway" identity."""
    monkeypatch.setattr(perf_metrics.sys, "argv", list(GATEWAY_ARGV))
    perf_metrics.reset()
    monkeypatch.setattr(perf_metrics, "_writer_started", True)
    yield perf_metrics
    perf_metrics.reset()


def _count(text, family, labels):
    """Value of the family's _count line for an exact label set (+ the fixture's
    proc identity), or None if absent."""
    base = ",".join(f'{k}="{v}"' for k, v in list(labels) + [("proc", _FIXTURE_PROC)])
    line = next((ln for ln in text.splitlines() if ln.startswith(f"{family}_count{{{base}}}")),
                None)
    return None if line is None else int(line.rsplit(" ", 1)[1])


def test_dispatch_pair_emits_wait_record_and_family(capture, metrics):
    t0 = time.monotonic() - 0.25  # received a quarter-second ago
    token = perf_telemetry.bind_dispatch(t0)
    try:
        perf_telemetry.note_handler_start()
        perf_telemetry.finish_http(t0, surface="dashboard",
                                   path="/api/profiles/sessions/sidebar",
                                   route="/api/profiles/sessions/sidebar",
                                   conn="c", status=200, lane_wait_ms=3.0)
    finally:
        perf_telemetry.reset_dispatch(token)
    lines = [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    assert len(lines) == 1, capture.lines()
    line = lines[0]
    assert "op=/api/profiles/sessions/sidebar" in line
    assert "lane_wait_ms=" in line
    ms = float(re.search(r" ms=([\d.]+)", line).group(1))
    assert 240.0 <= ms <= 500.0  # the bound 250 ms plus the stamp's own scheduling
    text = metrics.render()
    labels = [("proto", "http"), ("surface", "dashboard"),
              ("op", "/api/profiles/sessions/sidebar"), ("status_class", "ok")]
    assert _count(text, "hermes_perf_dispatch_wait_seconds", labels) == 1
    # The exchange keeps exactly ITS observation; the wait never double-counts.
    assert _count(text, "hermes_perf_request_duration_seconds", labels) == 1


def test_unstamped_request_emits_no_dispatch_record(capture, metrics):
    """A route that never calls note_handler_start stays a bare exchange — the
    family stays empty for every route not instrumented (no invented waits)."""
    t0 = time.monotonic() - 0.01
    token = perf_telemetry.bind_dispatch(t0)
    try:
        perf_telemetry.finish_http(t0, surface="dashboard", path="/api/h",
                                   route="/api/h", conn="c", status=200)
    finally:
        perf_telemetry.reset_dispatch(token)
    assert not [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    assert not any(ln.startswith("hermes_perf_dispatch_wait_seconds_count")
                   for ln in metrics.render().splitlines())


def test_note_handler_start_without_binding_is_noop(capture):
    perf_telemetry.note_handler_start()  # e.g. a route served outside the middleware
    t0 = time.monotonic() - 0.01
    perf_telemetry.finish_http(t0, surface="dashboard", path="/api/h", route="/api/h",
                               conn="c", status=200)
    assert not [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]


def test_reset_dispatch_leaves_the_context_clean(capture, metrics):
    token = perf_telemetry.bind_dispatch(time.monotonic() - 1.0)
    perf_telemetry.reset_dispatch(token)
    perf_telemetry.note_handler_start()  # must NOT resurrect the released holder
    t0 = time.monotonic() - 0.01
    perf_telemetry.finish_http(t0, surface="dashboard", path="/api/h", route="/api/h",
                               conn="c", status=200)
    assert not [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    assert not any(ln.startswith("hermes_perf_dispatch_wait_seconds_count")
                   for ln in metrics.render().splitlines())


def test_streaming_and_long_park_skip_the_dispatch_family(capture, metrics):
    """The Decision-2 exclusions carry over: SSE lanes are counted, parks are
    streams; neither may seed a wait series whose meaning they don't share."""
    t0 = time.monotonic() - 0.01
    token = perf_telemetry.bind_dispatch(t0)
    try:
        perf_telemetry.note_handler_start()
        perf_telemetry.finish_http(t0, surface="dashboard", path="/api/sse",
                                   route="/api/sse", conn="c", status=200,
                                   streaming=True)
        perf_telemetry.note_handler_start()
        perf_telemetry.finish_http(t0, surface="dashboard", path="/api/push",
                                   route="/api/push", conn="c", status=200,
                                   long_poll=True)
    finally:
        perf_telemetry.reset_dispatch(token)
    assert not [ln for ln in capture.lines() if "kind=dispatch-wait" in ln]
    assert not any(ln.startswith("hermes_perf_dispatch_wait_seconds_count")
                   for ln in metrics.render().splitlines())


def test_dispatch_wait_observes_status_class_error_on_5xx(capture, metrics):
    """A dispatched-then-failed exchange still splits its time: the wait family
    carries status_class="error" under the same label contract."""
    t0 = time.monotonic() - 0.05
    token = perf_telemetry.bind_dispatch(t0)
    try:
        perf_telemetry.note_handler_start()
        perf_telemetry.finish_http(t0, surface="dashboard", path="/api/h",
                                   route="/api/h", conn="c", status=500)
    finally:
        perf_telemetry.reset_dispatch(token)
    text = metrics.render()
    assert _count(text, "hermes_perf_dispatch_wait_seconds",
                  [("proto", "http"), ("surface", "dashboard"), ("op", "/api/h"),
                   ("status_class", "error")]) == 1
