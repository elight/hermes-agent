"""Process-level probes the fleet restart phases run against live gateway PIDs.

Moved out of the package facade (FILE_LINES ratchet): idle-on-demand detection and
start-time reads, self-contained behind lazy imports so no cycle joins the package.
"""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path


def _idle_on_demand_gateways(pids) -> set:
    """Those of *pids* that run ``gateway run --idle-exit`` (started on demand by a chat window or a relaying
    dashboard) and whose own runtime record shows no work now. Anything not proven (no flag, an unreadable
    command line, no record of this process, an agent or drain work in it) is left out, so it keeps the
    treatment every other gateway gets."""
    from gateway.status import parse_active_agents, read_runtime_status
    from hermes_cli.gateway import _capture_gateway_argv
    from hermes_cli.update_fleet_scope import gateway_pid_home
    idle = set()
    for pid in pids or ():
        with suppress(Exception):
            if "--idle-exit" not in (_capture_gateway_argv(pid) or ()):
                continue
            home = gateway_pid_home(pid)
            record = read_runtime_status(Path(home) / "gateway_state.json") if home else None
            if (record and record.get("pid") == pid and not parse_active_agents(record.get("active_agents"))
                    and not record.get("active_work")):
                idle.add(pid)
    return idle


def _process_start_times(pids) -> dict:
    """``{pid: start time}`` for *pids*; None where it cannot be read."""
    from gateway.status import get_process_start_time
    return {pid: get_process_start_time(pid) for pid in pids or ()}
