"""Read-only memory-pressure probes that must be safe before dependencies exist.

Incident t_0deb97a1 (Dec 6 2026, four-hour outage): leftover processes from a dying
generation kept the gateway's own cgroup above ``memory.high``, so everything that
booted inside that cgroup — the ExecStopPost reaper's imports, the update tail, the
minutes-long product build — stalled on page reclaim and blew past the unit's
timeouts, four restarts in a row. These probes answer, at launch time and with
stdlib file reads only, the question launch-side code cannot ask a loaded runtime:
"is memory so tight that heavy work must wait?"

Every probe degrades to "no opinion" (``None``) on any read error: a probe that
cannot see must neither stop a boot nor pretend to have checked. Callers only ever
DEFER optional work on a positive answer, which is what makes fail-open safe here.
"""
from __future__ import annotations

from pathlib import Path

__all__ = [
    "heavy_build_deferral_reason",
    "host_memory_critical",
    "memory_psi_some_avg10",
    "own_cgroup_dir",
    "own_cgroup_over_memory_high",
]

# Host tiers twin gateway/memory_status.py's ``critical`` tier: under these numbers
# the next big allocator is the one the kernel kills. Local literals because this
# module must stay importable before site-packages exist (the venv_sync budget).
_HOST_CRITICAL_AVAILABLE_KIB = 64 * 1024
_HOST_CRITICAL_AVAILABLE_FRACTION = 0.05
# PSI ``some avg10``: percent of the last 10s window in which at least one task
# was stalled on memory. At this level a minutes-long build is how the incident
# died — every page the build touches waits behind everyone else's reclaim.
_PSI_SOME_AVG10_MIN = 50.0


def _read_int(path: Path) -> int | None:
    try:
        value = int(path.read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):  # `max`, a hole in the mount, a race with unmount
        return None
    return value if value >= 0 else None


def own_cgroup_dir(mount_root: str = "/sys/fs/cgroup", proc_cgroup: str = "/proc/self/cgroup") -> Path | None:
    """This process's cgroup directory, or None (unreadable, or root with no boundary).

    Unified-hierarchy (``0::``) layout first; a legacy ``memory`` controller line maps
    onto the v1 mount. A twin of the ``0::`` parse in ``gateway.cgroup_cleanup`` — this
    module cannot import that package because ``hermes_bootstrap`` runs it before the
    gateway's dependencies exist.
    """
    try:
        # surrogateescape: a cgroup path holds filesystem bytes, which need not be UTF-8.
        text = Path(proc_cgroup).read_text(encoding="utf-8-sig", errors="surrogateescape")
    except OSError:
        return None
    for line in text.splitlines():
        controller, _, path = line.partition("::")
        if not path or path == "/":
            continue
        if controller == "0":
            return Path(mount_root) / path.lstrip("/")
        if path == "/memory":
            return Path(f"{mount_root}/memory{path}")
    return None


def own_cgroup_over_memory_high(
    cgroup_dir: Path | str | None = None,
    *,
    mount_root: str = "/sys/fs/cgroup",
    proc_cgroup: str = "/proc/self/cgroup",
) -> tuple[int, int] | None:
    """``(memory.current, memory.high)`` when this cgroup is ABOVE its throttle point.

    This is the incident's shape: the host has room, but the unit's leftovers push
    ``memory.current`` past ``memory.high`` and the kernel reclaims on every page any
    new process touches. ``None`` when there is no opinion — no cgroup boundary,
    ``memory.high=max`` (uncapped), or either file unreadable. ``cgroup_dir`` names a
    specific directory (tests, a unit known by path); by default this process's own.
    """
    directory = None if cgroup_dir is None else Path(cgroup_dir)
    if directory is None:
        directory = own_cgroup_dir(mount_root=mount_root, proc_cgroup=proc_cgroup)
    if directory is None:
        return None
    current = _read_int(directory / "memory.current")
    high = _read_int(directory / "memory.high")
    if current is None or high is None or high <= 0:
        return None
    return (current, high) if current > high else None


def host_memory_critical(proc_meminfo: Path | str = "/proc/meminfo") -> str | None:
    """A one-line reason when host MemAvailable sits in the critical tier; else None."""
    total: int | None = None
    available: int | None = None
    try:
        lines = Path(proc_meminfo).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    for line in lines:
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields and key in ("MemTotal", "MemAvailable"):
            try:
                value = int(fields[0])
            except ValueError:
                continue
            if key == "MemTotal":
                total = value
            else:
                available = value
    if available is None:
        return None
    fraction = available / total if total else None
    if available < _HOST_CRITICAL_AVAILABLE_KIB or (fraction is not None and fraction < _HOST_CRITICAL_AVAILABLE_FRACTION):
        return f"host MemAvailable={available // 1024} MiB is critical"
    return None


def memory_psi_some_avg10(proc_psi: Path | str = "/proc/pressure/memory") -> float | None:
    """PSI memory ``some avg10`` (percent), or None (PSI disabled/unreadable)."""
    try:
        lines = Path(proc_psi).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if not fields or fields[0] != "some":
            continue
        for token in fields[1:]:
            if token.startswith("avg10="):
                try:
                    return float(token[len("avg10="):])
                except ValueError:
                    return None
    return None


def heavy_build_deferral_reason(
    *,
    mount_root: str = "/sys/fs/cgroup",
    proc_cgroup: str = "/proc/self/cgroup",
    proc_meminfo: str = "/proc/meminfo",
    proc_psi: str = "/proc/pressure/memory",
) -> str | None:
    """Why a minutes-long build must not start now, or None to proceed.

    Positive on ANY of: this cgroup above ``memory.high`` (the incident's shape);
    host MemAvailable in the critical tier; host memory PSI ``some avg10`` severe.
    Reads are a handful of small procfs/sysfs files — microseconds even while the
    page cache is being reclaimed — so asking is never the thing that stalls.
    """
    over = own_cgroup_over_memory_high(mount_root=mount_root, proc_cgroup=proc_cgroup)
    if over is not None:
        current, high = over
        return (f"cgroup memory.current={current // (1 << 20)} MiB is above "
                f"memory.high={high // (1 << 20)} MiB")
    critical = host_memory_critical(proc_meminfo)
    if critical is not None:
        return critical
    psi = memory_psi_some_avg10(proc_psi)
    if psi is not None and psi >= _PSI_SOME_AVG10_MIN:
        return f"memory PSI some avg10={psi:.1f} >= {_PSI_SOME_AVG10_MIN:.0f}"
    return None
