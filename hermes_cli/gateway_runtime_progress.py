"""Adaptive startup deadline for ``ensure_gateway_runtime``: a cold start that keeps burning CPU is
slow, not hung.

On a CPU-starved host (a cgroup quota, a loaded CI runner) a cold boot's few seconds of CPU can take
minutes of wall time, and a fixed deadline turns every such start into ``starting: deadline``. A
default ensure therefore waits past its base deadline while the start's owner process measurably
progresses, up to :data:`MAX_ADAPTIVE_TIMEOUT`. An owner that makes no CPU progress (blocked on a
lock, deadlocked, stopped) still fails at the base deadline, so a hung start is reported as promptly
as before. Progress is read on the home's verified running gateway, else the process this call
spawned (not its descendants: on Windows a uv venv launcher waits on its child, so a start there
keeps the base deadline until the gateway publishes its lock).

A wait on a MULTIPLEXER ROOT is the one exception to the ceiling: a root restart that every served
profile outwaits is longer than any single start (a fleet boot storm measured ~6.4 min), and a live
root's healthy background CPU is evidence of life, not of the pending start's progress. While the
sampled owner is a root whose boot is recent, the ceiling is that boot's budget
(:data:`RECENT_ROOT_BOOT_BUDGET_S`) instead of :data:`MAX_ADAPTIVE_TIMEOUT` — the observable fact
"my root is still booting" extends the wait, the root's busyness alone never does.

An explicit timeout is hard. That covers ``hermes gateway ensure/attach --timeout`` (Desktop runs it
under its own outer timer) and the Ink TUI bootstrap; the adaptive wait serves the in-process clients
(``hermes -z``, ``chat -q``, cron, kanban workers, ACP).
"""
from __future__ import annotations

import math
import time
from pathlib import Path

# Hard ceiling on a default ensure's wait while its owner keeps progressing (a cold boot measured
# ~160 s of wall time at a 5% CPU quota).
MAX_ADAPTIVE_TIMEOUT = 300.0
# A restart of the MULTIPLEXER ROOT many profiles wait on outlasts that cap: a full boot storm with
# the fleet's 15 profiles measured ~6.4 min of wall time before the first admission (Dec 6: root
# restarted 03:02:02, first admissions 03:08:48). A reconnecting client died at the cap ~1 min before
# its root offered the seat. The root's healthy background CPU is not evidence about a pending start,
# so the extension instead keys on what IS observable: the awaited root's boot is recent. While the
# sampled owner is a root that started within this budget, the adaptive ceiling is that boot's budget,
# not MAX_ADAPTIVE_TIMEOUT. Still gated on CPU progress: a stalled fresh boot is caught within a window.
RECENT_ROOT_BOOT_BUDGET_S = 600.0
# CPU the owner must accrue per window to count as progressing. A parked or stopped process accrues
# ~0; a boot even at a 5% quota accrues several times this.
PROGRESS_WINDOW_S = 15.0
_MIN_CPU_PER_WINDOW_S = 0.1
# A progressing start keeps the deadline one window (plus slack) ahead, so it survives until the next
# verdict; an owner that stalls after progressing fails within about one window. Sampled at most this
# often (a few lock-record reads and one psutil call).
_LEAD_S = PROGRESS_WINDOW_S + 5.0
_SAMPLE_EVERY_S = 1.0


def _starting_owner_pid(homes, child) -> int | None:
    """The pending start's process: a verified running gateway of one of ``homes`` (the profile's
    own, or the multiplexer root this call started: runtime lock held, PID record matching a live
    gateway of that home), else the child this call spawned. Never a bare lock record, which a
    backup or restore holding the home also writes."""
    from gateway.status import get_running_pid
    for home in dict.fromkeys(homes):
        if (pid := get_running_pid(Path(home) / "gateway.pid", cleanup_stale=False)) is not None:
            return pid
    return getattr(child, "pid", None)


def _cpu_seconds(pid: int) -> float | None:
    import psutil

    try:
        times = psutil.Process(pid).cpu_times()
    except (psutil.Error, OSError):  # gone, or another user's (AccessDenied): no progress evidence
        return None
    return times.user + times.system


