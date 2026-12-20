"""The fleet-restart catch-up is bounded: one debt, two passes, then a loud stop.

2026-11-20: an interrupted update's completion tail decided "gateways are still off the checkout
code, restart anyway" on EVERY launch — because dead-pid custody kept every runtime re-execing off
the checkout and a restart cannot cure that. The fleet was SIGTERMed every ~26 minutes. A restart
trigger must therefore be a BUDGET, not a belief: the armed host obligation counts restart passes,
and past the budget the tail escalates loudly instead of re-killing the fleet (self-announcing
doctrine — the suppression itself is announced; a bound that quiets itself is how the loop hid).

The budget must also hold on a DEGRADED host, where the host record could not be armed at all
(unwritable state dir) and the debt lives only on the arming profile's per-home breadcrumb: the
pass counter mirrors into that breadcrumb, so the loop class dies there too.
"""
from __future__ import annotations

import types

import pytest

from hermes_cli import update_cmd_fleet as fleet
from hermes_cli import update_host_obligation as host

SHA = "a" * 40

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
    """A normal update with nothing armed — no host record, no breadcrumb — is not bound: no
    counting and no blocking. A fresh update's own restart phase rides free."""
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
    # No systemd enumeration, no phase-abort recovery subprocess: on a host with live hermes
    # systemd units (a developer box), the real phase probes the real units; the conftest
    # live-system guard turns that probe into a phase abort, and the abort recovery spawns a
    # REAL fresh-child process which restarts the live user units (measured on the Hermes box
    # 2026-12-19: hermes-serve.service MainPIDStart moved from this very test). The pass
    # charge at the top of the phase is the whole contract here — units stay untouched.
    monkeypatch.setattr(fleet, "_SYSTEMD_SCOPES", ())
    monkeypatch.setattr(fleet, "_recover_after_restart_phase_abort", lambda *a, **kw: None)
    assert host.write_host_obligation(expected_sha="b" * 40, profile="default") is True

    plan = types.SimpleNamespace(runtimes=[])
    fleet._restart_gateway_fleet_after_update(plan, gateway_mode=False)

    record = host.read_host_obligation()
    assert record is not None and record.get("restart_passes") == 1


@pytest.fixture
def breadcrumb_only_host(monkeypatch):
    """A DEGRADED host: the host state dir cannot take the record (read-only
    ``HERMES_GATEWAY_LOCK_DIR`` mount, a container UID that does not own ``$HOME``), so every
    arm falls back to the arming profile's per-home breadcrumb. The fallback seam is
    ``write_host_obligation`` refusing — the same ``False`` the real unwritable dir produces."""
    monkeypatch.setattr(host, "write_host_obligation", lambda **kw: False)


