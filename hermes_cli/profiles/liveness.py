"""Gateway liveness probe for a profile dir.

Lives here (moved out of the profiles facade under the size cap) and is re-exported by
``hermes_cli.profiles``; every existing importer and monkeypatch seam resolves through the
facade unchanged.
"""

from __future__ import annotations

from pathlib import Path


def check_gateway_running(profile_dir: Path) -> bool:
    """Gateway liveness for a profile dir, never mutating HERMES_HOME.

    Primary signal is ``gateway.pid`` verified against the runtime lock (fails closed when
    the lock isn't held by *this* reader: dashboard as a separate s6 service, launch-service
    gateways with no live PID file); fallback validates the PID in ``gateway_state.json``
    against the process table, matching ``/api/status``.

    The PID rung rides ``get_running_pid_cached`` (1 s TTL, invalidated by any PID/lock file
    change): the dashboard rows for EVERY profile run this ~1/s, and the uncached walk
    re-ran the /proc command-line matchers for all of them on every poll — a GIL hold long
    enough to starve the serve event loop and flap the desktop WS (t_bfb4e0b8)."""
    from gateway.status import get_running_pid_cached, resolve_gateway_liveness
    # cleanup_stale=False: a status probe for ANOTHER profile must never unlink its PID file.
    return resolve_gateway_liveness(
        profile_dir=profile_dir, use_cache=False,
        pid_probe=lambda path: get_running_pid_cached(path, cleanup_stale=False)).running
