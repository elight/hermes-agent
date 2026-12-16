"""Idle-scope reaper for leaked ``hermes-worker-*`` transient scopes (t_7ecb3de3).

Every scoped worker spawn (cron exec, Kanban run, and since this card the warm pool
and the session cold path) runs inside ``systemd-run --user --scope ... --collect``.
``--collect`` removes the unit when the SCOPE empties — but a detached daemon the
worker spawned (measured: ``op daemon``, the 1Password cache RPC daemon) is reparented
to the user manager and stays a scope MEMBER, holding the unit alive forever. One such
scope sat 4.9 days around a dead cron execution (t_5c933c22 receipt: unit
``hermes-worker-cron-8a424ba4c735-exec-a71ef7883860…scope``, member pid 9248 with
ppid = ``systemd --user``). A leaking daemon re-arms for every worker that runs ``op``,
a browser, or any tool that detaches, so the leak class is permanent unless reaped.

The reaper runs in the gateway (the one process that can see every owning store:
``cron/executions.db``, every board's ``task_runs``, and the in-process warm/session
registries) and sweeps on a timer. A unit is a reap candidate only when its owning
worker is provably terminal:

* ``cron-<job>-exec-<exec>`` — the executions row says terminal. An ABSENT row is no
  verdict: the prune-only-evicts-terminal doctrine held until it didn't — the
  t_7ecb3de3 dry-run observed a live cron worker whose execution row existed in no
  store. Absence condemns only through the orphan age floor below.
* ``kanban-<task>-run-<run>`` — some board has the run with ``outcome`` set. A run
  found with no outcome, or an unreadable board, is NOT terminal (fail open: never
  kill a running card); a run found nowhere falls to the orphan age floor too.
* ``session-g<pid>-…`` — units minted by a gateway generation (warm spares, cold
  session workers). The current gateway consults its live registry; units belonging
  to a DEAD gateway pid are leftovers of a crashed generation. A live foreign pid
  (a second gateway, e.g. a disposable serve on the same user) is never touched.
* anything else, and any ABSENT-row case above — candidates only when EVERY member
  process is older than ``process.scope_reaper_orphan_max_age_seconds``: one clock,
  sized above any real job's runtime (card acceptance: no scope older than the max
  job runtime survives at idle). The measured 4.9-day ``op daemon`` leak — pruned
  row, member age 4.9 days — clears the floor by a mile.

Every candidate must ALSO survive the grace window (observed stale on sweeps
spanning at least ``grace_seconds``) before ``systemctl --user stop`` runs, and stops
are rate-limited per sweep so a misclassified fleet cannot become a kill convoy (the
2026-12-09 scope-launch-convoy shape, inverted). The stop is logged with the member
cmdline snapshot FIRST, so a wrong call is auditable from the journal.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# The unit-name mint lives in tools.process_registry._build_systemd_scope_argv (mirrored
# by tools.process_registry_cgroup.scope_unit_name); this module only ever matches
# against it (list filter) or parses it (shape dispatch), never mints.
_UNIT_PREFIX = "hermes-worker-"
_LIVE_STATUSES = ("claimed", "running")  # cron/executions.py non-terminal statuses

_DEFAULTS = {
    "scope_reaper_enabled": True,
    "scope_reaper_sweep_seconds": 60.0,
    "scope_reaper_grace_seconds": 900.0,
    "scope_reaper_orphan_max_age_seconds": 86400.0,
    "scope_reaper_max_stops_per_sweep": 5,
}
# Sighting ledger bound: legitimate stale sightings at once are single digits; the
# cap only stops a pathological unit-name churn from growing memory.
_MAX_SIGHTINGS = 512

_OWNED: dict[str, Callable[[], bool]] = {}
_OWNED_LOCK = threading.Lock()
_STALE: dict[str, float] = {}  # unit -> monotonic first sighting as a reap candidate
_thread: Optional[threading.Thread] = None


def register_owned_scope(unit: str, alive: Callable[[], bool]) -> None:
    """Claim ``unit`` for this gateway generation: the reaper never stops it while
    ``alive()`` is true, and entries for units that no longer exist are pruned by the
    sweep, so registrants need not unregister. ``alive`` is e.g. ``process.poll``-based.
    """
    with _OWNED_LOCK:
        _OWNED[unit] = alive


def _setting(name: str):
    """One ``process.*`` knob with the module default as fallback (same doctrine as
    ``process.worker_cpu_weight``: runtime knob, no DEFAULT_CONFIG entry)."""
    try:
        from hermes_cli.config import cfg_get, read_raw_config

        value = cfg_get(read_raw_config(), "process", name)
        if value is not None:
            return value
    except Exception as exc:  # health: allow BLE001 -- broken config files must never crash the sweep; every knob has a safe module default
        logger.debug("scope reaper: config read failed for %s: %s", name, exc)
    return _DEFAULTS[name]


def _pid_alive(pid: int) -> bool:
    from gateway.status import _pid_exists

    return _pid_exists(pid)


def _list_scopes() -> set[str]:
    """Live ``hermes-worker-*`` scope units, per the user manager. Empty set when
    systemctl itself is unhappy (the next sweep retries; never raise into the thread)."""
    from tools.process_registry import systemd_user_bus_env

    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-units", "--type=scope", "--all",
             "--no-legend", "--plain", f"{_UNIT_PREFIX}*"],
            capture_output=True, timeout=15, env=systemd_user_bus_env(),
            check=False,  # house-standard: every systemctl call is checked=False and verdict-parsed below (HX006: timeout above)
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("scope reaper: list-units failed: %s", exc)
        return set()
    if result.returncode != 0:
        return set()
    units = set()
    for line in (result.stdout or b"").decode("utf-8", "replace").splitlines():
        first = line.strip().split(" ", 1)[0] if line.strip() else ""
        if first.startswith(_UNIT_PREFIX) and first.endswith(".scope"):
            units.add(first)
    return units


def _stop_unit(unit: str, members: list[str]) -> bool:
    logger.warning("scope reaper: stopping stale scope %s (holding %s)", unit,
                   ", ".join(members) if members else "no members")
    from tools.process_registry import systemd_user_bus_env

    try:
        result = subprocess.run(
            ["systemctl", "--user", "stop", unit],
            capture_output=True, timeout=60, env=systemd_user_bus_env(),
            check=False,  # house-standard: systemctl stop is checked=False; success is decided by returncode below (HX006: timeout above)
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("scope reaper: stop %s errored: %s", unit, exc)
        return False
    if result.returncode != 0:
        logger.warning("scope reaper: stop %s failed (rc=%s): %s", unit, result.returncode,
                       (result.stderr or b"").decode("utf-8", "replace").strip())
        return False
    return True


# ---- ownership oracles ---------------------------------------------------------------

def _cron_is_terminal(unit: str) -> Optional[bool]:
    """cron-<job>-exec-<exec_id>.scope -> terminal verdict; None when the shape lies.

    Absent row is NO VERDICT, not terminal: the doctrine that prune only evicts terminal
    rows held once, but a live worker with no row was observed on this host during
    t_7ecb3de3 (a cron scope whose member was mid-fire with no executions row in ANY
    store). Absence condemns only through the age floor in ``_classify`` — which is what
    still condemns the measured 4.9-day pruned-row ``op daemon`` leak.
    """
    suffix = unit[len(_UNIT_PREFIX):-len(".scope")]
    body = suffix[len("cron-"):] if suffix.startswith("cron-") else ""
    _, sep, exec_id = body.rpartition("-exec-")
    if not body or not sep or not exec_id:
        return None
    try:
        from cron.executions import get_execution

        row = get_execution(exec_id)
    except Exception as exc:  # health: allow BLE001 -- a busy/corrupt executions store reads as "no verdict", never as permission to kill
        logger.debug("scope reaper: cron execution lookup failed for %s: %s", unit, exc)
        return None
    if row is None:
        return None  # absent: age floor decides in _classify
    return row.get("status") not in _LIVE_STATUSES


def _kanban_is_terminal(unit: str) -> Optional[bool]:
    """kanban-<task_id>-run-<run_id>.scope -> terminal verdict across every board.

    Terminal = the run row carries an ``outcome`` (completed/crashed/blocked/…).
    Not found on any READABLE board or an unreadable board: None (no verdict), because
    unlike cron rows Kanban run rows are never pruned, so absence is ambiguity — not
    evidence of death.
    """
    suffix = unit[len(_UNIT_PREFIX):-len(".scope")]
    task_part, sep, run_part = suffix[len("kanban-"):].rpartition("-run-")
    if not sep or not task_part or not run_part.isdigit():
        return None
    try:
        from hermes_cli.kanban_db import boards_root

        roots = sorted(p for p in boards_root().iterdir() if p.is_dir() and p.name != "_archived")
    except Exception as exc:  # health: allow BLE001 -- an unlistable boards root is "no verdict", not a licence to kill
        logger.debug("scope reaper: boards root unreadable: %s", exc)
        return None
    for board_dir in roots:
        db = board_dir / "kanban.db"
        if not db.is_file():
            continue
        try:
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT outcome FROM task_runs WHERE task_id=? AND id=?",
                    (task_part, int(run_part))).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            continue  # unreadable board: contributes no verdict
        if row is not None:
            return row[0] is not None
    # Absent everywhere (or every board unreadable): no verdict. Kanban run rows are
    # never pruned, so a live run's row exists — but absence can also mean the board
    # moved or is mid-repair, and unlike cron absence is NOT evidence of death.
    return None


def _session_state(unit: str) -> Optional[str]:
    """session-g<pid>-… -> 'mine' (this generation, registry consulted by the caller
    path), 'dead-owner' (minted by a gateway pid that is gone), 'foreign-live'
    (another live gateway owns it), or None when the shape lies."""
    suffix = unit[len(_UNIT_PREFIX):-len(".scope")]
    match = re.match(r"^session-g(\d+)-", suffix)
    if match is None:
        return None
    pid = int(match.group(1))
    if pid == os.getpid():
        return "mine"
    return "dead-owner" if not _pid_alive(pid) else "foreign-live"


def _member_pids(unit: str) -> list[int]:
    """Every pid inside the scope's cgroup (subgroups included; bounded traversal)."""
    from tools.process_registry_cgroup import scope_cgroup_dir

    directory = scope_cgroup_dir(unit)
    if directory is None:
        return []
    pids: list[int] = []
    stack, dirs_left = [directory], 32
    while stack and dirs_left:
        current = stack.pop()
        dirs_left -= 1
        try:
            pids.extend(int(line) for line in
                        (current / "cgroup.procs").read_text(encoding="utf-8-sig").split()
                        if line.strip())
        except (OSError, ValueError):
            pass  # a unit unloading mid-walk: read what we can, the sweep re-lists next tick
        try:
            stack.extend(entry for entry in current.iterdir() if entry.is_dir())
        except OSError:
            pass
    return sorted(set(pids))


