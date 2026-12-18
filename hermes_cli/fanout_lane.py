"""The bounded fan-out lane: dashboard fleet-scan routes get capped admission (t_c93037b5).

The 2026-12-12 convoy (RCA t_12bfd89c): every sync-def dashboard handler shares
the anyio 40-thread worker lane. Enough fan-out scans in flight (each one ~30 s
pool deadline PLUS a full synchronous fleet re-read) filled it, and everything
that needed a thread queued behind them with NO wall — /api/gateway-connections
peaked at 58 minutes while the async /api/config answered normally throughout.
The shape is bistable: arrivals above service rate = minutes of convoy for
~100 % of dashboard traffic, then FIFO self-drain. Cache work lowers service
time; it does not remove the positive feedback loop.

The cure wraps, it does not restructure: a bounded semaphore (default 8) in
front of the fan-out GETs plus a bounded queue (default 16). Queue-overflow
answers an INSTANT 503 + ``Retry-After`` (clients already retry; cached
surfaces stale-serve meanwhile — degradation, not data loss). Queued requests
park on an asyncio future in the EVENT LOOP, never in the thread lane, so
fan-out can occupy at most ``LANE_SIZE`` of the 40 worker threads and local
routes stop queueing behind them.

The lane is per event loop (one uvicorn/serve process = one loop = one lane).
The middleware is pure ASGI and added FIRST (innermost): the auth gates run
first, the lane gate runs last before route dispatch, and ungated requests pay
one path-set lookup and nothing else.

Knobs parsed at import like every gateway knob; readers consult the module
attributes at CALL time, tests patch the attributes:
  HERMES_FANOUT_LANE_SIZE=n           concurrent fan-out ceiling (default 8);
                                      0 disables the gate entirely (operator
                                      kill switch, byte-for-byte pre-change)
  HERMES_FANOUT_LANE_QUEUE=n          seats waiting for a slot (default 16);
                                      arrivals past that get the 503
  HERMES_FANOUT_LANE_WARN_S=s         lane-wait WARNING threshold (default 5)
  HERMES_FANOUT_LANE_RETRY_AFTER_S=s  Retry-After on overflow (default 2)
  HERMES_FANOUT_LANE_ROUTES=a,b,c     exact GET paths, replaces the default
                                      gated set (see _DEFAULT_GATED_ROUTES)

The convoy must never be silent again (12-12 logged ZERO journal lines for 95
minutes): waits past WARN_S and overflow rejections log WARNING (rate-limited
per kind), and every counter is readable at ``GET /api/ops/fanout-lane``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import weakref
from collections import deque
from typing import Optional

from tui_gateway._env import env_float, env_int

_log = logging.getLogger("hermes_cli.fanout_lane")

# The routes that hold a worker thread for fleet-scan work: every one of them
# reads (or fans out over) MANY profile stores per request. /api/profiles,
# /api/config and /api/gateway-connections are deliberately NOT gated — the
# acceptance bar is that local routes STAY FAST while fan-out degrades; they
# are protected by the lane cap (fan-out can no longer monopolize the shared
# 40-thread pool), not by admission. /api/plugins/kanban/board joined after the
# 2026-12-13 readback (p50 5.5 s, max 77.4 s — the same convoy shape, and a
# 503 in 0 ms is the user-facing fix for it).
_DEFAULT_GATED_ROUTES = (
    "/api/profiles/sessions",
    "/api/profiles/sessions/sidebar",
    "/api/profiles/projects/tree",
    "/api/sessions",
    "/api/cron/jobs",
    "/api/plugins/kanban/board",
)

LANE_SIZE = env_int("HERMES_FANOUT_LANE_SIZE", 8)
QUEUE_CAP = env_int("HERMES_FANOUT_LANE_QUEUE", 16)
WARN_S = env_float("HERMES_FANOUT_LANE_WARN_S", 5.0)
# ASGI scope key carrying this request's lane-admission wait in ms (set on admit,
# read by the perf middleware's finish_http — card t_e93030ef).
LANE_WAIT_SCOPE_KEY = "hermes....t_ms"
RETRY_AFTER_S = env_int("HERMES_FANOUT_LANE_RETRY_AFTER_S", 2)

# health: allow HX002, HX005 -- operator saturation valves mirroring HERMES_PROFILE_SCAN_* (this lane pairs with that pool; the kill switch must be settable via the unit's Environment= before config resolution, and works with a broken config; numeric settings, not secrets, and HERMES_FANOUT_LANE_ROUTES overrides the gated path set). Knobs parse at import but are read at CALL time as module attributes (the documented test/operator seam mirroring profile_scan_pool); a launch-profile-pinned number is what an admission gate needs — mid-flight size changes would make the queue math unsound.
_routes_override = os.environ.get("HERMES_FANOUT_LANE_ROUTES", "").strip()
GATED_ROUTES = (frozenset(p.strip() for p in _routes_override.split(",") if p.strip())
                if _routes_override else frozenset(_DEFAULT_GATED_ROUTES))

#: Minimum seconds between two WARNINGs of the same kind: a convoy must be
#: LOUD, but one line per saturated request would be its own incident.
WARN_MIN_INTERVAL_S = 30.0


class FanoutQueueFull(RuntimeError):
    """No free slot AND no queue seat: the request degrades instantly."""


class FanoutLane:
    """Asyncio-native bounded semaphore with a bounded FIFO queue.

    ``acquire()`` returns the wait in seconds and NEVER occupies a worker thread
    while queueing — the waiter parks on a future in the event loop, which is
    the whole point (the incident's queue was the thread pool itself).
    ``release()`` hands the slot straight to the oldest waiter, so ``in_flight``
    always counts granted slots. Cancel-safe: an abandoned waiter that was
    already handed its slot returns it to the lane."""

    def __init__(self, size: int, queue_cap: int) -> None:
        self.size = size
        self.queue_cap = max(0, queue_cap)
        self.in_flight = 0
        self._waiters: deque[asyncio.Future] = deque()

    @property
    def queued(self) -> int:
        return len(self._waiters)

    async def acquire(self) -> float:
        if self.in_flight < self.size:
            self.in_flight += 1
            return 0.0
        if len(self._waiters) >= self.queue_cap:
            raise FanoutQueueFull()
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        started = time.monotonic()
        try:
            await fut
        except asyncio.CancelledError:
            try:
                self._waiters.remove(fut)
            except ValueError:
                # The slot was already handed to us (release popped + resolved
                # the future) and the client vanished before resuming: give
                # the granted slot back or the lane leaks capacity.
                self.release()
            raise
        return time.monotonic() - started

    def release(self) -> None:
        if self._waiters:
            self._waiters.popleft().set_result(None)  # direct hand-off, count holds
        else:
            self.in_flight = max(0, self.in_flight - 1)

    def snapshot(self) -> dict:
        return {"size": self.size, "queue_cap": self.queue_cap,
                "in_flight": self.in_flight, "queued": len(self._waiters)}


# One lane per event loop: the cap bounds the thread pool a loop owns, and the
# futures must live on that loop. WeakKey: test portals come and go; the
# production process keeps exactly one strong entry alive for its own loop.
_lanes: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

_counters_lock = threading.Lock()
_counters = {"rejected": 0, "slow_waits": 0}
_last_warn: dict = {}


def lane_for_loop() -> FanoutLane:
    """This loop's lane, created from the current knob values on first use."""
    loop = asyncio.get_running_loop()
    lane = _lanes.get(loop)
    if lane is None:
        lane = FanoutLane(size=LANE_SIZE, queue_cap=QUEUE_CAP)
        _lanes[loop] = lane
    return lane


def peek_lane() -> Optional[FanoutLane]:
    """The most recently created lane, or None. Gauge/test seam for callers
    outside any gated request (never inside latency-sensitive code)."""
    lanes = list(_lanes.values())
    return lanes[-1] if lanes else None


def reset_lanes() -> None:
    """Test seam: drop lanes, counters and the warning rate-limit memory."""
    _lanes.clear()
    with _counters_lock:
        for key in _counters:
            _counters[key] = 0
        _last_warn.clear()


def _count(name: str) -> None:
    with _counters_lock:
        _counters[name] += 1


def _warn(kind: str, msg: str, *args) -> None:
    """WARNING per kind at most once per WARN_MIN_INTERVAL_S. The counters stay
    exact even while the journal stays calm — the gauges carry the truth."""
    now = time.monotonic()
    with _counters_lock:
        last = _last_warn.get(kind)
        if last is not None and now - last < WARN_MIN_INTERVAL_S:
            return
        _last_warn[kind] = now
    _log.warning(msg, *args)


def gauge_snapshot() -> dict:
    """Every convoy gauge in one read: the lane itself, the scan pool's
    degradation counters, and the SWR background-refresh concurrency. Backs
    ``GET /api/ops/fanout-lane`` — the acceptance probe for "gauges show the
    convoy"."""
    from hermes_cli import profile_scan_pool

    lane = peek_lane() or FanoutLane(size=LANE_SIZE, queue_cap=QUEUE_CAP)
    with _counters_lock:
        counters = dict(_counters)
    lane_g = lane.snapshot() | {"rejected": counters["rejected"],
                                "slow_waits": counters["slow_waits"]}
    try:
        from tui_gateway import session_list_cache
        swr = session_list_cache.refresh_stats()
    except ImportError:  # stripped/standalone context: the gauge still answers
        swr = {"in_flight": 0, "kicked": 0, "failed": 0}
    return {"gated_routes": sorted(GATED_ROUTES), "lane": lane_g,
            "scan_pool": profile_scan_pool.stats(), "swr_refresh": swr}


async def _respond_503(send) -> None:
    body = json.dumps({"error": "fan-out lane saturated",
                       "retry_after_s": max(1, RETRY_AFTER_S)}).encode("utf-8")
    await send({"type": "http.response.start", "status": 503, "headers": [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"retry-after", str(max(1, RETRY_AFTER_S)).encode("ascii")),
    ]})
    await send({"type": "http.response.body", "body": body})


