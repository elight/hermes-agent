"""The bounded fan-out lane (card t_c93037b5).

The 2026-12-12 convoy (RCA t_12bfd89c): fleet-scan fan-out routes filled the
dashboard's shared anyio 40-thread worker lane, and everything that needed a
thread queued behind them with NO wall — minutes for /api/profiles, /api/cron/jobs,
/api/gateway-connections, while the async /api/config answered normally. This file
pins the cure's shape: a dedicated bounded semaphore (default 8) with a bounded
queue (default 16) wrapped in front of the fan-out GETs. Queue-overflow is an
INSTANT 503 + ``Retry-After``; queue-wait is async (a waiter parks in the event
loop, NOT in the thread lane — that is what keeps local routes answering); the
lane self-reports (gauges + WARNING journal lines) so the next convoy is never
silent again.

Harness notes: the middleware tests drive a minimal FastAPI app with the real
middleware, one TestClient (one event loop, hence ONE lane) and request threads,
the same pattern the browse-reader-pool suites use. The lane knobs are module
attributes patched per test; the lane binds to its loop on the first gated
request, so patch before the first request.
"""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from tests.waiting import wait_until

from hermes_cli import fanout_lane


@pytest.fixture(autouse=True)
def _clean_lane_state():
    fanout_lane.reset_lanes()
    yield
    fanout_lane.reset_lanes()


# ---------------------------------------------------------------------------
# Lane mechanics (unit): bounded slots, bounded queue, cancel-safe hand-off
# ---------------------------------------------------------------------------

def test_up_to_size_acquires_now_then_queue_then_reject():
    async def scenario():
        lane = fanout_lane.FanoutLane(size=2, queue_cap=1)
        assert await lane.acquire() == 0.0
        assert await lane.acquire() == 0.0
        waiter = asyncio.ensure_future(lane.acquire())
        await asyncio.sleep(0)
        assert lane.queued == 1
        with pytest.raises(fanout_lane.FanoutQueueFull):
            await lane.acquire()
        lane.release()  # hand-off: the waiter gets the slot, in_flight is unchanged
        wait = await waiter
        assert wait >= 0.0
        lane.release()
        lane.release()
        assert await lane.acquire() >= 0.0
        lane.release()

    asyncio.run(scenario())


