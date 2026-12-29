"""Reap workers that outlived their own terminal run (issue #111791).

``complete_task``/``request_review`` wipe ``tasks.worker_pid`` and the
``running``-only reclaim sweeps never look at a closed card again, so a worker
that hung after its own terminal transition kept its ``state.db`` sidecar fds
open and was invisible to every command. The closed ``task_runs`` row retains
the pid and spawn fingerprint this sweep needs.

A run records MORE than one worker. The dispatcher spawns the broker
(``-m hermes_cli.kanban_worker_client``) and records its pid as THE run pid;
the gateway spawns the real agent interpreter (``-m agent.managed_worker``) as
its own child and records it only in the run's ``worker_bound`` event — whose
broker-death watchdog (``_watch_submitter``) is disarmed when the run closes.
Reaping only the row pid left the bound interpreter alive and tool-capable on
a terminal run. So the kill set is every pid recorded for the run: the run
row, ``tasks.worker_pid`` when its ``current_run_id`` matches, and the latest
``spawned``/``worker_bound`` payloads (the same union the liveness checks in
``kanban_owner_recovery._run_worker_pids`` and ``kanban_diagnostics`` consult).
Each pid goes through ``_terminate_reclaimed_worker`` unchanged: fingerprint
CAS, SIGTERM-to-SIGKILL escalation, never an UNVERIFIED_WORKER_FINGERPRINT or
recycled pid, host-local claim only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any

# A healthy worker is still alive for a while after kanban_complete /
# kanban_request_review returns (final assistant turn, session persistence), so
# a run's retained worker is only reaped once ended_at is at least this old
# (two default dispatch ticks).
TERMINAL_WORKER_REAP_GRACE_SECONDS = 120


def reap_terminal_workers(conn: sqlite3.Connection, *, signal_fn=None) -> list[str]:
    """End host-local workers that outlived their run — every pid the run
    recorded, not just the broker on the row. Keys on the closed ``task_runs``
    row plus the run's ``spawned``/``worker_bound`` evidence: a legacy row
    (NULL fingerprint) or a recycled PID is never signalled; a pid that is
    simply gone just has its evidence cleared. A run that ended less than
    ``TERMINAL_WORKER_REAP_GRACE_SECONDS`` ago is left alone so a worker still
    finalising after its own transition is not killed. One row's failure
    (signal, /proc probe) is logged and skips only that row. Returns the task
    ids whose reaped set held a live worker."""
    from hermes_cli import kanban_db as kb
    rows = conn.execute(
        "SELECT id, task_id, worker_pid, worker_started_at, claim_lock FROM task_runs "
        "WHERE ended_at IS NOT NULL AND ended_at <= ? "
        "AND worker_pid IS NOT NULL AND worker_started_at IS NOT NULL",
        (int(time.time()) - TERMINAL_WORKER_REAP_GRACE_SECONDS,),
    ).fetchall()
    host_prefix = kb._host_prefix()
    reaped: list[str] = []
    for row in rows:
        try:
            _reap_terminal_worker_row(conn, row, host_prefix, signal_fn, reaped)
        except Exception:  # health: allow BLE001 -- one row's signal/proc probe failure must skip only that row
            kb._log.debug(
                "kanban dispatch: terminal worker reap failed for run %s (task %s)",
                row["id"], row["task_id"], exc_info=True,
            )
    return reaped


def _run_recorded_pids(conn, row) -> list[tuple[int, Any]]:
    """Every worker pid recorded for this closed run, with its spawn
    fingerprint, row pid first (it is the row's CAS evidence), deduped by pid.
    """
    recorded: list[tuple[Any, Any]] = [(row["worker_pid"], row["worker_started_at"])]
    task = conn.execute(
        "SELECT worker_pid, worker_started_at FROM tasks WHERE id = ? AND current_run_id = ?",
        (row["task_id"], row["id"]),
    ).fetchone()
    if task is not None and task["worker_pid"]:
        recorded.append((task["worker_pid"], task["worker_started_at"]))
    for kind in ("spawned", "worker_bound"):
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ? "
            "ORDER BY id DESC LIMIT 1",
            (row["task_id"], row["id"], kind),
        ).fetchone()
        try:
            payload = json.loads(event["payload"]) if event else {}
        except (ValueError, TypeError):
            payload = {}
        if isinstance(payload, dict) and payload.get("pid"):
            recorded.append((payload["pid"], payload.get("started_at")))
    pids: dict[int, Any] = {}
    for pid, fingerprint in recorded:
        try:
            if pid:
                pids.setdefault(int(pid), fingerprint)
        except (TypeError, ValueError):
            continue  # malformed evidence says nothing about who to signal
    return list(pids.items())


def _reap_terminal_worker_row(conn, row, host_prefix: str, signal_fn, reaped: list[str]) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import (
        UNVERIFIED_WORKER_FINGERPRINT, _terminate_reclaimed_worker, _worker_alive,
    )
    if not str(row["claim_lock"] or "").startswith(host_prefix):
        return  # liveness and kills are host-local: a foreign lock proves nothing
    kill_set = _run_recorded_pids(conn, row)
    row_pid, row_fingerprint = kill_set[0]
    if row_pid == os.getpid():
        return  # the dispatcher must never signal itself
    outcomes: dict[str, dict[str, Any]] = {}
    had_live_worker = False
    for index, (pid, fingerprint) in enumerate(kill_set):
        if pid == os.getpid():
            continue  # never signal ourselves, whichever leg recorded us
        if fingerprint == UNVERIFIED_WORKER_FINGERPRINT and kb._pid_alive(pid):
            # Unproven identity: never signalled by bare number. As before, an
            # unverified ROW pid holds its row's evidence until the pid is gone;
            # an unverified extra pid is only recorded, it blocks nothing.
            if index == 0:
                return
            outcomes[str(pid)] = {"terminated": False, "sigkill": False, "signal_refused": True}
            continue
        if not _worker_alive(pid, fingerprint):
            outcomes[str(pid)] = {"terminated": True, "sigkill": False}
            continue
        had_live_worker = True
        termination = _terminate_reclaimed_worker(
            pid, row["claim_lock"], signal_fn=signal_fn, started_at=fingerprint)
        outcomes[str(pid)] = termination
        if not termination["terminated"]:
            return  # a survivor: keep every row's evidence, retry the whole set next tick
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND worker_pid = ? AND worker_started_at = ?",
            (row["id"], row_pid, row_fingerprint),
        )
        if had_live_worker:
            # One event per run row: the top-level keys stay the ROW pid's
            # outcome (diagnostics compat), ``pids`` maps every reaped pid.
            row_outcome = outcomes.get(str(row_pid)) or {"terminated": True, "sigkill": False}
            kb._append_event(
                conn, row["task_id"], "terminal_worker_reaped",
                {"pid": row_pid, "worker_started_at": row_fingerprint, **row_outcome,
                 "pids": outcomes}, run_id=row["id"],
            )
    if had_live_worker:
        reaped.append(row["task_id"])
