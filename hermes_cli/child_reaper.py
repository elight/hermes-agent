"""Custody for children this process spawned and deliberately stopped watching.

A detached gateway daemon (``spawn_unmanaged_gateway``) is fire-and-forget: ``ensure``
polls it only while waiting for readiness and then drops it, and an ``--idle-exit``
daemon is designed to end itself long after. Nothing waits on it then, and an exited
child nobody waits on is a zombie its parent carries for its whole life — a
``kanban_worker_client`` run lives for hours (hermes-vm, 2026-12-01: one ``Zs`` for
66+ minutes; ``kill -9`` cannot clear a zombie, only our ``wait`` can).

The one rule: reap only children this registry holds. A ``waitpid(-1)`` — or a SIGCHLD
handler that drains it — collects children a concurrent ``subprocess.run`` is still
waiting on, and CPython maps that stolen child (``ECHILD``) to ``returncode 0``: a
failed ``systemctl``/``launchctl`` probe then reads as a success (978/1000 wrong codes in
the review's probe; 990/1000 reproduced by this repo's regression test at head 6444377).
So this module never calls ``waitpid`` with a pid it does not
hold and never installs a signal handler. Reaping is ``Popen.poll()`` on the
held object: it waits only that one pid, and caches the status on the object, so any
other holder of the same Popen (``ensure``'s readiness loop, a test's ``wait``) reads
the same true exit code.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

# Seconds between custody polls. A late-reaped child is only ever a short-lived zombie;
# at this interval the poller's cost is a dict scan every second.
POLL_INTERVAL_S = 1.0

_LOCK = threading.Lock()
_adopted: dict[int, subprocess.Popen] = {}  # pid -> the only Popen whose exit we may collect
# The poller thread itself does not survive fork, so a forked child never polls stale
# entries unless it adopts here first; each process latches its own pid and runs its own
# poller. No production path forks-without-exec from a process holding custody.
_poller_pid: int | None = None


def start() -> None:
    """Begin polling adopted children. Idempotent, cheap, callable from any thread."""
    global _poller_pid
    if os.name != "posix":
        return  # No POSIX child table: nothing to reap and no zombies on Windows.
    with _LOCK:
        if _poller_pid == os.getpid():
            return
        _poller_pid = os.getpid()
        poller = threading.Thread(target=_poll_forever, name="hermes-child-reaper", daemon=True)
    try:
        poller.start()  # outside the lock: Thread.start runs the loop, which takes the lock
    except Exception:
        # A poller that never started must not latch this pid forever: the next adoption
        # gets the chance to try again, or the run is silently zombie-prone again.
        with _LOCK:
            if _poller_pid == os.getpid():
                _poller_pid = None
        raise


def adopt(child) -> None:
    """Take custody of a spawned child the spawner will not wait on itself.

    Safe to call while another caller still polls the *same* ``Popen`` (``ensure`` does,
    waiting for readiness): ``poll()`` reaps only this pid and caches the status on the
    shared object, so every holder reads the same true exit code. The gate is a handle's
    WAITABILITY (an int ``pid`` and a ``poll()`` that collects exactly it), never class
    identity: pytest's live-system guard installs a FRESH ``subprocess.Popen`` subclass
    per test, so an ``isinstance`` against any class snapshot — import-time or current —
    silently refuses real children under pytest while passing in production. A handle
    without ``poll()`` (a test double, a job-record stub) is refused; and anything
    adopted can only ever wait its OWN pid, which is the whole safety property.
    Best-effort: a custody failure must never fail a spawn that already succeeded.
    """
    if os.name != "posix":
        return
    if not isinstance(getattr(child, "pid", None), int) or not callable(getattr(child, "poll", None)):
        return
    try:
        with _LOCK:
            _adopted[child.pid] = child
        start()
    except (RuntimeError, OSError):  # the only raisers: dict insert cannot fail, Thread.start
        # raises RuntimeError ("can't start new thread") / OSError on resource exhaustion.
        # Losing reaping must never fail a spawn that already succeeded.
        logger.debug(
            "child custody adoption failed for pid %s; the child may linger as a zombie "
            "until its parent exits",
            getattr(child, "pid", "?"),
            exc_info=True,
        )


def reap_now() -> None:
    """Poll every adopted child once; release custody of those that have exited."""
    with _LOCK:
        children = list(_adopted.values())
    for child in children:
        try:
            child.poll()  # waits only child.pid; caches the status on the shared object
        except OSError:  # pragma: no cover - custody must never take its holder down
            pass
        if child.returncode is not None:
            with _LOCK:
                _adopted.pop(child.pid, None)


def _poll_forever() -> None:
    while True:
        time.sleep(POLL_INTERVAL_S)
        reap_now()
