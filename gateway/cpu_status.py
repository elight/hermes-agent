"""Host CPU-load sampling for the dispatch guards (t_bf3a5f0f).

The 2026-12-09 voice-path incident: 34 ``hermes-worker-*``/probe scope launches in
10 minutes (cron + kanban fan-out) drove load1 38 -> 82 on 28 cores and starved
the serve loop (serve_ms 1775 vs ~275 baseline p95). The kanban dispatcher and
the cron ticker both consult this module before spawning a convoy.

Classification is ``load1`` relative to core count, so a 4-core laptop and a
28-core VM trip at the same saturation, not the same absolute number. The
incident measured ratios 1.36 -> 2.05 -> 2.93 while the voice path died; the
chronic baseline sits near 0.3, so the defaults (elevated 1.25, critical 2.0)
bracket the incident and never trip on the baseline.

Fail-open doctrine (mirrors :mod:`gateway.memory_status`): an unreadable
/proc — non-Linux, container weirdness — answers ``"unknown"``, which imposes
no restriction. Dispatch must never die because a probe did.

Ops knobs (read per call, no restart needed): ``HERMES_CPU_GUARD_ELEVATED`` /
``HERMES_CPU_GUARD_CRITICAL`` set the ratio floors; setting both to 99
disables the guards without a redeploy.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping, Optional

# Every level ``classify_load`` can return.
PRESSURE_LEVELS = ("ok", "elevated", "critical", "unknown")
PRESSURE_CRITICAL = "critical"
PRESSURE_ELEVATED = "elevated"

# Ratio floors (load1 / cores), worst-first semantics: critical is checked
# before elevated. Chosen from the measured incident, see module docstring.
DEFAULT_ELEVATED_RATIO = 1.25
DEFAULT_CRITICAL_RATIO = 2.0
ENV_ELEVATED_RATIO = "HERMES_CPU_GUARD_ELEVATED"  # health: allow HX002 -- ops kill-switch for the load guard; a runtime valve, documented in the PR
ENV_CRITICAL_RATIO = "HERMES_CPU_GUARD_CRITICAL"  # health: allow HX002 -- ops kill-switch for the load guard; a runtime valve, documented in the PR


def _ratio_floor(name: str, default: float) -> float:
    """Env-overridden ratio floor; garbage/empty falls back to *default*.

    Read fresh every call so ops can flip the knob (or disable the guard with
    99) without restarting anything.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def sample_load() -> dict:
    """``{"load1": float, "cores": float}`` read from ``/proc/loadavg``;
    ``{}`` when unavailable or malformed (non-Linux included)."""
    try:
        fields = Path("/proc/loadavg").read_text(encoding="utf-8-sig").split()
        load1 = float(fields[0])
    except (OSError, IndexError, ValueError):
        return {}
    cores = os.cpu_count() or 0
    if not math.isfinite(load1) or load1 < 0 or cores <= 0:
        return {}
    return {"load1": load1, "cores": float(cores)}


def classify_load(sample: Optional[Mapping[str, Any]] = None) -> str:
    """``ok``/``elevated``/``critical`` for *sample* (default: live sample);
    ``unknown`` when it is missing/malformed — "could not read it" must never
    read as "fine" *and* must never gate dispatch (fail-open).

    Never raises: every input shape that ``sample_load`` cannot produce is
    classified, not propagated.
    """
    if sample is None:
        sample = sample_load()
    if not isinstance(sample, Mapping):
        return "unknown"
    try:
        load1 = float(sample["load1"])
        cores = float(sample["cores"])
    except (KeyError, TypeError, ValueError):
        return "unknown"
    if not math.isfinite(load1) or load1 < 0 or not math.isfinite(cores) or cores <= 0:
        return "unknown"
    ratio = load1 / cores
    if ratio >= _ratio_floor(ENV_CRITICAL_RATIO, DEFAULT_CRITICAL_RATIO):
        return PRESSURE_CRITICAL
    if ratio >= _ratio_floor(ENV_ELEVATED_RATIO, DEFAULT_ELEVATED_RATIO):
        return PRESSURE_ELEVATED
    return "ok"