def _member_snapshot(pids: list[int], limit: int = 6) -> list[str]:
    """Short 'pid: argv0 argv1…' evidence lines for the reap log."""
    out = []
    for pid in pids[:limit]:
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace").strip()
        except OSError:
            cmd = "(gone)"
        out.append(f"{pid}: {cmd[:90] or '(kernel)'}")
    if len(pids) > limit:
        out.append(f"… +{len(pids) - limit} more")
    return out


def _oldest_member_age(pids: list[int]) -> Optional[float]:
    """Seconds since the OLDEST member process started (max over members), or None
    when no member's start time is readable. ``/proc`` starttime is clock ticks since
    boot; ``/proc/stat btime`` anchors boot to the epoch."""
    if not pids:
        return None
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            btime = next(int(line.split()[1]) for line in fh if line.startswith("btime "))
        hz = os.sysconf("SC_CLK_TCK")
        uptime = time.time() - btime
    except (OSError, ValueError, StopIteration):
        return None
    oldest = None
    for pid in pids:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            starttime = int(stat.rsplit(") ", 1)[1].split()[19]) / hz
        except (OSError, ValueError, IndexError):
            continue
        age = uptime - starttime
        oldest = age if oldest is None else max(oldest, age)
    return oldest


# ---- the sweep -----------------------------------------------------------------------