def test_queue_is_fifo():
    async def scenario():
        lane = fanout_lane.FanoutLane(size=1, queue_cap=4)
        await lane.acquire()
        order: list = []

        async def _waiter(tag: str) -> None:
            await lane.acquire()
            order.append(tag)
            lane.release()

        a = asyncio.ensure_future(_waiter("a"))
        b = asyncio.ensure_future(_waiter("b"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert lane.queued == 2
        lane.release()  # ONE hand-off; each waiter's own release passes the baton
        await asyncio.gather(a, b)
        assert order == ["a", "b"]
        assert lane.in_flight == 0

    asyncio.run(scenario())


def test_cancelled_waiter_returns_its_slot():
    async def scenario():
        lane = fanout_lane.FanoutLane(size=1, queue_cap=4)
        await lane.acquire()  # the holder keeps its slot for the whole scenario

        # Cancelled while still QUEUED: the queue empties, no slot was granted.
        waiter = asyncio.ensure_future(lane.acquire())
        await asyncio.sleep(0)
        assert lane.queued == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert lane.queued == 0
        assert lane.in_flight == 1

        # Cancelled right AFTER the hand-off granted its future: the granted slot
        # must come back, or the lane leaks capacity per abandoned client.
        waiter = asyncio.ensure_future(lane.acquire())
        await asyncio.sleep(0)
        lane.release()      # hand-off resolves the waiter's future
        waiter.cancel()     # ... and the client vanishes before it resumes
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert lane.queued == 0
        assert lane.in_flight == 0
        assert await lane.acquire() >= 0.0
        lane.release()

    asyncio.run(scenario())


def test_lane_snapshot_reports_the_gauges():
    lane = fanout_lane.FanoutLane(size=8, queue_cap=16)
    snap = lane.snapshot()
    assert snap == {"size": 8, "queue_cap": 16, "in_flight": 0, "queued": 0}


# ---------------------------------------------------------------------------
# Middleware: instant degrade on overflow, thread-free waiting, isolation
# ---------------------------------------------------------------------------

def _make_app(monkeypatch, *, size, queue_cap, warn_s=None, gated=("/api/fanout/probe",)):
    """Minimal app + the real middleware; the probe handler parks on an event so
    the test — never a timer — decides when the lane drains."""
    from fastapi import FastAPI

    state = {
        "entered": threading.Event(),
        "hold": threading.Event(),
        "count": 0,
        "count_lock": threading.Lock(),
    }
    app = FastAPI()
    app.add_middleware(fanout_lane.FanoutLaneMiddleware)

    @app.get("/api/fanout/probe")
    def _fanout_probe():
        with state["count_lock"]:
            state["count"] += 1
        state["entered"].set()
        state["hold"].wait(5)
        return {"ok": True}

    @app.get("/api/local/probe")
    def _local_probe():
        return {"ok": True}

    monkeypatch.setattr(fanout_lane, "LANE_SIZE", size)
    monkeypatch.setattr(fanout_lane, "QUEUE_CAP", queue_cap)
    monkeypatch.setattr(fanout_lane, "WARN_S", 5.0 if warn_s is None else warn_s)
    monkeypatch.setattr(fanout_lane, "GATED_ROUTES", frozenset(gated))
    return state, app


def _fire(client, path, results, key):
    def _run():
        results[key] = client.get(path).status_code
    t = threading.Thread(target=_run)
    t.start()
    return t


def test_overflow_answers_503_with_retry_after(monkeypatch):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=1, queue_cap=0)
    results: dict = {}
    with TestClient(app) as client:
        t = _fire(client, "/api/fanout/probe", results, "first")
        assert state["entered"].wait(5)
        resp = client.get("/api/fanout/probe")
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "2"
        assert "saturated" in resp.json()["error"]
        state["hold"].set()
        t.join(5)
    assert results == {"first": 200}


def test_queued_request_parks_then_is_served_third_is_rejected(monkeypatch):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=1, queue_cap=1)
    results: dict = {}
    with TestClient(app) as client:
        t1 = _fire(client, "/api/fanout/probe", results, "first")
        assert state["entered"].wait(5)
        t2 = _fire(client, "/api/fanout/probe", results, "second")
        wait_until(lambda: fanout_lane.peek_lane() and fanout_lane.peek_lane().queued == 1,
                   what="second request queued on the lane")
        # The queue is full (cap 1): a third concurrent fan-out degrades INSTANTLY.
        assert client.get("/api/fanout/probe").status_code == 503
        state["hold"].set()
        t1.join(5)
        t2.join(5)
    assert results == {"first": 200, "second": 200}


def test_local_routes_bypass_a_saturated_lane(monkeypatch):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=1, queue_cap=0)
    results: dict = {}
    with TestClient(app) as client:
        t = _fire(client, "/api/fanout/probe", results, "first")
        assert state["entered"].wait(5)
        assert client.get("/api/fanout/probe").status_code == 503
        # The isolation payoff: with the fan-out lane capped, thread-needing
        # routes OUTSIDE the lane still answer normally (this call runs on a
        # worker thread — the incident starved exactly this shape).
        assert client.get("/api/local/probe").status_code == 200
        state["hold"].set()
        t.join(5)
    assert results == {"first": 200}


def test_kill_switch_zero_size_passes_everything(monkeypatch):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=0, queue_cap=0)
    results: dict = {}
    with TestClient(app) as client:
        t1 = _fire(client, "/api/fanout/probe", results, "a")
        t2 = _fire(client, "/api/fanout/probe", results, "b")
        # Both handlers RUN CONCURRENTLY: size 0 admits without counting.
        wait_until(lambda: state["count"] == 2, what="both probes in flight together")
        state["hold"].set()
        t1.join(5)
        t2.join(5)
    assert results == {"a": 200, "b": 200}
    assert fanout_lane.peek_lane() is None  # disabled: the gate is never touched


def test_slow_lane_wait_logs_a_warning_with_the_snapshot(monkeypatch, caplog):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=1, queue_cap=1, warn_s=0.01)
    results: dict = {}
    with caplog.at_level(logging.WARNING, logger="hermes_cli.fanout_lane"):
        with TestClient(app) as client:
            t1 = _fire(client, "/api/fanout/probe", results, "first")
            assert state["entered"].wait(5)
            t2 = _fire(client, "/api/fanout/probe", results, "second")
            wait_until(lambda: fanout_lane.peek_lane() and fanout_lane.peek_lane().queued == 1,
                       what="second request queued")
            timer = threading.Timer(0.05, state["hold"].set)  # the queued wait lands >10 ms
            timer.start()
            t1.join(5)
            t2.join(5)
            assert results == {"first": 200, "second": 200}
    waits = [r for r in caplog.records if "lane wait" in r.getMessage()]
    assert waits, caplog.text
    assert "in_flight=" in waits[0].getMessage()
    assert fanout_lane.gauge_snapshot()["lane"]["slow_waits"] == 1