def _complete_selected_tail(tmp_path, monkeypatch):
    """The REAL completion tail (``update_completion._complete_selected``) with only the
    surrounding heavy steps stubbed — the harness shape of
    ``tests/hermes_cli/test_update_launch_files.py``. Returns ``(restart_calls, catch_up)``:
    ``catch_up()`` replays one production update pass (commit-point arm, then the completion
    tail's restart decision) against the same armed obligation. The restart PHASE runs for
    real (it charges its own pass before touching a unit), with the same gateway stubs as
    ``test_a_real_restart_phase_records_its_pass``."""
    from hermes_cli import gateway as gateway_cli
    from hermes_cli import main, update_cmd, update_completion

    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(main, "PROJECT_ROOT", root)  # the tail re-assigns it; monkeypatch restores
    restart_calls: list[int] = []

    monkeypatch.setattr("hermes_cli.source_completion.complete_source_checkout", lambda root, **kw: True)
    monkeypatch.setattr("hermes_cli.update_launch_files.refresh_launch_files", lambda *a, **kw: None)
    monkeypatch.setattr("hermes_cli.venv_sync.clear_completion", lambda root: None)
    monkeypatch.setattr("hermes_cli.update_cmd_posix_pause.adopt_left_pending", lambda token: None)
    monkeypatch.setattr(update_cmd, "_sweep_bytecode_after_update", lambda branch: None)
    monkeypatch.setattr(update_cmd, "_resume_windows_gateways_and_merge_outcome", lambda *a: None)
    monkeypatch.setattr(update_cmd, "_verify_fleet_after_update", lambda *a, **kw: None)

    monkeypatch.setattr(gateway_cli, "find_gateway_pids", lambda **kw: [])
    monkeypatch.setattr(fleet, "_scoped_manual_gateway_pids", lambda pids, **kw: list(pids))
    monkeypatch.setattr(fleet, "_gateway_drain_budget", lambda: 1.0)
    monkeypatch.setattr(fleet, "_restart_identity_sha", lambda: SHA)
    monkeypatch.setattr(fleet, "_clear_fleet_restart_pending_marker", lambda: None)
    # Same live-system fence as test_a_real_restart_phase_records_its_pass: no unit
    # enumeration on the developer's box, and never spawn the abort-recovery subprocess.
    monkeypatch.setattr(fleet, "_SYSTEMD_SCOPES", ())
    monkeypatch.setattr(fleet, "_recover_after_restart_phase_abort", lambda *a, **kw: None)
    real_phase = update_cmd._restart_gateway_fleet_after_update

    def spy(phase_plan, gateway_mode):
        restart_calls.append(1)
        return real_phase(phase_plan, gateway_mode)

    monkeypatch.setattr(update_cmd, "_restart_gateway_fleet_after_update", spy)
    request = {"source": str(root), "branch": "main", "desktop": False, "assume_yes": True,
               "gateway_mode": False, "snapshot_id": None, "pre_update_version": None,
               "sibling_snapshots": {}, "plan": {"runtimes": []},
               "windows_resume": {"platform": "posix", "resume_needed": False}}

    def catch_up() -> None:
        # Production order: update_cmd._complete_source_update arms the obligation at the
        # commit point on EVERY run (a catch-up re-arms the same SHA), then the tail decides.
        fleet._write_fleet_restart_pending_marker(expected_sha=SHA)
        update_completion._complete_selected(request)

    return restart_calls, catch_up


def test_the_second_catch_up_does_not_restart_the_fleet_on_a_breadcrumb_host(
        tmp_path, monkeypatch, capsys, breadcrumb_only_host):
    """Named acceptance test for the degraded shape: host record unwritable, obligation armed
    via the per-home breadcrumb, fleet still off the checkout code.

    The update's own restart pass and ONE catch-up pass ride (the legitimate stale-sibling /
    re-resume retry); the SECOND catch-up must print the remedy instead of re-SIGTERMed the
    fleet — the 2026-11-20 loop class on a host whose state dir cannot be written, where no
    host record exists to hold the budget.
    """
    assert fleet._write_fleet_restart_pending_marker(
        expected_sha=SHA, runtimes=[{"kind": "gateway", "profile": "default"}]) is True
    restart_calls, catch_up = _complete_selected_tail(tmp_path, monkeypatch)

    catch_up()  # the update's own completion tail: restart pass 1
    assert len(restart_calls) == 1
    catch_up()  # first catch-up: pass 2, the one legitimate retry the budget reserves
    assert len(restart_calls) == 2
    assert "SUPPRESSED" not in capsys.readouterr().err

    catch_up()  # second catch-up: a condition another restart cannot cure — stop and shout
    assert len(restart_calls) == 2, "the second catch-up must NOT restart the fleet again"
    err = capsys.readouterr().err
    assert "SUPPRESSED" in err and "does not cure" in err, "the bound announces itself"

    # The bound lives on the breadcrumb itself: the host record never existed, and the count
    # survived every commit-point re-arm of the same pull (a reset would re-open the loop).
    assert host.read_host_obligation() is None
    fields = fleet._obligation_fields()
    assert fields is not None and fields.get("expected_sha") == SHA
    assert fields.get("restart_passes") == "2"