def _classify(unit: str) -> bool:
    """True when ``unit``'s owning worker is terminal (a reap candidate).

    Store verdicts are binary; ABSENT evidence (no cron row, no kanban row, unknown
    unit shape) condemns only past the ORPHAN AGE FLOOR — one clock, sized above any
    real job's runtime (card acceptance: no scope older than the max job runtime may
    survive at idle), while young-but-rowless live workers stay below it. The measured
    4.9-day pruned-row leak sits far above the floor, so the card's headline reap
    still lands.
    """
    with _OWNED_LOCK:
        alive = _OWNED.get(unit)
    if alive is not None:
        try:
            return not alive()
        except Exception:  # health: allow BLE001 -- a broken liveness probe must not mark a possibly-live worker terminal
            return False
    verdict: Optional[bool] = None
    if unit.startswith(_UNIT_PREFIX + "cron-"):
        verdict = _cron_is_terminal(unit)
        if verdict is not None:
            return verdict
    elif unit.startswith(_UNIT_PREFIX + "kanban-"):
        verdict = _kanban_is_terminal(unit)
        if verdict is not None:
            return verdict
    else:
        state = _session_state(unit)
        if state == "dead-owner":
            return True
        if state in ("mine", "foreign-live"):
            # 'mine' but unregistered: minted by this generation before registration lands
            # (sub-millisecond window) or by a code path that forgot to register — never
            # kill on our own generation's behalf without a registry verdict.
            return False
        # Unknown shape: the age floor is the only evidence available.
    # No store verdict (absent rows / unknown shape): only age can condemn.
    pids = _member_pids(unit)
    if not pids:
        return False  # an empty live scope self-collects; nothing for us to do
    age = _oldest_member_age(pids)
    return age is not None and age > float(_setting("scope_reaper_orphan_max_age_seconds"))


