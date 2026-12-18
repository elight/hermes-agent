"""Pacing for restart-safe external cron worker launches (t_3adfb2f2).

The fleet's watchdog schedules are grid-aligned (``*/5``, ``every 5m``, ``every 1m``), so a
60 s tick dispatches 3-6 due jobs in the same instant and every one of them spawns a worker
whose first seconds are a ~1-core boot (``cron/worker_main.py`` narrows what those seconds
cost; this module bounds how many pay them at once). Two mechanisms, both per gateway
process:

* a concurrency cap — at most ``cron.external_worker_boot_concurrency`` (default 2) launches
  sit inside the boot window (spawn -> ownership ack); a launch that finds a slot free takes
  it with zero added delay, so a lone fire never waits;
* a deterministic offset — waiters sleep a stable per-job-id offset (sha256 over the spread
  ``cron.external_worker_boot_spread_seconds``, default 8 s) before queueing on the cap, so
  the same wave order replays identically in every process instead of turning into a
  thundering herd on the lock.

Neither mechanism may ever stop a fire: a waiter that cannot obtain a slot within
``acquire_timeout`` logs and launches without one (a stuck holder delays, never forbids).
The slot is released when the boot window closes — the ack was seen, the worker died, or the
handoff grace expired — never when the job's script finishes.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
import time
from typing import Callable, Iterator, Optional

logger = logging.getLogger("cron.scheduler")

DEFAULT_BOOT_CONCURRENCY = 2
DEFAULT_BOOT_SPREAD_SECONDS = 8.0
_MAX_SPREAD_SECONDS = 60.0
# A waiter parks at most this long before launching unpaced; the boot window (spawn ->
# ack) measures seconds, so a longer hold means the holder's guard broke.
DEFAULT_ACQUIRE_TIMEOUT_SECONDS = 90.0

_gate_lock = threading.Lock()
_gate: Optional[threading.Semaphore] = None
_gate_capacity: Optional[int] = None


def _cron_config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:  # health: allow BLE001 -- fail-open pacing knob: a config read failure must never stop a cron fire (module docstring contract)
        return {}
    cron_cfg = cfg.get("cron")
    return cron_cfg if isinstance(cron_cfg, dict) else {}


def boot_concurrency() -> int:
    """Configured cap on simultaneous external-worker boots; invalid/absent -> 2."""
    raw = _cron_config().get("external_worker_boot_concurrency")
    if raw is None:
        return DEFAULT_BOOT_CONCURRENCY
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_BOOT_CONCURRENCY
    return value if value >= 1 else DEFAULT_BOOT_CONCURRENCY


def boot_spread_seconds() -> float:
    """Window the waiters' deterministic offsets are spread across; invalid -> 8.0."""
    raw = _cron_config().get("external_worker_boot_spread_seconds")
    if raw is None:
        return DEFAULT_BOOT_SPREAD_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_BOOT_SPREAD_SECONDS
    if value < 0.0 or value > _MAX_SPREAD_SECONDS:
        return DEFAULT_BOOT_SPREAD_SECONDS
    return value


def boot_offset_seconds(job_id: str, spread_seconds: Optional[float] = None) -> float:
    """Stable per-job offset in ``[0, spread)``: sha256, no per-boot RNG, identical in
    every process (test-pinned across a process boundary)."""
    spread = boot_spread_seconds() if spread_seconds is None else float(spread_seconds)
    if spread <= 0.0:
        return 0.0
    digest = hashlib.sha256(str(job_id).encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") % 1_000_000) / 1_000_000 * spread


def _gate_for(capacity: int) -> threading.Semaphore:
    """The process-wide boot gate, rebuilt only when the cap changed. Holders keep the
    object they acquired on, so a mid-flight rebuild cannot release onto the wrong gate."""
    global _gate, _gate_capacity
    with _gate_lock:
        if _gate is None or _gate_capacity != capacity:
            _gate = threading.Semaphore(capacity)
            _gate_capacity = capacity
        return _gate


def _reset_gate_for_tests() -> None:
    global _gate, _gate_capacity
    with _gate_lock:
        _gate = None
        _gate_capacity = None


@contextlib.contextmanager
def launch_boot_slot(
    job_id: str,
    *,
    capacity: Optional[int] = None,
    spread_seconds: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
    acquire_timeout: float = DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
) -> Iterator[bool]:
    """Wrap spawn -> ownership-ack. Yields True when the slot was held, False when the
    launch proceeded unpaced after ``acquire_timeout`` (never blocked forever)."""
    cap = boot_concurrency() if capacity is None else int(capacity)
    gate = _gate_for(cap)
    if gate.acquire(blocking=False):
        try:
            yield True
        finally:
            gate.release()
        return
    # Contended: spread this waiter deterministically, then queue on the cap.
    offset = boot_offset_seconds(job_id, spread_seconds=spread_seconds)
    if offset > 0:
        sleep(offset)
    if not gate.acquire(timeout=acquire_timeout):
        logger.warning(
            "cron external worker launch for job '%s' waited %gs for a boot slot and is "
            "launching unpaced; check worker boot health (ack never seen?)",
            job_id, acquire_timeout,
        )
        yield False
        return
    try:
        yield True
    finally:
        gate.release()