def _process_start_wall(pid: int) -> float | None:
    """Wall-clock (``time.time`` epoch) instant the process was created, or None."""
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError):
        return None


def _recent_root_boot_ceiling(pid: int | None, roots) -> float | None:
    """Until when a fresh boot of the awaited root justifies stretching the wait: the wall-clock
    instant ``pid``'s boot budget ends, or None.

    *pid* must be the verified running gateway of one of ``roots`` (multiplexer homes this call
    awaits, never the profile's own), and its boot younger than :data:`RECENT_ROOT_BOOT_BUDGET_S`.
    This is the honest replacement for crediting a root's healthy background CPU as a pending
    start's progress: it raises the ceiling exactly while the observable fact is "the root that
    will serve me is still booting", and stops the moment that fact is no longer true.
    """
    if pid is None or not roots:
        return None
    from gateway.status import get_running_pid
    for root in dict.fromkeys(roots):
        if get_running_pid(Path(root) / "gateway.pid", cleanup_stale=False) != pid:
            continue
        started = _process_start_wall(pid)
        if started is None:
            return None
        ceiling = started + RECENT_ROOT_BOOT_BUDGET_S
        return ceiling if ceiling > time.time() else None
    return None


class StartRunway:
    """The ensure loop's deadline: ``timeout`` (hard), or the default base deadline that
    :meth:`extend` pushes forward while the start's owner keeps progressing."""

    def __init__(self, timeout: float | None, default: float):
        self._adaptive = timeout is None
        timeout = default if timeout is None else timeout
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        now = time.monotonic()
        self.deadline = now + timeout
        self._cap = now + max(timeout, MAX_ADAPTIVE_TIMEOUT)
        # (owner pid, when, cpu, boot-ceiling) at window start; the ceiling is the wall-clock
        # instant a freshly-booting awaited root's budget ends, else None.
        self._window: tuple[int, float, float, float | None] | None = None
        self._sampled = 0.0

    def _ceiling(self, now: float) -> float:
        """How far a progressing iteration may push the deadline: the adaptive cap, or further if
        the sampled owner is a root still inside its boot budget. Never moves the deadline back:
        the floor keeps a budget that just expired from shortening the wait already granted."""
        ceiling = self._window[3] if self._window is not None else None
        if ceiling is None:
            return self._cap
        return max(self._cap, self.deadline, now + max(0.0, ceiling - time.time()))

    def extend(self, homes, child, roots=()) -> float:
        """The deadline after one pending iteration; never earlier than before, never past the cap.
        Nothing to wait on yet (no ``homes``, no ``child``) is not a sample: it must not spend the
        throttle that the start's first window needs. A due deadline is never throttled: it gets the
        verdict sample whatever the last one's age. ``roots`` names the awaited homes that are
        multiplexers rather than this profile's own: their fresh boot raises the cap
        (:func:`_recent_root_boot_ceiling`)."""
        now = time.monotonic()
        throttled = now - self._sampled < _SAMPLE_EVERY_S and now < self.deadline
        if not self._adaptive or (not homes and child is None) or throttled:
            return self.deadline
        self._sampled = now
        pid = _starting_owner_pid(homes, child)
        cpu = _cpu_seconds(pid) if pid is not None else None
        if pid is None or cpu is None or self._window is None or self._window[0] != pid:
            # No reading, or a new owner: open a fresh window (and a fresh boot verdict) and claim
            # nothing yet. A root that restarted mid-wait re-pays its boot budget.
            ceiling = (_recent_root_boot_ceiling(pid, roots)
                       if pid is not None and cpu is not None else None)
            self._window = (pid, now, cpu, ceiling) if pid is not None and cpu is not None else None
        elif now - self._window[1] >= PROGRESS_WINDOW_S:
            if cpu - self._window[2] >= _MIN_CPU_PER_WINDOW_S:
                self.deadline = min(self._ceiling(now), max(self.deadline, now + _LEAD_S))
            self._window = (pid, now, cpu, self._window[3])
        return self.deadline
