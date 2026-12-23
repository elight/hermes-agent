"""Per-leg turn-build timing: what the user waits on between "sent" and "thinking" (t_e4c49984).

The gateway request histograms (``perf_metrics``) say how long an *exchange* took; they cannot
say where a turn's ~30 s went, because the wait is not one exchange. It is a chain of steps —
spawn the worker, import the runtime, load plugins, register tools, recall memory, build the
context, pick the provider, wait for the first token — and on 2026-12-12 the only way to split
them was an hour of hand-correlating ``agent.log`` against ``perf-telemetry.log``. This module is
that split, as a histogram.

Three rules make the numbers trustworthy enough to alert on:

**A closed vocabulary.** :data:`LEGS` is the whole leg namespace. A call with an unrecognised
name folds to ``other`` instead of minting a series, so a typo can never become a cardinality
incident, and the dashboard can enumerate every leg a turn can report.

**Labels are the whole cardinality budget.** ``profile`` / ``model`` / ``surface`` — and
deliberately NO session or connection label: the per-caller attribution ADR-293 keeps in the
raw log has no place in an always-on series set. ``profile`` x ``model`` x ``surface``
combinations are capped in ``perf_metrics`` and the tail folds, the same last-resort shape as
the op cap. A leg is bound to a profile/model/surface by :func:`bind_turn`, called ONCE at turn
start from inside the turn: a gateway serves many profiles from one process, so an ambient read
outside a turn would be a silent default-profile leak (gateway/AGENTS.md § Profile scope).

**A worker's numbers ride the owner wire.** The one-turn worker (``agent.managed_worker``) is
not one of the two monitored daemons, so ``perf_metrics.process_identity()`` is ``None`` for it
and it can never write the textfile collector (the t_e6042319 single-writer rule). Every leg is
therefore kept twice: recorded in the local registry, and kept in a per-turn bag the owner drains
and re-records under the labels the OWNER holds (``policy.model``, the session's profile). Same
design as ``ready``/``result``: the child reports numbers, the authority owns attribution.

Like ``perf_metrics``: stdlib only, and no entry point ever raises — accounting must never fail
the turn it measures (rpc_metrics doctrine).
"""

from __future__ import annotations

import contextlib
import functools
import math
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import Any

import perf_metrics

# The complete leg namespace, in turn order. ``mcp_discovery`` is not on the card's minimum
# list but the worker already times it (t_38098310's boot legs) and dropping a measured leg
# would put the unexplained seconds back into ``other``.
LEGS = ("worker_spawn", "imports", "plugin_load", "tool_registry", "mcp_discovery",
        "context_build", "memory_recall", "provider_select", "first_token_wait", "other")

#: Label value for a leg measured before any turn bound one. Never the launch profile's name:
#: an unbound read in a multiplexed process would attribute every stranger's turn to whoever
#: started the daemon.
UNBOUND = "unknown"

# One observation can never plausibly exceed this (30 min); it bounds what a runaway caller can
# push into a bucket before the cap machinery notices anything.
_MAX_SECONDS = 1800.0

_labels: ContextVar[tuple[str, str, str] | None] = ContextVar("turn_leg_labels", default=None)
_active_legs: ContextVar[frozenset[str]] = ContextVar("turn_leg_active_legs", default=frozenset())
_bag: dict[str, float] = {}
_bag_lock = threading.Lock()


def bind_turn(*, profile: Any = None, model: Any = None, surface: Any = None) -> None:
    """Stamp the labels for every leg measured from here on.

    Call it INSIDE the turn (turn start, agent construction, or the owner's per-turn prep) so
    the values are this turn's, not the process's: a gateway multiplexes profiles, so the same
    line must report different profiles on different turns. Calling it twice in one turn (the
    owner's prep, then the agent loop) is fine — it restamps. The ship bag is NOT cleared here:
    legs measured before the first bind belong to this turn too, and ``drain()`` is the only
    clearing point. Values are strings; anything falsy or over length becomes :data:`UNBOUND`
    so a missing field degrades the label, not the metric.
    """
    _labels.set((_clean_label(profile), _clean_label(model), _clean_label(surface)))


def _clean_label(value: Any) -> str:
    text = str(value).strip() if value else ""
    return text[:64] or UNBOUND


def current_labels() -> tuple[str, str, str]:
    """This turn's ``(profile, model, surface)``, or :data:`UNBOUND` for each unbound part."""
    return _labels.get() or (UNBOUND, UNBOUND, UNBOUND)


def observe(leg: str, seconds: Any) -> None:
    """Record one completed leg. Never raises, never changes the caller's flow."""
    name = leg if leg in LEGS else "other"
    value = _seconds(seconds)
    if value is None:
        perf_metrics.note_failure()
        return
    profile, model, surface = current_labels()
    perf_metrics.observe_turn_leg(leg=name, seconds=value, profile=profile, model=model,
                                  surface=surface)
    with _bag_lock:  # kept for the owner: a worker's own registry is never scraped
        _bag[name] = value


@contextlib.contextmanager
def leg(name: str) -> Iterator[None]:
    """Time one step as ``name``. Measures the block; changes nothing about it."""
    started = time.perf_counter()
    try:
        yield
    finally:
        observe(name, time.perf_counter() - started)


def legged(name: str) -> Callable:
    """Decorator form of :func:`leg` for a step that is already a function."""
    def wrap(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def call(*args, **kwargs):
            active = _active_legs.get()
            if name in active:
                # A module imported by the wrapped step can call the same step again while
                # discovery is still in progress. That is one logical leg, not two observations.
                return fn(*args, **kwargs)
            token = _active_legs.set(active.union((name,)))
            try:
                with leg(name):
                    return fn(*args, **kwargs)
            finally:
                _active_legs.reset(token)
        return call
    return wrap


def pending() -> dict[str, float]:
    """A copy of this turn's leg bag (what a worker would ship to its owner)."""
    with _bag_lock:
        return dict(_bag)


def drain() -> dict[str, float]:
    """Take the bag and empty it: each shipped leg is shipped exactly once."""
    with _bag_lock:
        taken = dict(_bag)
        _bag.clear()
    return taken


def ingest(legs: Any, *, profile: Any = None, model: Any = None, surface: Any = None) -> None:
    """Record legs a child process reported, under the labels the OWNER holds.

    Accepts whatever a frame carried: anything that is not a ``{name: number}`` mapping is
    dropped (counted), because an older or malformed worker must not end a turn.
    """
    if not isinstance(legs, dict):
        perf_metrics.note_failure()
        return
    for name, seconds in legs.items():
        value = _seconds(seconds)
        if value is None:
            perf_metrics.note_failure()
            continue
        known = name if isinstance(name, str) and name in LEGS else "other"
        perf_metrics.observe_turn_leg(leg=known, seconds=value,
                                      profile=_clean_label(profile), model=_clean_label(model),
                                      surface=_clean_label(surface))


def _seconds(value: Any) -> float | None:
    """A usable duration, or None. Bools and non-finite numbers are not durations."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > _MAX_SECONDS:
        return None
    return number


def reset() -> None:
    """Drop per-turn state (test/diagnostic seam; production never calls it)."""
    _labels.set(None)
    _active_legs.set(frozenset())
    with _bag_lock:
        _bag.clear()
