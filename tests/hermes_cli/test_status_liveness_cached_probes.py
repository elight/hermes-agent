"""Liveness PID probes must ride the cached helper, not the raw flock-and-regex walk.

``gateway.status.get_running_pid`` re-reads every ``/proc`` record and re-runs the
command-line matchers; ``get_running_pid_cached`` returns the last verdict within a short
TTL (invalidated by PID/lock file changes). The per-profile dashboard pollers
(``_check_gateway_running``, ``_has_own_gateway``) each polled ~1/s across every profile
home with the uncached helper, so their walks held the GIL long enough to starve the serve
event loop — the measured Vory "gateway not connected" flap (t_bfb4e0b8).

The invariants that must NOT change: the probe reads (never unlinks) the probed profile's
files (``cleanup_stale=False``), and the ladder stays ``resolve_gateway_liveness``.
"""

import pytest

import gateway.status as gw_status


def test_has_own_gateway_probes_pid_via_the_cached_helper(tmp_path, monkeypatch):
    """``_has_own_gateway`` compares the profile's own gateway PID with the multiplexer's
    served PID once per dashboard poll. Its PID probe must be the TTL-cached helper
    (cleaning nothing); the uncached walk is the storm this replaces."""
    from hermes_cli import profiles
    from hermes_cli import web_server_gateway as wsg

    monkeypatch.setattr(profiles, "_check_gateway_running", lambda home: True)
    monkeypatch.setattr(gw_status, "multiplexer_liveness_for_profile", lambda home: (777, {}))

    cached_calls: list = []

    def fake_cached(path, cleanup_stale=True):
        cached_calls.append((path, cleanup_stale))
        return 999

    monkeypatch.setattr(gw_status, "get_running_pid_cached", fake_cached)
    monkeypatch.setattr(
        gw_status, "get_running_pid",
        lambda *a, **k: pytest.fail("uncached get_running_pid must not back the poll probe"),
    )

    assert wsg._has_own_gateway(tmp_path) is True
    assert cached_calls == [(tmp_path / "gateway.pid", False)]
