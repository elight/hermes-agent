"""Kanban run ownership for background jobs (#41225 boundary, incident t_055dd556 step 3).

Jobs started with ``persist_on_release`` deliberately outlive their agent turn —
the legitimate case is a dev server (#41225). The defect this closes: nothing
tied such a job to the *kanban run* that spawned it, so when a worker run
crashed mid-sweep its jobs kept burning the gateway's cgroup unowned for hours.

The classification rule (kept here because every layer consults it):

  A job is RUN-OWNED iff the spawning process held a granted kanban admission
  — ``HERMES_KANBAN_TASK`` + ``HERMES_KANBAN_RUN_ID`` in the environment —
  stamped onto the session at registration (``stamp_run_ownership``) and
  persisted to the checkpoint. A partial identity (task without a numeric run
  id) proves nothing and stays unstamped. An unstamped job is exactly the
  intentionally-detached class #41225 protects, and no run-end path here ever
  touches it.

``persist_on_release`` keeps its verbatim meaning (turn-end release/abandon
sweeps still skip such jobs); what changes is that for a kanban run the RUN —
not the host process — owns the job, and the run ending (complete, block,
crash, reclaim, timeout) ends the job. Task-owned jobs also carry a lifetime
cap even while their run is current (``kanban_job_max_age_seconds``).

This module is the tools-side half: stamping, the finalising worker's own
sweep entry, the cap knob, and the shared kill path. The dispatcher-side
predicate over the board lives in ``hermes_cli/kanban_db_dispatch/run_jobs.py``.
Kept out of ``tools/process_registry.py``: that module is at its FILE_LINES cap.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: A run ends many ways; the grace window makes "ended" mean "settled" so a
#: still-finalising worker is never robbed of its own cleanup window.
#: Must stay below the dispatcher's TERMINAL_WORKER_REAP_GRACE_SECONDS (120s)
#: so the worker's fast path usually beats the board sweep by design.
KANBAN_JOB_REAP_GRACE_SECONDS = 90

#: The #29177 generic ceiling (session_reset.bg_process_max_age_hours) is 24h;
#: a task-owned job has a named owner, so the default ceiling is lower.
KANBAN_JOB_MAX_AGE_DEFAULT_SECONDS = 12 * 3600
#: Floor: a cap shorter than this is a misconfiguration; the runtime cap
#: legitimately floors at 3600s, and the sweep runs beside a 3600s-minimum job.
KANBAN_JOB_MAX_AGE_FLOOR_SECONDS = 3600

_KNOB = "kanban_job_max_age_seconds"


def stamp_run_ownership(session) -> None:
    """Stamp the granted kanban admission onto a session, once, never clobbering.

    Called from ``_track_started`` (every registration path, including crash
    re-adoption of a predecessor's survivors). A re-adopting later run must not
    steal a record the spawning run still owns — the first stamp wins.
    """
    if getattr(session, "kanban_run_id", 0) or getattr(session, "kanban_task_id", ""):
        return
    task = str(os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    board = str(os.environ.get("HERMES_KANBAN_BOARD") or "").strip()
    raw_run = str(os.environ.get("HERMES_KANBAN_RUN_ID") or "").strip()
    try:
        run_id = int(raw_run)
    except ValueError:
        # A partial or garbage identity proves nothing about a run: never
        # guess a run id, leave the job in the detached class.
        return
    if task and run_id > 0:
        session.kanban_task_id = task
        session.kanban_run_id = run_id
        session.kanban_board = board


def kanban_job_max_age_seconds(task_max_runtime_seconds: Optional[int]) -> int:
    """Max lifetime of a task-owned background job, seconds (never ``None``).

    ``task.max_runtime_seconds`` wins when set; else the
    ``terminal.kanban_job_max_age_seconds`` knob (default 12h — deliberately
    below the generic #29177 24h); floor-clamped to 1h so a typo can't make
    the sweep eat live work. Env ``TERMINAL_KANBAN_JOB_MAX_AGE_SECONDS`` may
    tighten but never widen the result below the task cap.
    """
    cap = task_max_runtime_seconds
    if not (isinstance(cap, int) and cap > 0):
        cap = _knob_max_age()
    try:
        env_cap = int(os.environ.get("TERMINAL_KANBAN_JOB_MAX_AGE_SECONDS") or 0)
    except ValueError:
        env_cap = 0
    if 0 < env_cap < cap:
        cap = env_cap
    return max(cap, KANBAN_JOB_MAX_AGE_FLOOR_SECONDS)


def _knob_max_age() -> int:
    try:
        from hermes_cli.config import DEFAULT_CONFIG, cfg_get, read_raw_config  # health: allow PLC0415 -- config stack is gateway-heavy; the registry module stays import-light

        raw = read_raw_config()
        value = cfg_get(raw, "terminal", _KNOB)
        if value is None:
            value = DEFAULT_CONFIG.get("terminal", {}).get(_KNOB)
        if value is None:
            value = KANBAN_JOB_MAX_AGE_DEFAULT_SECONDS
        return int(value)
    except Exception:  # health: allow BLE001 -- config reads raise arbitrarily; every registry path must fall back, not crash
        return KANBAN_JOB_MAX_AGE_DEFAULT_SECONDS


def _unit_is_active(unit: str) -> bool:
    """Whether a transient user scope still exists (its kill counts)."""
    import subprocess  # health: allow PLC0415 -- probe-only; keeps the mixin module's import surface minimal

    from terminal_backends.process_registry import systemd_user_bus_env  # health: allow PLC0415 -- top-level is a cycle: process_registry composes this mixin

    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
            env=systemd_user_bus_env(), check=False,
        )
        return (result.stdout or b"").decode(errors="replace").strip() == "active"
    except Exception:  # health: allow BLE001 -- an unprobeable unit is treated as inactive, never killed blindly
        return False


def kill_run_job_record(entry: dict, *, kill_fn: Optional[Callable[[dict], Any]] = None) -> bool:
    """Kill one run-owned job from its checkpoint record. True if something died.

    Same primitives as the update force-stop sweep: PID-reuse-validated tree
    kill, plus the authoritative systemd scope stop (reaps double-forked
    descendants reparented inside the cgroup — #70716). Dead records and
    start-time mismatches are never signalled; an absent scope is not a kill
    (that keeps the sweep idempotent across dispatcher ticks).
    """
    if kill_fn is not None:
        kill_fn(entry)
        return True
    from terminal_backends.process_registry import ProcessRegistry, _stop_systemd_unit, process_registry  # health: allow PLC0415 -- cycle: ProcessRegistry composes this mixin at its top

    killed = False
    pid = entry.get("pid")
    raw_start = entry.get("host_start_time")
    start_time = raw_start if isinstance(raw_start, int) else None
    if isinstance(pid, int) and pid > 0:
        try:
            fate = process_registry._detached_host_fate(pid, start_time)
        except Exception:  # health: allow BLE001 -- fate probe must never escalate a kill on uncertainty
            fate = "unknown"
        if fate == "running":
            ProcessRegistry._terminate_host_pid(pid, start_time)
            killed = True
    unit = str(entry.get("systemd_unit") or "")
    if unit and _unit_is_active(unit):
        _stop_systemd_unit(unit)
        killed = True
    return killed


class ProcessRunJobsMixin:
    """Live-registry half of run-job ownership (mixed into ProcessRegistry).

    Stamping itself is an explicit ``stamp_run_ownership`` call at the top of
    ``ProcessRegistry._track_started`` — that method lives on the class, so a
    mixin override would never win the MRO; the call site is the honest seam.
    """

    def kill_run_jobs(self, *, task_id: str, run_id: int) -> list[str]:
        """Kill this live host's jobs stamped for ``task_id``/``run_id``. Returns session ids.

        The finalising worker's fast path: called before ``worker_result`` is
        booked so pipes and scopes free deterministically. Deliberately exact
        on the stamp — a wrong-run kill is the bug class this card fixes.
        """
        task_id = str(task_id or "")
        try:
            run_id = int(run_id)
        except (TypeError, ValueError):
            return []
        if not task_id or run_id <= 0:
            return []
        with self._lock:
            targets = [
                s.id for s in self._running.values()
                if s.kanban_task_id == task_id and int(s.kanban_run_id or 0) == run_id
            ]
        reaped: list[str] = []
        for session_id in targets:
            try:
                outcome = self.kill_process(session_id, consume_output=False)
            except Exception:  # health: allow BLE001 -- one untouchable job must not abort the run-end sweep
                logger.exception("kill_run_jobs: killing %s failed", session_id)
                continue
            if outcome.get("status") != "not_found":
                reaped.append(session_id)
        return reaped
