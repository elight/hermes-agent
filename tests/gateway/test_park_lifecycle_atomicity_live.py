"""Operator park/un-serve contract on a real multiplexer (t_495a9f24; Linux; loopback model).

``hermes -p <profile> gateway stop`` against a hot-served secondary must return an ack, leave the
park marker and the served set agreeing (marker written, profile unserved, ``identify`` parked),
and ``gateway start`` must re-serve with the marker gone. It must never log the interrupt-shim
TypeError that used to abort the reconcile mid-park and leave the profile served behind a written
marker with no ack (journal 2026-12-05 19:52:34/19:55:53). The settle-race window itself is covered
deterministically by tests/gateway/test_park_stale_managed_interrupt.py.
"""
import subprocess
import sys

import pytest

from tests.gateway.test_multiplex_hot_serve_live import (  # fixtures + harness reused verbatim
    ROOT,
    control,
    mux,
    peer,
    served_homes,
    start_daemon,
    stop,
    tail,
)
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux"), pytest.mark.spawns_gateway_lookalike]


def _cli(root, env, *argv, timeout=120):
    return subprocess.run([sys.executable, '-m', 'hermes_cli.main', *argv],
                          cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=timeout, check=False)


def test_stop_and_start_a_served_profile_leave_marker_and_state_consistent(mux):  # health: allow F811 -- pytest injects the imported mux fixture by parameter name
    root, env = mux['root'], mux['env']
    proc, _desc = start_daemon(mux)
    try:
        created = _cli(root, env, 'profile', 'create', 'parkme')
        assert created.returncode == 0, (created.stdout, created.stderr)
        fresh = root / 'profiles' / 'parkme'
        assert fresh.is_dir()
        wait_until(lambda: fresh.resolve() in served_homes(control(root, 'identify')),
                   timeout=30, what='the new profile to be served')

        # --- stop: ack, marker, unserved, listed as parked. ---
        stopped = _cli(root, env, '-p', 'parkme', 'gateway', 'stop')
        assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
        assert (fresh / 'gateway.parked').exists(), 'a stopped profile keeps its park marker'
        wait_until(lambda: fresh.resolve() not in served_homes(control(root, 'identify')),
                   timeout=30, what='the served set to drop the stopped profile')

        # --- start: marker gone, served again. ---
        started = _cli(root, env, '-p', 'parkme', 'gateway', 'start')
        assert started.returncode == 0, (started.stdout, started.stderr)
        wait_until(lambda: not (fresh / 'gateway.parked').exists(),
                   timeout=30, what='the marker to clear on start')
        wait_until(lambda: fresh.resolve() in served_homes(control(root, 'identify')),
                   timeout=30, what='the profile to be served again')

        # The failure signature from the field must be absent from every log surface.
        log = tail(mux, n=200000)
        assert 'takes 1 positional argument' not in log
        assert "lifecycle action 'stop' failed" not in log
        assert "lifecycle action 'park' failed" not in log
    finally:
        stop(proc)
