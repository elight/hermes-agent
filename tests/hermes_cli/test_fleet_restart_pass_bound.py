"""The fleet-restart catch-up is bounded: one debt, two passes, then a loud stop.

2026-11-20: an interrupted update's completion tail decided "gateways are still off the checkout
code, restart anyway" on EVERY launch — because dead-pid custody kept every runtime re-execing off
the checkout and a restart cannot cure that. The fleet was SIGTERMed every ~26 minutes. A restart
trigger must therefore be a BUDGET, not a belief: the armed host obligation counts restart passes,
and past the budget the tail escalates loudly instead of re-killing the fleet (self-announcing
doctrine — the suppression itself is announced; a bound that quiets itself is how the loop hid).
"""
from __future__ import annotations

import types

import pytest

from hermes_cli import update_cmd_fleet as fleet
from hermes_cli import update_host_obligation as host

pytestmark = pytest.mark.platforms("linux")


def test_restart_trigger_does_not_fire_unboundedly(monkeypatch, capsys):
    """Named acceptance test: passes are counted on the armed obligation; past the budget the
    catch-up is blocked and the suppression is announced — while a fresh debt is unbound."""
    assert host.write_host_obligation(expected_sha="a" * 40, profile="default") is True

    # The update's own restart pass, then exactly one legitimate catch-up (stale sibling/re-resume).
    assert fleet._fleet_restart_catchup_blocked() is False
    assert fleet._record_fleet_restart_pass() == 1
    assert fleet._fleet_restart_catchup_blocked() is False
    assert fleet._record_fleet_restart_pass() == 2
    # Nov 20 would now be pass three of a condition restart cannot cure: stop and shout.
    assert fleet._fleet_restart_catchup_blocked() is True
    fleet._announce_fleet_restart_suppressed()
    err = capsys.readouterr().err
    assert "SUPPRESSED" in err and "does not cure" in err, "the bound announces itself"

    # The count rides the record: a discharged debt (record gone) never carries an old count,
    # and a record with a corrupt counter reads as zero rather than blocking forever.
    host.amend_host_obligation(restart_passes="garbage")
    assert fleet._fleet_restart_catchup_blocked() is False


def test_no_armed_obligation_is_unbounded():
    """A normal update (or the per-home breadcrumb fallback) is not bound by a record it never
    armed: no record means no counting and no blocking."""
    assert host.read_host_obligation() is None
    assert fleet._record_fleet_restart_pass() == 0
    assert fleet._fleet_restart_catchup_blocked() is False


def test_a_real_restart_phase_records_its_pass(monkeypatch):
    """The counter is not a test-only ritual: the real restart phase charges itself before it
    touches a unit, so every kill — success, failure, or abort — spends the budget."""
    from hermes_cli import gateway

    monkeypatch.setattr(gateway, "find_gateway_pids", lambda **kw: [])
    monkeypatch.setattr(fleet, "_scoped_manual_gateway_pids", lambda pids, **kw: list(pids))
    monkeypatch.setattr(fleet, "_gateway_drain_budget", lambda: 1.0)
    monkeypatch.setattr(fleet, "_restart_identity_sha", lambda: "b" * 40)
    monkeypatch.setattr(fleet, "_clear_fleet_restart_pending_marker", lambda: None)
    assert host.write_host_obligation(expected_sha="b" * 40, profile="default") is True

    plan = types.SimpleNamespace(runtimes=[])
    fleet._restart_gateway_fleet_after_update(plan, gateway_mode=False)

    record = host.read_host_obligation()
    assert record is not None and record.get("restart_passes") == 1
