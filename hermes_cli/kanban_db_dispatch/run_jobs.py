"""Run-job reaper (split out of ``__init__``) + terminal-worker reaper re-export.

* ``reap_run_jobs`` -- incident t_0deb97a1 step 3: jobs (including
  ``persist_on_release`` ones) whose kanban run ended. Classification rule and
  the #41225 immunity live in ``tools/process_registry_run_jobs.py``; the
  run-end predicate here is single: ``tasks.current_run_id != entry.kanban_run_id``.
* ``reap_terminal_workers`` -- RE-EXPORT ONLY (t_da05cfe4 review round 1). This
  module grew a second broker-only copy of the #111791 reaper when main moved
  the sweep out of the package ``__init__``; the single implementation lives in
  ``hermes_cli.kanban_terminal_reap`` (kill set = every pid the run recorded:
  row pid, tasks-row pid of the current run, latest spawned/worker_bound). The
  re-export keeps the identity pin of test_kanban_run_jobs_reaper
  (``kbd.reap_terminal_workers is run_jobs.reap_terminal_workers``) true and
  ``TERMINAL_WORKER_REAP_GRACE_SECONDS`` has exactly one literal, in that module.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from tools.process_registry_run_jobs import (
    KANBAN_JOB_REAP_GRACE_SECONDS,
    kanban_job_max_age_seconds,
)

# Single implementation + single grace literal live in kanban_terminal_reap;
# re-exported here (identity, not a fork). That module imports nothing from
# this package at module level, so this top-level import cannot cycle.
from hermes_cli.kanban_terminal_reap import (
    TERMINAL_WORKER_REAP_GRACE_SECONDS,
    reap_terminal_workers,
)

logger = logging.getLogger("hermes_cli.kanban_db_dispatch.run_jobs")

# The worker's own fast path must usually beat the board sweeps by design; both
# grace clocks are single-source: KANBAN_JOB_REAP_GRACE_SECONDS from
# tools.process_registry_run_jobs, TERMINAL_WORKER_REAP_GRACE_SECONDS from
# hermes_cli.kanban_terminal_reap.
__all__ = [
    "KANBAN_JOB_REAP_GRACE_SECONDS",
    "TERMINAL_WORKER_REAP_GRACE_SECONDS",
    "classify_run_job",
    "iter_registry_entries",
    "kanban_job_max_age_seconds",
    "reap_local_run_jobs",
    "reap_run_jobs",
    "reap_terminal_workers",
]



# --------------------------------------------------------------------------
# Run-job reaper (incident t_0deb97a1 step 3)
# --------------------------------------------------------------------------

def classify_run_job(
    entry: dict,
    *,
    now: float,
    run_state: Optional[dict],
    want_board: Optional[str],
) -> Optional[str]:
    """Why this job must die, or ``None`` to leave it alone.

    ``run_state`` is ``{"ended_at": int|None, "current_run_id": int|None}`` for
    the card's CURRENT run row, or ``None`` when the task id is unknown to this
    board (foreign board — never claimed). The board is the authority: a
    claimed foreign stamp would burn a live job.
    """
    task_id = str(entry.get("kanban_task_id") or "")
    run_id = entry.get("kanban_run_id")
    if not task_id or not isinstance(run_id, int) or run_id <= 0:
        return None  # intentionally detached (#41225)
    if want_board is not None and str(entry.get("kanban_board") or "") != want_board:
        return None  # another board's namespace: not this connection's authority
    if run_state is None:
        return None
    started = entry.get("started_at")
    age = (now - started) if isinstance(started, (int, float)) else None
    if int(run_state.get("current_run_id") or 0) != run_id:
        # Every bookkeeping end — complete/block/crash/reclaim/timeout — clears
        # or replaces current_run_id, so this is the single run-end predicate.
        ended_at = run_state.get("ended_at")
        if isinstance(ended_at, (int, float)) and now - ended_at < KANBAN_JOB_REAP_GRACE_SECONDS:
            return None
        return "run_ended"
    # Still the current run: dies only at its lifetime cap; unknown age survives
    # (a 0/missing started_at proves nothing, and we never kill on unprovable age).
    if age is None or not started:
        return None
    cap = kanban_job_max_age_seconds(run_state.get("max_runtime_seconds"))
    if age > cap + KANBAN_JOB_REAP_GRACE_SECONDS:
        return "lifetime_cap"
    return None


def iter_registry_entries(homes: Iterable) -> Iterable[dict]:
    """Checkpoint job records from each home's ``processes.json``.

    Same file the registry reads for crash recovery; entries dedupe by
    (file, session_id) so overlapping homes (a profile served by the host
    multiplexer) never double-count.
    """
    import json

    seen: set[tuple[str, Any]] = set()
    for home in homes:
        path = Path(home) / "processes.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        items = raw.get("processes") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            sid = entry.get("session_id")
            if sid is not None:
                key = (os.path.realpath(str(path)), sid)
                if key in seen:
                    continue
                seen.add(key)
            entry.setdefault("home", str(path.parent))
            yield entry


def _run_states(conn: sqlite3.Connection, run_ids: set[int]) -> dict[int, Optional[dict]]:
    """``run_id -> {"ended_at", "current_run_id", "max_runtime_seconds"}`` for
    stamped runs; runs the board has never heard of map to ``None`` (unknown ⇒
    never claimed)."""
    states: dict[int, Optional[dict]] = {rid: None for rid in run_ids}
    if not run_ids:
        return states
    marks = ",".join("?" * len(run_ids))
    for row in conn.execute(
        f"SELECT r.id, r.ended_at, t.current_run_id, t.max_runtime_seconds FROM task_runs r "
        f"JOIN tasks t ON t.id = r.task_id WHERE r.id IN ({marks})",
        tuple(run_ids),
    ).fetchall():
        states[int(row["id"])] = {
            "ended_at": row["ended_at"],
            "current_run_id": row["current_run_id"],
            "max_runtime_seconds": row["max_runtime_seconds"],
        }
    return states


def reap_run_jobs(
    conn: sqlite3.Connection,
    *,
    board: Optional[str] = None,
    homes: Optional[Iterable] = None,
    kill_fn: Optional[Callable[[dict], Any]] = None,
) -> list[str]:
    """Kill background jobs whose kanban run ended; returns task ids reaped.

    Runs in the dispatcher reclaim phase beside ``reap_terminal_workers``. The
    board DB is the authority (``tasks.current_run_id``), which is why this can
    run from any dispatcher and still be safe: jobs stamped for a task the
    board doesn't know, unstamped jobs (#41225 detached class), and jobs of a
    still-current run under their cap are never touched.
    """
    from tools.process_registry_run_jobs import kill_run_job_record
    from hermes_cli import kanban_db as _kb

    if homes is None:
        from hermes_constants import get_hermes_home

        homes = [get_hermes_home()]
    now = time.time()
    # The connection's board, resolved through the SAME expression the spawn uses
    # to stamp ``HERMES_KANBAN_BOARD`` (``_default_spawn`` in ``__init__``): an
    # explicit slug first, else the tick's board authority (scoped override ->
    # ``HERMES_KANBAN_BOARD`` -> ``kanban/current`` -> ``default``). A literal
    # "default" here made a board=None tick (``hermes kanban dispatch``, no
    # ``--board``) blind to the very workers that tick had just stamped for the
    # named board. Entries must still name this board exactly — an entry naming
    # no board is not trusted: a stamp from another board's namespace proves
    # nothing to this DB, and run ids are per-board, so guessing would burn a
    # live job whose run merely shares a number with one of ours.
    want_board = _kb._normalize_board_slug(board) or _kb.get_current_board()

    stamped: list[dict] = []
    for entry in iter_registry_entries(list(homes)):
        run_id = entry.get("kanban_run_id")
        if not str(entry.get("kanban_task_id") or "") or not isinstance(run_id, int) or run_id <= 0:
            continue
        stamped.append(entry)
    states = _run_states(conn, {int(e["kanban_run_id"]) for e in stamped})

    groups: dict[str, list[dict]] = {}
    for entry in stamped:
        reason = classify_run_job(
            entry, now=now, run_state=states.get(int(entry["kanban_run_id"])),
            want_board=want_board,
        )
        if reason is None:
            continue
        entry["_reap_reason"] = reason
        try:
            killed = kill_run_job_record(entry, kill_fn=kill_fn)
        except Exception:  # health: allow BLE001 -- one untouchable record must not abort the sweep
            logger.debug("run-jobs sweep: kill failed for %s",
                         entry.get("session_id"), exc_info=True)
            continue
        if killed:
            groups.setdefault(str(entry.get("kanban_task_id")), []).append(entry)
    if not groups:
        return []

    with _kb.write_txn(conn):
        for task_id, entries in groups.items():
            _kb._append_event(
                conn, task_id, "run_jobs_reaped",
                {
                    "count": len(entries),
                    "reasons": sorted({str(e.get("_reap_reason")) for e in entries}),
                    "session_ids": [str(e.get("session_id") or "") for e in entries][:10],
                },
                run_id=int(entries[0].get("kanban_run_id") or 0) or None,
            )
    return sorted(groups)


def reap_local_run_jobs(ctx: dict, *, kill_fn: Optional[Callable[[dict], Any]] = None) -> int:
    """Finalising worker's fast path: reap THIS run's jobs before booking the result.

    Two sources: the live registry (kills the process AND stops its scope,
    frees pipes) and the checkpoint file (catches records the in-process
    registry no longer holds — a finished-but-unreaped entry). PID-reuse
    validation makes the double pass idempotent: the file pass sees the pid the
    live pass just killed and signals nothing. NEVER raises — it runs in a
    ``finally`` whose caller may be mid-exception, and booking the
    ``worker_result`` outranks cleanup.
    """
    try:
        if not isinstance(ctx, dict):
            return 0
        task_id = str(ctx.get("task_id") or "")
        try:
            run_id = int(ctx.get("run_id") or 0)
        except (TypeError, ValueError):
            return 0
        if not task_id or run_id <= 0:
            return 0
        killed = 0
        if kill_fn is None:
            try:
                from terminal_backends.process_registry import process_registry

                killed += len(process_registry.kill_run_jobs(task_id=task_id, run_id=run_id))
            except Exception:  # health: allow BLE001 -- best-effort fast path; the dispatcher sweep is the durable authority
                logger.debug("run-jobs fast path: live registry sweep failed", exc_info=True)
        from tools.process_registry_run_jobs import kill_run_job_record

        for entry in iter_registry_entries(_local_homes()):
            if str(entry.get("kanban_task_id") or "") != task_id:
                continue
            try:
                if int(entry.get("kanban_run_id") or 0) != run_id:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                if kill_run_job_record(entry, kill_fn=kill_fn):
                    killed += 1
            except Exception:  # health: allow BLE001 -- one bad record never aborts the run-end sweep
                continue
        return killed
    except Exception:  # health: allow BLE001 -- the sweep must never outrank worker_result booking
        return 0


def _local_homes() -> list[Path]:
    homes: list[Path] = []
    try:
        from hermes_constants import get_hermes_home

        homes.append(get_hermes_home())
    except Exception:  # health: allow BLE001 -- no home, no file pass: the live registry pass already ran
        logger.debug("run-jobs sweep: hermes home unresolved; skipping checkpoint-file pass")
    return homes