def sweep_once(now: Optional[float] = None) -> int:
    """One sweep: re-prune sightings, advance stale sightings, stop what has aged past
    the grace window. Returns the number of scopes stopped (also the test seam)."""
    now = time.monotonic() if now is None else now
    units = _list_scopes()
    for unit in list(_STALE):
        if unit not in units:
            _STALE.pop(unit, None)
    with _OWNED_LOCK:
        for unit in list(_OWNED):
            if unit not in units:
                _OWNED.pop(unit, None)  # gone with its worker: --collect already won
    stopped = 0
    budget = max(0, int(_setting("scope_reaper_max_stops_per_sweep")))
    for unit in sorted(units):
        if not _classify(unit):
            _STALE.pop(unit, None)
            continue
        first = _STALE.get(unit)
        if first is None:
            if len(_STALE) < _MAX_SIGHTINGS:
                _STALE[unit] = now
            continue
        if now - first < float(_setting("scope_reaper_grace_seconds")) or stopped >= budget:
            continue
        if _stop_unit(unit, _member_snapshot(_member_pids(unit))):
            stopped += 1
            _STALE.pop(unit, None)
        # Failed stop: the sighting STAYS (already past its grace), so the next sweep
        # retries at the sweep interval. Restarting the grace per failed attempt would
        # let a wedged unit survive forever under a single flaky `systemctl stop`.
    return stopped


def _loop() -> None:
    first = True
    while True:
        # One quiet interval before the first stop: a booting gateway's sweeps must not
        # compete with boot, and cron reconciliation of interrupted executions gets a
        # tick to land before their scopes read terminal.
        time.sleep(float(_setting("scope_reaper_sweep_seconds")))
        try:
            if first:
                first = False
                logger.info("scope reaper: watching %d hermes-worker scope(s)", len(_list_scopes()))
            sweep_once()
        except Exception as exc:  # health: allow BLE001 -- a sweep that dies must never take the daemon thread (and thus all future sweeps) with it
            logger.warning("scope reaper: sweep failed: %s", exc)


def start_scope_reaper() -> None:
    """Start the sweep thread (idempotent). No-ops off Linux, without
    ``systemd-run --user``, or when ``process.scope_reaper_enabled`` is false — the
    same probe every scoped spawn uses, so the reaper exists exactly where scopes do."""
    global _thread
    if _thread is not None or not _setting("scope_reaper_enabled"):
        return
    import platform

    if platform.system() != "Linux":
        return
    from tools.process_registry import _systemd_run_user_scope_available

    if not _systemd_run_user_scope_available():
        return
    from agent.memory_provider import spawn_context_thread
    _thread = spawn_context_thread(_loop, name="worker-scope-reaper", daemon=True)
    _thread.start()