class FanoutLaneMiddleware:
    """Pure-ASGI admission gate for the gated GETs. Every other scope/path/
    method — and the whole process when LANE_SIZE <= 0 — passes straight
    through untouched."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (scope["type"] != "http" or scope.get("method") != "GET"
                or LANE_SIZE <= 0 or scope["path"] not in GATED_ROUTES):
            await self.app(scope, receive, send)
            return
        lane = lane_for_loop()
        try:
            waited = await lane.acquire()
        except FanoutQueueFull:
            _count("rejected")
            snap = lane.snapshot()
            _warn("overflow",
                  "fan-out lane rejecting %s (in_flight=%d queued=%d size=%d queue_cap=%d)",
                  scope["path"], snap["in_flight"], snap["queued"],
                  snap["size"], snap["queue_cap"])
            await _respond_503(send)
            return
        if waited > WARN_S:
            _count("slow_waits")
            snap = lane.snapshot()
            _warn("slow-wait",
                  "fan-out lane wait %.1fs for %s (in_flight=%d queued=%d size=%d)",
                  waited, scope["path"], snap["in_flight"], snap["queued"], snap["size"])
        # t_e93030ef: the perf middleware reads this after downstream returns and
        # lands it on the exchange record (lane_wait_ms). The WARN_S line above
        # only fires past 5 s — the whole 2026-12-14 sidebar tail sat UNDER it,
        # which is exactly why the per-op number has to exist.
        scope[LANE_WAIT_SCOPE_KEY] = round(waited * 1000.0, 3)
        try:
            await self.app(scope, receive, send)
        finally:
            lane.release()
