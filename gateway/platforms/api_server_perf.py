"""Perf-telemetry middleware for the OpenAI-compatible aiohttp listener (ADR-293, Decision 6).

One middleware appended innermost to the api_server chain: it times request→response for the
whole OpenAI-compatible surface. SSE responses are NOT timed at handler return (the handler
returns as soon as the stream is set up): ``write``/``write_eof`` are wrapped on the response
instance so the stream contributes ONE aggregate record at close (ttfb + total ms + frame count,
Decision 2 — never a record per frame). The wrapping exists only when the
``HERMES_PERF_TELEMETRY`` knob is on; with it off the middleware is one attribute check per
request and the response object is untouched.

Lives in its own module because ``api_server.py`` sits above the FILE_LINES cap and may not grow.
The dashboard proxies HTTP into internal gateway RPC (hermes_cli/gateway_connection.py) and the
api_server dispatches into runner RPC: the same work can appear as an ``http`` record here and a
``ws``/``stdio`` RPC record from the tui_gateway seam — deliberate, the two surfaces measure
different legs (per the ADR's documented overlap), not a double-count to hide.
"""

from __future__ import annotations

import time
from typing import Any

from aiohttp import web

import perf_telemetry


def _op_of(request: web.Request) -> str:
    """Matched route template (``/v1/chat/completions``, ``/p/{profile}/...`` folded), else the
    normalized raw path — route templates keep ``op`` cardinality bounded by the route table."""
    route = getattr(getattr(request, "match_info", None), "route", None)
    resource = getattr(route, "resource", None)
    canonical = getattr(resource, "canonical", None)
    if isinstance(canonical, str) and canonical:
        if canonical.startswith("/p/{profile}"):
            canonical = "/p/*" + canonical[len("/p/{profile}"):]
        return perf_telemetry.normalize_op(canonical)
    return perf_telemetry.normalize_op(request.path)


def _conn_of(request: web.Request) -> str:
    return str(getattr(request, "remote", None) or "unknown")


def _wrap_stream(t0: float, request: web.Request, response: web.StreamResponse) -> None:
    state = {"first_s": None, "frames": 0}
    original_write = response.write
    original_eof = response.write_eof
    op, conn = _op_of(request), _conn_of(request)

    async def counted_write(data):
        if state["first_s"] is None:
            state["first_s"] = time.monotonic() - t0
        state["frames"] += 1
        return await original_write(data)

    async def counted_eof(*args: Any, **kwargs: Any):
        try:
            return await original_eof(*args, **kwargs)
        finally:
            perf_telemetry.finish_stream(t0, proto="http", surface="api_server", op=op,
                                         conn=conn, first_byte_s=state["first_s"],
                                         frames=state["frames"])

    response.write = counted_write  # type: ignore[method-assign]
    response.write_eof = counted_eof  # type: ignore[method-assign]


@web.middleware
async def api_perf_middleware(request: web.Request, handler):
    """One record per completed exchange on the api_server listener; stream→one aggregate at close."""
    t0 = perf_telemetry.now()
    if t0 is None:
        return await handler(request)

    def _finish(*, status, streaming: bool = False) -> None:
        perf_telemetry.finish_http(t0, surface="api_server", path=request.path,
                                   route=_op_of(request), conn=_conn_of(request),
                                   status=status, streaming=streaming)

    try:
        response = await handler(request)
    except web.HTTPException as exc:  # aiohttp raises 4xx/5xx as exceptions
        _finish(status=exc.status)
        raise
    except Exception:
        _finish(status="error")
        raise
    if getattr(response, "content_type", "") == "text/event-stream":
        # Handler return only sets the stream up: the aggregate lands at write_eof, not here.
        _wrap_stream(t0, request, response)
        return response
    _finish(status=response.status)
    return response
