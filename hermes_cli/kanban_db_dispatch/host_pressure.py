"""Host-level pressure lanes for the kanban spawn budget (t_bf3a5f0f).

Carved out of ``kanban_db_dispatch/__init__.py`` (FILE_LINES shrink, t_836dd5f0
doctrine) when the CPU-load lane was added. Two host signals decide whether a
tick may spawn new workers, both fail-open:

* memory sampling (:func:`_system_memory_sample`) — consumed by the
  memory-pressure guard and the derived ``max_in_progress`` cap that stayed in
  the facade (which patches this seam; conftest pins it too);
* CPU load (``gateway.cpu_status``, load1 per core) — the lane below.

The CPU lane exists because of the 2026-12-09 voice-path incident: 34 worker
scope launches in 10 minutes drove load1 38 -> 82 on 28 cores. MemAvailable
stayed healthy the whole time — a memory-only guard cannot see a CPU convoy.

* ``critical``  -> no new workers this tick (deferred, never dropped);
* ``elevated``  -> at most one new worker this tick (tightens, never widens);
* ``ok`` / ``unknown`` -> no restriction (fail-open).

Ops kill switch: ``HERMES_CPU_GUARD_ELEVATED`` / ``HERMES_CPU_GUARD_CRITICAL``
(both 99 disables without a redeploy).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

_LOG = logging.getLogger("hermes.kanban.host_pressure")


def _system_memory_sample() -> dict:
    """Best-effort system memory snapshot (KiB values), ``{}`` when unknown.

    Local import keeps ``kanban_db`` importable without the gateway package.
    Module-level indirection is also the test seam — conftest patches this to
    ``{}`` so results don't depend on the CI runner's live memory. The facade
    re-exports this name so ``monkeypatch.setattr(kbd, ...)`` keeps working;
    the facade callers resolve it through the facade's globals.
    """
    try:
        from gateway.lifecycle_ledger import sample_memory
        return sample_memory() or {}
    except (ImportError, OSError):
        return {}


def cpu_pressure_level(sample: Optional[dict] = None) -> str:
    """Host load ``ok``/``elevated``/``critical``/``unknown`` for this tick.

    Separate module function = the test seam: monkeypatch
    ``host_pressure.cpu_pressure_level`` to script a tick. Fail-open: an
    import or read problem answers ``unknown`` (no restriction).
    """
    try:
        from gateway.cpu_status import classify_load
    except ImportError:
        return "unknown"
    return classify_load(sample)


def apply_cpu_pace(
    result: Any, may_spawn: bool, spawn_budget: Optional[int]
) -> tuple[bool, Optional[int]]:
    """``(may_spawn, spawn_budget)`` after the CPU lane; stamps
    ``result.cpu_pressure`` when it restricted the tick.

    Called last in ``_tick_spawn_budget``: an already-frozen tick (caps or
    critical memory) never consults it, and an elevated clamp only tightens
    a budget (``None`` = uncapped reads as above 1).
    """
    if not may_spawn:
        return may_spawn, spawn_budget
    pressure = cpu_pressure_level()
    if pressure == "critical":
        result.cpu_pressure = pressure
        _LOG.warning(
            "kanban dispatch: host CPU load is critical; spawning no new "
            "workers this tick (deferred, not dropped)"
        )
        return False, None
    if pressure == "elevated":
        result.cpu_pressure = pressure
        if spawn_budget is None or spawn_budget > 1:
            _LOG.warning(
                "kanban dispatch: host CPU load is elevated; limiting to at "
                "most 1 new worker this tick"
            )
            spawn_budget = 1
    return True, spawn_budget
