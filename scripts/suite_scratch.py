"""Suite scratch-root selection and garbage collection (t_766f760e).

One place answers "where do suite temp trees live and when do leftovers die", shared by
``scripts/run_tests_parallel.py`` (per-attempt ``r-*`` roots) and ``tests/conftest.py``
(the routed basetemp of every bare-``pytest`` session, ``b-*``; t_5059d17d moved bare
runs off pytest's keep-last-3 lane, whose pruning a killed run skips and whose
installer/e2e sessions hold ~5 GiB each). Both writers emit GB-class bursts and delete
them at teardown; forcing that churn onto the root disk produced multi-GB free-space
swings that landed ``hermes-vm`` in ``ENOSPC`` (crash-park storms: parent card
t_88e9a1ca, 2-second churn log), and mid-run kills left ``r-``/``b-`` trees behind
permanently.

Selection, in order:

* ``HERMES_TEST_SCRATCH_ROOT`` — explicit host operator override; created if missing.
* the system temp dir when it is **tmpfs and the host can afford it** — a full-suite run
  peaks around 2-3 GB of scratch, and a host with RAM to absorb that keeps its root disk
  flat where the churn previously swung it by gigabytes;
* the disk-era root (``$DISK_TEMP_ROOT/hermes-pytest-<uid>``, i.e. ``/var/tmp``) with a
  free-space floor — refused at launch, never discovered mid-suite as ENOSPC;
* an escape beside the platform-native Hermes home when system temp sits *inside* it
  (the relocated-basetemp rule: basetemp must never resolve inside the live install).

The historical "``/var/tmp`` because it is never tmpfs" rule (conftest, #111101 era)
inverted: it was a durability argument written before the crash storms, and durability
does not matter for scratch that every code path deletes at teardown. ``HERMES_TEST_SCRATCH_POLICY``
(``auto`` | ``tmpfs`` | ``disk``) pins the arm for CI lanes and incident reproduction.

GC is prefix-scoped: this lane owns ``r-*`` and ``b-*`` and will not touch a foreign
directory in a shared root, at any age bound. The per-attempt bound is computed by the
runner from its own worst-case attempt duration so the sweep can never race a live run.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import hermes_constants_scratch as _scratch

#: Explicit root override; pins the scratch root verbatim (host operators, CI lanes,
#: and the tests that must not touch the real shared roots).
ROOT_ENV = "HERMES_TEST_SCRATCH_ROOT"
#: ``auto`` (default) | ``tmpfs`` | ``disk`` — pins the selection arm; ``tmpfs`` on a
#: host that cannot afford it is a launch error, not a silent fallback.
POLICY_ENV = "HERMES_TEST_SCRATCH_POLICY"
#: Disk-backed free-space floor in MB (default 1024). Applies only to disk-backed roots:
#: tmpfs is bounded by RAM, which ``tmpfs_scratch_ok`` already vets.
MIN_FREE_ENV = "HERMES_TEST_SCRATCH_MIN_FREE_MB"
DEFAULT_MIN_FREE_MB = 1024

#: The disk-era root. Named by the env var the pre-FHS122 world used for it; read once
#: so tests can aim it somewhere harmless.
DISK_TEMP_ROOT = "/var/tmp"
#: Per-attempt roots (the runner) and routed session basetemps (conftest) — the prefixes this
#: lane owns. A GC pass never sees any other name.
RUN_PREFIXES = ("r-",)
SESSION_PREFIXES = ("b-",)
#: Shared root name prefix. The uid suffix keeps a root-owned root (container or
#: system-service run) from EPERM-blocking every later non-root user in a world-writable
#: sticky dir. The pre-per-uid legacy name (no suffix) stays swept for migration.
ROOT_PREFIX = "hermes-pytest"

#: Proc files, overridable so harnesses can fake the host. The runner launches scratch
#: selection in a subprocess where monkeypatch cannot reach — the env is the seam.
MOUNTS_FILE_ENV = "HERMES_TEST_SCRATCH_MOUNTS_FILE"
MEMINFO_FILE_ENV = "HERMES_TEST_SCRATCH_MEMINFO_FILE"
MOUNTS_FILE = os.environ.get(MOUNTS_FILE_ENV) or "/proc/mounts"
MEMINFO_FILE = os.environ.get(MEMINFO_FILE_ENV) or "/proc/meminfo"

#: A minimum-viability gate for the tmpfs arm, not a reservation: RAM this free does
#: not absorb a wave of installer/e2e sessions (~5 GiB of sandbox each, t_5059d17d),
#: so hosts that run that family in parallel pin the disk arm via HERMES_TEST_SCRATCH_POLICY.
_TMPFS_MEM_FLOOR_BYTES = 1 * 1024**3


def root_name() -> str:
    """The per-user shared root name (``hermes-pytest-<uid>`` on POSIX)."""
    return f"{ROOT_PREFIX}-{os.getuid()}" if hasattr(os, "getuid") else ROOT_PREFIX


def _mount_entry(path: Path) -> tuple[str, str] | None:
    """``(fstype, options)`` of the mount that *path* lives on (longest mount point wins),
    or None. Octal-escaped mount-table names (``\\040`` for space) are decoded first."""
    best_len = -1
    best: tuple[str, str] | None = None
    target = str(path)
    try:
        with open(MOUNTS_FILE, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 4:
                    continue
                mount = parts[1].encode("utf-8").decode("unicode_escape")
                if mount.endswith("/") and mount != "/":
                    mount = mount[:-1]
                on_it = target == mount or mount == "/" or target.startswith(mount + "/")
                if on_it and len(mount) > best_len:
                    best_len, best = len(mount), (parts[2], parts[3])
    except OSError:
        return None
    return best


def _mem_available_bytes() -> int | None:
    try:
        with open(MEMINFO_FILE, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024  # kB
    except (OSError, ValueError):
        return None
    return None


def tmpfs_scratch_ok(path: Path | None = None) -> bool:
    """True when *path* (default: the system temp dir) sits on a tmpfs the host can afford.

    Fail-closed: an unreadable mount table or meminfo (a container hiding procfs) keeps
    scratch on disk — the tmpfs arm is a root-disk *optimisation*, never worth becoming
    an OOM vector. ``noexec`` mounts reject too (spawned helpers must be able to exec).
    """
    if path is None:
        path = Path(tempfile.gettempdir())
    entry = _mount_entry(path)
    if entry is None or entry[0] != "tmpfs":
        return False
    if "noexec" in entry[1].split(","):
        return False
    avail = _mem_available_bytes()
    return avail is not None and avail >= _TMPFS_MEM_FLOOR_BYTES


def _free_bytes(path: Path) -> int | None:
    probe = path if path.is_dir() else path.parent
    try:
        st = os.statvfs(probe)
    except OSError:
        return None
    return st.f_frsize * st.f_bavail


def _is_tmpfs_path(path: Path) -> bool:
    entry = _mount_entry(path)
    return entry is not None and entry[0] == "tmpfs"


def scratch_free_guard_error(root: Path) -> str | None:
    """None when launching against ``root`` is sane; an explanatory refusal otherwise.

    tmpfs-backed roots are exempt (RAM-vetted by ``tmpfs_scratch_ok``); disk-backed
    roots must have ``MIN_FREE_ENV`` MB free. A host already in the crash band must not
    start a multi-GB create/delete storm on top of it — refuse at launch instead.
    """
    if _is_tmpfs_path(root):
        return None
    min_mb = os.environ.get(MIN_FREE_ENV, "").strip() or str(DEFAULT_MIN_FREE_MB)
    try:
        floor_bytes = int(min_mb) * 1024 * 1024
    except ValueError as exc:
        raise RuntimeError(f"{MIN_FREE_ENV}={min_mb!r} is not a number of MB") from exc
    free = _free_bytes(root)
    if free is None:
        return None  # cannot measure (root vanished under us); let normal I/O errors speak
    if free < floor_bytes:
        return (f"{root} has {free // 1024 // 1024} MB free, below the "
                f"{MIN_FREE_ENV}={floor_bytes // 1024 // 1024} MB floor for disk-backed "
                "suite scratch")
    return None


def _outside_home(sysroot: Path) -> Path:
    """A fallback root for when even the system temp sits inside the native Hermes home.

    The basetemp rule (#111101): scratch must never resolve inside the live install.
    Land beside the home instead (the pre-existing escape arm, kept for Windows-style
    hosts whose temp lives under the profile)."""
    try:
        native = hermes_constants_platform_home()
    except (ImportError, OSError, ValueError):
        native = None
    if native is not None:
        try:
            if sysroot.resolve().is_relative_to(native.resolve()):
                return native.parent
        except OSError:
            pass
    return sysroot


def hermes_constants_platform_home() -> Path:
    # Late import: the suite runs before/after all sorts of hermes_constants patching.
    import hermes_constants
    return hermes_constants._get_platform_default_hermes_home()


def scratch_root() -> Path:
    """The shared suite scratch root, created. See the module docstring for the arms."""
    override = os.environ.get(ROOT_ENV, "").strip()
    if override:
        root = Path(override)
        root.mkdir(parents=True, exist_ok=True)
        err = scratch_free_guard_error(root)
        if err:
            try:
                root.rmdir()
            except OSError:
                pass
            raise RuntimeError(f"refusing to run the suite: {err}") from None
        return root

    policy = os.environ.get(POLICY_ENV, "auto").strip().lower() or "auto"
    if policy not in ("auto", "tmpfs", "disk"):
        raise RuntimeError(f"{POLICY_ENV}={policy!r} is not one of auto/tmpfs/disk")

    sysroot = Path(tempfile.gettempdir())
    if policy != "disk" and tmpfs_scratch_ok():
        chosen = sysroot
    elif policy == "tmpfs":
        raise RuntimeError(
            f"{POLICY_ENV}=tmpfs but this host's temp ({sysroot}) is not a roomy "
            "tmpfs — refusing rather than churn the root disk")
    elif os.path.isdir(DISK_TEMP_ROOT):
        chosen = Path(DISK_TEMP_ROOT)
    else:
        chosen = _outside_home(sysroot)

    root = chosen / root_name()
    root.mkdir(parents=True, exist_ok=True)
    err = scratch_free_guard_error(root)
    if err:
        try:
            root.rmdir()
        except OSError:
            pass
        raise RuntimeError(f"refusing to run the suite: {err}") from None
    return root


def gc_suite_scratch(
    roots: list[Path] | list[str],
    run_idle_hours: float,
    *,
    idle_session_hours: float = 24.0,
) -> int:
    """Sweep dead suite scratch from ``roots`` (and the legacy disk root); return removals.

    ``run_idle_hours`` reaps per-attempt ``r-*`` trees and must exceed the runner's
    worst-case live attempt (it is computed from the file timeout for exactly that).
    ``b-*`` routed session basetemps belong to the session bound instead, so a long suite
    with short attempts never loses its live basetemp. Only this lane's prefixes are
    ever visible; foreign neighbours in a shared root are untouched at any age.
    """
    removed = 0
    targets = [Path(r) for r in roots]
    legacy = Path(DISK_TEMP_ROOT) / ROOT_PREFIX  # pre-per-uid root, migrated at run bound
    if legacy.is_dir() and legacy not in targets:
        targets.append(legacy)
    for root in targets:
        if not root.is_dir():
            continue
        is_legacy = root.name == ROOT_PREFIX
        prefixes = (RUN_PREFIXES + SESSION_PREFIXES) if is_legacy else RUN_PREFIXES
        removed += _scratch.prune_idle_entries(
            root, run_idle_hours, frozenset(), only_prefixes=frozenset(prefixes))
        if not is_legacy:
            removed += _scratch.prune_idle_entries(
                root, idle_session_hours, frozenset(), only_prefixes=frozenset(SESSION_PREFIXES))
    return removed


def remove_empty_roots(roots: list[Path] | list[str]) -> int:
    """Delete scratch roots a run left completely empty (the zero-residue tidy); a root
    with any content — live or leaked — stays exactly as it is."""
    removed = 0
    for r in roots:
        p = Path(r)
        try:
            p.rmdir()  # fails on any content or absence: exactly the contract we want
            removed += 1
        except OSError:
            pass
    return removed
