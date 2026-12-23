"""Cron job scheduling for Hermes Agent: scheduled tasks (cron expressions, intervals, one-shot),
self-scheduled reminders, isolated sessions. The gateway daemon (``hermes gateway [install]``) ticks
the scheduler every 60 seconds; a file lock prevents duplicate execution across processes.
"""

# The restart-safe external worker runs as ``-m cron.worker_main``, which executes this package
# first: boot PM dependencies before any cron submodule reaches a third-party import. A no-op
# unless ``_launch_external_cron_worker`` marked this process. See cron/worker_bootstrap.py.
# This call stays EAGER and FIRST: #122222/#122290 — the first dependency import must already
# run under the leased generation. Everything below it is deferred.
import os
from cron.worker_bootstrap import WORKER_MARKER, worker_bootstrap as _boot_external_worker

_boot_external_worker()

# Package attributes resolve lazily (PEP 562). ``from cron import tick`` used to boot
# cron.jobs (3.4k lines) plus the whole cron.scheduler tree for EVERY importer — the external
# worker paid that import on every fire before reading its payload (t_3adfb2f2). The names and
# their types are unchanged; only their import time moves to first use.
import importlib as _importlib

# Marked workers retain upstream's eager jobs import; unmarked importers keep the lazy path.
if os.environ.get(WORKER_MARKER):
    _importlib.import_module("cron.jobs")
from pathlib import Path
from typing import Callable

# Declared for type checkers and linters; served lazily by __getattr__ below.
create_job: Callable
get_job: Callable
list_jobs: Callable
remove_job: Callable
update_job: Callable
pause_job: Callable
resume_job: Callable
trigger_job: Callable
rearm_oneshot: Callable
JOBS_FILE: Path
tick: Callable

_LAZY_ATTRS = {
    "create_job": "cron.jobs",
    "get_job": "cron.jobs",
    "list_jobs": "cron.jobs",
    "remove_job": "cron.jobs",
    "update_job": "cron.jobs",
    "pause_job": "cron.jobs",
    "resume_job": "cron.jobs",
    "trigger_job": "cron.jobs",
    "rearm_oneshot": "cron.jobs",
    "JOBS_FILE": "cron.jobs",
    "tick": "cron.scheduler",
}


def __getattr__(name: str):
    module_name = _LAZY_ATTRS.get(name)
    if module_name is not None:
        return getattr(_importlib.import_module(module_name), name)
    try:  # ``import cron`` then ``cron.scheduler`` (submodule not yet imported)
        return _importlib.import_module(f"cron.{name}")
    except ImportError as exc:
        raise AttributeError(f"module 'cron' has no attribute {name!r}") from exc


def __dir__():
    return sorted(set(globals()) | set(_LAZY_ATTRS))


# Everything a run does after its body (status + next run, execution ledger, incidents, failure
# copy, response/media repair, the worker's delivery queue) runs minutes after the job started. A
# process spanning an in-place `hermes update` would resolve a first-time import there against the
# NEW file on disk while its cached siblings are OLD (`cannot import name ...`), after the output
# was written and before it was recorded or delivered. Load that tail with the package so it stays
# on the generation this process booted on (tests/cron/test_completion_tail_imports.py).
from cron import (
    delivery_outcome, delivery_queue, incidents, lifecycle_guard, notepad, occurrences, quota_hold,
    scheduler_authority, scheduler_failure_copy, scheduler_worker_failure, unreachable_retry,
)
from gateway import media_policy, media_repair, response_filters
from gateway.outbound import send  # explicit `deliver: <platform>:<chat>` targets resolve and send here
from hermes_cli import sqlite_util

__all__ = [
    "JOBS_FILE",
    "create_job",
    "get_job",
    "list_jobs",
    "pause_job",
    "rearm_oneshot",
    "remove_job",
    "resume_job",
    "tick",
    "trigger_job",
    "update_job",
]
