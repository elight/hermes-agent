"""Restart-safe external cron worker entry: ``python -m cron.worker_main --external-worker-file F``.

The dispatcher (``cron/scheduler_external_launch.py::_launch_external_cron_worker``) spawns one
of these per due job that must live outside the managed gateway process. This module is the
worker's whole entry cost before the payload is read: package init (PM dependency boot),
``hermes_bootstrap`` (may relaunch on a stale interpreter), a cron-mode logging handler so a
pre-ack death is visible in the stderr capture, then the payload lane in
``cron/scheduler_external_launch.py``. It deliberately imports *nothing* at module level beyond
that: the scheduler tree, ``agent.*``, MCP and ``hermes_cli.config`` arrive inside the payload
lane (which the script-only lane keeps narrow), never on the entry path (t_3adfb2f2).

Ordering contracts that must not regress:
* ``finish_worker_boot()`` may relaunch the process (``-I`` interpreter that ignores the pinned
  PYTHONPATH) — it must therefore run from a ``__main__`` where ``sys.argv[0]`` and the module
  spec name this entry, BEFORE the payload is read or the ack is published
  (``cron/worker_bootstrap.py``).
* Nothing may write to stdout: it is DEVNULL by contract.
"""

from __future__ import annotations

import argparse
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    from cron.worker_bootstrap import finish_worker_boot

    # May relaunch this entry on a sanitized interpreter; must precede payload read/ack.
    finish_worker_boot()

    parser = argparse.ArgumentParser(prog="cron.worker_main", add_help=False)
    parser.add_argument("--external-worker-file", type=Path, required=True)
    parser.add_argument("--ack-file", type=Path, required=True)
    args = parser.parse_args(argv)

    # stdout is DEVNULL and stderr is the dispatcher's capture file: without a handler a
    # pre-ack failure is invisible (same reason as the legacy cron/scheduler.py branch).
    try:
        import hermes_logging
        from hermes_constants import get_hermes_home

        # hermes_constants, not cron.scheduler._get_hermes_home: same resolution at entry
        # time (no scheduler-side test override exists in a fresh worker), minus the
        # whole scheduler tree on the entry path.
        hermes_logging.setup_logging(hermes_home=get_hermes_home(), mode="cron")
    except Exception:  # health: allow BLE001, S110 -- logging bootstrap: a failed setup_logging has no logger to report its own failure (legacy -m cron.scheduler entry has the same shape)
        pass

    from cron.scheduler_external_launch import _run_external_worker_payload

    return 0 if _run_external_worker_payload(args.external_worker_file, args.ack_file) else 1


if __name__ == "__main__":
    raise SystemExit(main())
