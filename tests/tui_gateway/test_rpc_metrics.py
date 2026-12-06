"""Per-method RPC latency accounting, split into queue wait and worker run time.

The 2026-12-04 serve saturation was invisible server-side: the 8-worker RPC pool was
busy with repeated ``profiles.list`` walks, cheap RPCs queued behind them past the
clients' timeouts and the clients disconnected and retried — yet nothing measured
per-method latency, so the only evidence lived in client-side close reasons in
``gui.log``. These tests pin the two numbers the fix needs to be readable from ONE
log line: how long a request waited for a worker (queue) and how long a worker spent
on it (run), per method AND per lane (pool workers vs the inline event-loop lane).
"""

import logging
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tui_gateway import rpc_metrics


@pytest.fixture(autouse=True)
def _fresh_window():
    rpc_metrics.drain()
    yield
    rpc_metrics.drain()


class _Transport:
    def __init__(self):
        self.frames = queue.Queue()

    def write(self, frame):
        self.frames.put(frame)
        return True


def test_record_accumulates_queue_and_run_per_method_and_lane():
    rpc_metrics.record("profiles.list", "pool", queue_s=0.8, run_s=0.3)
    rpc_metrics.record("profiles.list", "pool", queue_s=0.2, run_s=0.1)
    rpc_metrics.record("ping", "inline", queue_s=0.0, run_s=0.001)

    snap = rpc_metrics.drain()
    by_key = {(s["method"], s["lane"]): s for s in snap["methods"]}

    roster = by_key[("profiles.list", "pool")]
    assert roster["calls"] == 2
    assert roster["queue_total_ms"] == pytest.approx(1000, abs=15)
    assert roster["queue_max_ms"] == pytest.approx(800, abs=10)
    assert roster["run_max_ms"] == pytest.approx(300, abs=10)
    assert by_key[("ping", "inline")]["calls"] == 1
    # drain() resets: the next window starts empty.
    assert rpc_metrics.drain()["methods"] == []


def test_a_slow_rpc_is_logged_the_moment_it_is_seen(monkeypatch, caplog):
    monkeypatch.setattr(rpc_metrics, "_SLOW_MS", 50.0)
    with caplog.at_level(logging.WARNING):
        rpc_metrics.record("profiles.list", "pool", queue_s=1.2, run_s=0.4)

    lines = [r.getMessage() for r in caplog.records if "slow rpc" in r.getMessage()]
    assert len(lines) == 1
    assert "profiles.list" in lines[0] and "pool" in lines[0]
    assert "queue=1200" in lines[0] and "run=400" in lines[0]


def test_a_window_summary_names_the_busiest_methods_first(monkeypatch, caplog):
    monkeypatch.setattr(rpc_metrics, "_SUMMARY_INTERVAL_S", 0.0)
    with caplog.at_level(logging.INFO):
        rpc_metrics.record("profiles.list", "pool", queue_s=0.9, run_s=0.5)
        rpc_metrics.record("projects.list", "pool", queue_s=0.05, run_s=0.01)

    lines = [r.getMessage() for r in caplog.records if "rpc latency window" in r.getMessage()]
    assert len(lines) == 1
    assert "profiles.list" in lines[0]
    # Ranked by busy ms (queue+run), so the saturation culprit leads the line.
    assert lines[0].index("profiles.list") < lines[0].index("projects.list")
    assert "calls=2" in lines[0]


def test_record_never_raises():
    """Accounting must never break a response lane, whatever it is handed."""
    rpc_metrics.record(None, None, None, None)
    rpc_metrics.record("x", "y", "nonsense", float("nan"))


# ---------------------------------------------------------------------------
# dispatch() integration: both lanes must produce a sample
# ---------------------------------------------------------------------------

def test_dispatch_measures_queue_wait_and_run_on_the_pool_lane(monkeypatch):
    from tui_gateway import server

    def handler(rid, params):
        return server._ok(rid, {})

    monkeypatch.setitem(server._methods, "test.measured_pool", handler)
    monkeypatch.setattr(server, "_LONG_HANDLERS", {"test.measured_pool"})
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(server, "_pool", pool)
    try:
        # Occupy the single worker so the RPC demonstrably queues behind it.
        pool.submit(time.sleep, 0.25)
        transport = _Transport()
        t0 = time.monotonic()
        assert server.dispatch({"id": "r1", "method": "test.measured_pool"}, transport) is None
        assert transport.frames.get(timeout=10)["result"] == {}
        waited = time.monotonic() - t0

        sample = next(s for s in rpc_metrics.drain()["methods"] if s["method"] == "test.measured_pool")
        assert sample["lane"] == "pool" and sample["calls"] == 1
        # The request queued behind the hog; a floor well below the measured wall
        # time keeps the assertion about ordering, not scheduler jitter.
        assert sample["queue_max_ms"] >= min(20.0, waited * 1000.0 / 2)
        assert sample["run_max_ms"] >= 0.0
    finally:
        pool.shutdown(wait=True)


def test_dispatch_measures_the_inline_lane_with_no_queue(monkeypatch):
    from tui_gateway import server

    def handler(rid, params):
        return server._ok(rid, {})

    monkeypatch.setitem(server._methods, "test.measured_inline", handler)
    monkeypatch.setattr(server, "_LONG_HANDLERS", set())

    resp = server.dispatch({"id": "r1", "method": "test.measured_inline"}, _Transport())
    assert resp["result"] == {}

    sample = next(s for s in rpc_metrics.drain()["methods"] if s["method"] == "test.measured_inline")
    assert sample["lane"] == "inline" and sample["calls"] == 1
    assert sample["queue_max_ms"] == 0.0
