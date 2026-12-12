"""Provider-path breaker state as always-on gauges (card t_d5ba90d8).

The breaker itself is ``agent/provider_locks.py``: a closed egress path refuses every dial
locally and reopens itself when the provider's own reset time passes. Until now the only
way to ask "which paths are closed right now" was inside a process — ``hermes providers``
or the dashboard route. These gauges answer the same question in the Prometheus scrape:
they are appended to the ADR-293 textfile that the two monitored daemons (``proc=gateway``
/ ``proc=serve``) rewrite every ~20 s, so the "Open provider paths" panel on the
hermes-agent perf dashboard reads one pipeline, not two.

Families (the exact contract is pinned by tests/unit/test_provider_lock_metrics.py):

    hermes_provider_lock_open{path,class,proc}                 1 while the path is closed
    hermes_provider_lock_age_seconds{path,class,proc}          time since it closed
    hermes_provider_lock_expires_in_seconds{path,class,proc}   window left; absent for a
                                                               ``billing`` lock, which has
                                                               no expiry at all
    hermes_provider_locks_open{proc}                           how many paths are closed;
                                                               ALWAYS rendered, 0 included
                                                               — the floor is what lets a
                                                               panel tell "nothing is
                                                               closed" from "the exporter
                                                               is not deployed"

Stdlib at module scope, on purpose: ``perf_metrics`` is stdlib-only by doctrine ("the
instrument must not die because a venv is mid-rebuild"), and ``agent.provider_locks``
pulls httpx. The import therefore lives inside :func:`render_lines`, on the writer tick,
where a dead venv is survivable — errors propagate to perf_metrics' single last-resort
boundary and surface in ``hermes_perf_metrics_failures_total`` rather than blacking out
the registry.

Cardinality: one series set per closed path. Path values are provider slugs bounded by
the fleet's provider configs; ``_LOCK_SERIES_CAP`` bounds even a pathological lock
directory (a relay publishing garbage ``owned_by`` values, hand-edited files) so a scrape
can never explode. The cap cuts the per-path breakdown only — the total series always
counts everything, and the breach logs one WARNING per process.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger("provider_lock_metrics")

# Upper bound on the per-path breakdown; see the cardinality paragraph above. 64 closed
# paths is already every egress the fleet has, closed, several times over.
_LOCK_SERIES_CAP = 64
_cap_warned = False


def _esc(value: str) -> str:
    """Prometheus label-value escaping — the perf_metrics._esc rules.

    Deliberately mirrored, not imported: the perf_metrics -> provider_lock_metrics edge
    must stay one-way, and the shared body is three lines. Lock paths are sanitized slugs
    and classes come from a fixed set, so this is a guard against a hand-edited lock file,
    not a hot trust boundary.
    """
    text = str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(value: float) -> str:
    """A gauge value: never negative (clock skew must not render a negative age), fixed
    3-decimal seconds — readable, and valid Prometheus float syntax."""
    return f"{max(0.0, float(value)):.3f}"


def render_lines(*, proc: str) -> list[str]:
    """The breaker families as text-format lines. Raises whatever the lock layer raises;
    :mod:`perf_metrics` owns the catch (one boundary, counted, never silent)."""
    from agent.provider_locks import list_locks  # deferred: keeps this import stdlib-only

    locks = list_locks()
    total = len(locks)
    # Newest closures are the interesting ones; ties break on path so the render is stable
    # across scrapes and a capped breakdown never flaps between two equally-old paths.
    shown = sorted(locks, key=lambda lock: (-lock.locked_at, lock.path))[:_LOCK_SERIES_CAP]
    global _cap_warned
    if total > len(shown) and not _cap_warned:
        _cap_warned = True
        logger.warning("provider lock metrics: %d closed paths, breakdown capped at %d — "
                       "the total series still counts all of them; something is closing "
                       "paths far faster than the dash can list them", total,
                       _LOCK_SERIES_CAP)
    now = time.time()
    out: list[str] = [
        "# HELP hermes_provider_lock_open 1 while this provider egress path is closed: "
        "dials on it are refused locally and fall back. No samples means nothing is "
        "closed, not that state is unknown.",
        "# TYPE hermes_provider_lock_open gauge",
        "# HELP hermes_provider_lock_age_seconds Seconds since the provider path closed.",
        "# TYPE hermes_provider_lock_age_seconds gauge",
        "# HELP hermes_provider_lock_expires_in_seconds Seconds left on a transient "
        "(rate-limit) closure. Absent for a billing lock: those wait for "
        "`hermes providers --reopen`.",
        "# TYPE hermes_provider_lock_expires_in_seconds gauge",
        "# HELP hermes_provider_locks_open How many provider paths this daemon sees "
        "closed. Always rendered — 0 means nothing is closed; no sample at all means the "
        "exporter (or this daemon generation) is not there.",
        "# TYPE hermes_provider_locks_open gauge",
    ]
    for lock in shown:
        base = (f'path="{_esc(lock.path)}",class="{_esc(lock.lock_class)}",'
                f'proc="{_esc(proc)}"')
        out.append(f"hermes_provider_lock_open{{{base}}} 1")
    for lock in shown:
        base = (f'path="{_esc(lock.path)}",class="{_esc(lock.lock_class)}",'
                f'proc="{_esc(proc)}"')
        out.append(f"hermes_provider_lock_age_seconds{{{base}}} {_fmt(now - lock.locked_at)}")
    for lock in shown:
        if lock.expires_at is None:
            continue  # a billing closure is open-ended; there is no window left to count
        base = (f'path="{_esc(lock.path)}",class="{_esc(lock.lock_class)}",'
                f'proc="{_esc(proc)}"')
        out.append(f"hermes_provider_lock_expires_in_seconds{{{base}}} "
                   f"{_fmt(lock.expires_at - now)}")
    out.append(f'hermes_provider_locks_open{{proc="{_esc(proc)}"}} {total}')
    return out