def test_overflow_warning_self_reports_once_per_interval(monkeypatch, caplog):
    from starlette.testclient import TestClient

    state, app = _make_app(monkeypatch, size=1, queue_cap=0)
    results: dict = {}
    with caplog.at_level(logging.WARNING, logger="hermes_cli.fanout_lane"):
        with TestClient(app) as client:
            t = _fire(client, "/api/fanout/probe", results, "first")
            assert state["entered"].wait(5)
            for _ in range(5):
                assert client.get("/api/fanout/probe").status_code == 503
            state["hold"].set()
            t.join(5)
    rejects = [r for r in caplog.records if "rejecting" in r.getMessage()]
    assert len(rejects) == 1  # one loud report per interval, not per request
    assert "in_flight=1" in rejects[0].getMessage()
    assert fanout_lane.gauge_snapshot()["lane"]["rejected"] == 5


# ---------------------------------------------------------------------------
# The gauge route: every family in one read (the convoy must be SELF-REPORTING)
# ---------------------------------------------------------------------------

def test_gauge_route_reports_lane_pool_and_swr(_isolate_hermes_home):
    from starlette.testclient import TestClient

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    body = client.get("/api/ops/fanout-lane").json()
    assert set(body) >= {"gated_routes", "lane", "scan_pool", "swr_refresh"}
    assert set(body["lane"]) >= {"size", "queue_cap", "in_flight", "queued",
                                 "rejected", "slow_waits"}
    assert body["lane"]["size"] == fanout_lane.LANE_SIZE
    assert set(body["scan_pool"]) == {"deadline_hits", "sync_fallbacks"}
    assert set(body["swr_refresh"]) == {"in_flight", "kicked", "failed"}
    assert "/api/profiles/sessions/sidebar" in body["gated_routes"]
    assert "/api/cron/jobs" in body["gated_routes"]
    assert "/api/config" not in body["gated_routes"]
    assert "/api/gateway-connections" not in body["gated_routes"]


def test_admitted_request_records_its_lane_wait_on_the_scope(monkeypatch):
    """t_e93030ef: the perf middleware reads this scope field and lands it on the
    exchange record (lane_wait_ms) — admission wait must be visible per-op even
    when it never crosses the WARN_S line (the whole 2026-12-14 sidebar tail sat
    under 5 s of lane wait, so the warnings said nothing)."""
    monkeypatch.setattr(fanout_lane, "LANE_SIZE", 1)
    monkeypatch.setattr(fanout_lane, "QUEUE_CAP", 4)
    monkeypatch.setattr(fanout_lane, "GATED_ROUTES", frozenset({"/api/fanout/probe"}))
    seen: dict = {}

    async def inner(scope, receive, send):
        seen["wait"] = scope.get(fanout_lane.LANE_WAIT_SCOPE_KEY)

    async def scenario():
        mw = fanout_lane.FanoutLaneMiddleware(inner)
        scope = {"type": "http", "method": "GET", "path": "/api/fanout/probe"}
        await mw(scope, None, None)
        assert seen["wait"] is not None and seen["wait"] >= 0.0
        # A gated request served on a lane that never queued still records the
        # (zero) wait: absence of the field would read as "not instrumented".
        async def inner2(scope, receive, send):
            seen["zero"] = scope.get(fanout_lane.LANE_WAIT_SCOPE_KEY)
        await fanout_lane.FanoutLaneMiddleware(inner2)(
            {"type": "http", "method": "GET", "path": "/api/fanout/probe"}, None, None)
        assert seen["zero"] is not None and seen["zero"] >= 0.0
        # Ungated paths pass through untouched — no field invented for them.
        async def inner3(scope, receive, send):
            seen["free"] = scope.get(fanout_lane.LANE_WAIT_SCOPE_KEY, "absent")
        await fanout_lane.FanoutLaneMiddleware(inner3)(
            {"type": "http", "method": "GET", "path": "/api/local/probe"}, None, None)
        assert seen["free"] == "absent"

    asyncio.run(scenario())
