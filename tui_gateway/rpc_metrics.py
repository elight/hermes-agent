"""Per-method RPC latency accounting for the server's dispatch lanes.

The 2026-12-04 serve saturation was invisible server-side: the 8-worker ``tui-rpc`` pool
was busy with repeated ``profiles.list`` walks, cheap RPCs queued behind them past the
clients' timeouts, and clients disconnected and retried — but nothing on the server
measured per-method latency, so the only evidence lived in client-side close reasons in
``gui.log``. This module records the two numbers that separate a slow handler from a
saturated pool: how long a request waited for a worker (queue) and how long a worker
spent on it (run, including the response write — that is what occupies the worker).

The pool lane records both numbers; the inline lane runs on the event-loop worker with
no queue, so its queue is zero by definition and its run time is the direct starvation
signal. One WARN fires the moment an RPC crosses ``HERMES_RPC_SLOW_MS`` (either number),
and every ``HERMES_RPC_METRICS_INTERVAL_S`` a single compact INFO line ranks methods by
busy milliseconds, so "which RPC starved the pool" is one grep.

:func:`record` is called on the response path, so it swallows its own errors —
accounting must never break an RPC reply. Tests read :func:`drain`.
"""

from __future__ import annotations

import logging
import threading
import time

from tui_gateway._env import env_float

logger = logging.getLogger("tui_gateway")

# Parsed at import (same convention as the pool-size knob in server.py); tests
# monkeypatch these attributes directly.
_SLOW_MS = env_float("HERMES_RPC_SLOW_MS", 1000.0)
_SUMMARY_INTERVAL_S = env_float("HERMES_RPC_METRICS_INTERVAL_S", 60.0)
_MAX_METHODS_IN_SUMMARY = 12

_LOCK = threading.Lock()
_SAMPLES: dict[tuple[str, str], dict] = {}
# Monotonic stamp of the window's FIRST sample; None while the window is empty. A summary
# fires when a sample arrives more than the interval after the first one — an idle period
# emits nothing, and the flush always contains at least the sample that triggered it.
_WINDOW_FIRST: float | None = None
# How many record() calls tripped the safety net. A silent swallow would hide degraded
# accounting; this counter rides every drain() snapshot instead. Incremented without the
# lock deliberately: a lost update on a failure counter is acceptable, a lock inside the
# emergency path is not (record() can fail while holding _LOCK, and _LOCK is not reentrant).
_FAILED = 0


def _stat(method, lane) -> dict:
    key = (str(method), str(lane))
    st = _SAMPLES.get(key)
    if st is None:
        st = _SAMPLES[key] = {"method": key[0], "lane": key[1], "calls": 0,
                              "queue_total_ms": 0.0, "queue_max_ms": 0.0,
                              "run_total_ms": 0.0, "run_max_ms": 0.0, "slow": 0}
    return st


def _format_window(window_s: float) -> str:
    rows = sorted(_SAMPLES.values(), key=lambda s: -(s["queue_total_ms"] + s["run_total_ms"]))
    shown = rows[:_MAX_METHODS_IN_SUMMARY]
    parts = [f"{s['method']}[{s['lane']}] n={s['calls']}"
             f" q_avg={s['queue_total_ms'] / s['calls']:.0f}ms q_max={s['queue_max_ms']:.0f}ms"
             f" run_avg={s['run_total_ms'] / s['calls']:.0f}ms run_max={s['run_max_ms']:.0f}ms"
             for s in shown]
    tail = f" (+{len(rows) - len(shown)} more)" if len(rows) > len(shown) else ""
    line = (f"rpc latency window={window_s:.0f}s calls={sum(s['calls'] for s in rows)}"
            f" slow={sum(s['slow'] for s in rows)}: " + "; ".join(parts) + tail)
    _SAMPLES.clear()
    return line


def record(method, lane, queue_s, run_s) -> None:
    """Account for one completed RPC; never raises (see module docstring)."""
    global _WINDOW_FIRST, _FAILED
    try:
        queue_ms = max(0.0, float(queue_s) * 1000.0)
        run_ms = max(0.0, float(run_s) * 1000.0)
        slow = queue_ms >= _SLOW_MS or run_ms >= _SLOW_MS
        summary = None
        with _LOCK:
            st = _stat(method, lane)
            st["calls"] += 1
            st["queue_total_ms"] += queue_ms
            st["run_total_ms"] += run_ms
            st["queue_max_ms"] = max(st["queue_max_ms"], queue_ms)
            st["run_max_ms"] = max(st["run_max_ms"], run_ms)
            if slow:
                st["slow"] += 1
            now = time.monotonic()
            if _WINDOW_FIRST is None:
                _WINDOW_FIRST = now
            elif now - _WINDOW_FIRST > _SUMMARY_INTERVAL_S:
                summary = _format_window(now - _WINDOW_FIRST)
                _WINDOW_FIRST = now
        if slow:
            logger.warning("slow rpc %s[%s] queue=%.0fms run=%.0fms", method, lane, queue_ms, run_ms)
        if summary:
            logger.info(summary)
    except Exception:  # health: allow BLE001 -- last-resort boundary: telemetry must never fail an RPC reply that already succeeded
        _FAILED += 1  # degraded accounting is counted, not silenced (see drain())


def drain() -> dict:
    """Snapshot the open window and start a new one (tests, diagnostics)."""
    global _WINDOW_FIRST
    with _LOCK:
        now = time.monotonic()
        snapshot = {"window_s": (now - _WINDOW_FIRST) if _WINDOW_FIRST is not None else 0.0,
                    "record_failures": _FAILED,
                    "methods": [dict(s) for s in _SAMPLES.values()]}
        _SAMPLES.clear()
        _WINDOW_FIRST = None  # an empty window starts fresh at the next sample
        return snapshot
