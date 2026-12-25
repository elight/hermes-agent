"""One stamp pass per boot: check_runtime reuses prepare_launch's clean verdict.

``prepare_launch`` runs inside ``hermes_bootstrap`` and proves the venv current before
``main`` ever calls ``check_runtime``; recomputing the stamp cost ~1.2 s per launch
(card t_fa5d1f82, measured 2026-12-07). Only a CLEAN, no-repair verdict may be reused,
anything that mutates the install clears the record, and the store-package half of the
verdict (and PATH activation) always runs.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

import pm
from hermes_cli import boot_bootstrap, main_install_repair, venv_sync


@pytest.fixture(autouse=True)
def _clean_record():
    venv_sync.clear_healthy_venv_verdict()
    yield
    venv_sync.clear_healthy_venv_verdict()


@pytest.fixture
def activations(monkeypatch):
    seen = []

    def fake_activate(*, allow_incomplete: bool = False):
        seen.append(allow_incomplete)
        return []

    monkeypatch.setattr(pm, "activate", fake_activate, raising=False)
    return seen


def test_healthy_launch_reuses_the_venv_half(tmp_path, monkeypatch, activations):
    venv_sync._remember_healthy_venv(tmp_path)
    assert venv_sync.check_runtime(tmp_path) is None
    # PATH activation still happens, and only the cheap store half is re-asked.
    assert activations == [True]


def test_unhealthy_root_recomputes_the_full_verdict(tmp_path, monkeypatch, activations):
    import hermes_cli.steward
    (tmp_path / ".git").mkdir()  # a checkout of ours: the remedy is the CLI, not a steward rebuild
    monkeypatch.setattr(hermes_cli.steward, "read_install_stamp", lambda _root: {"updateMechanism": "self"})
    monkeypatch.setattr(pm, "activate",
                        lambda **kw: (activations.append(kw.get("allow_incomplete", False)),
                                      ["node: not installed"])[1],
                        raising=False)
    venv_sync._remember_healthy_venv(tmp_path / "elsewhere")
    warn = venv_sync.check_runtime(tmp_path)
    assert activations == [False]
    assert warn and "node: not installed" in warn and "hermes pm install" in warn


def test_clear_drops_the_record(tmp_path, activations):
    venv_sync._remember_healthy_venv(tmp_path)
    venv_sync.clear_healthy_venv_verdict()
    assert venv_sync.check_runtime(tmp_path) is None
    assert activations == [False]


def _drive_prepare_launch(tmp_path, monkeypatch, *, current: bool):
    """Run prepare_launch to its clean return with every external decision stubbed."""
    # command_argv's source module; imported so its patch target is live.
    import hermes_cli._parser
    import hermes_cli._launchers
    import hermes_cli.steward
    root = tmp_path
    (root / ".git").mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'hermes-agent'\n")
    # The suite-wide conftest disables lazy installs for isolation; a real CLI boot
    # has them on, and prepare_launch bails out first thing when they are off.
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(hermes_cli.steward, "read_install_stamp", lambda _root: {"updateMechanism": "self"})
    monkeypatch.setattr(pm.environments, "named_install_state_dir", lambda: None)
    monkeypatch.setattr(pm.environments, "owning_home_root", lambda _root: None)
    monkeypatch.setattr(pm, "venv_is_current", lambda **_kw: current)
    # Both call sites import these names function-locally, so the patches must hit
    # the source modules.
    monkeypatch.setattr(hermes_cli._launchers, "resolve_store_python",
                        lambda _root: Path(sys.executable), raising=False)
    monkeypatch.setattr(pm.environments, "install_state_dir", lambda _root: root, raising=False)
    monkeypatch.setattr(venv_sync, "_may_retry_completion", lambda *_a, **_kw: False)
    monkeypatch.setattr(venv_sync, "completion_pending_path", lambda _root: root / "no-such-marker")
    assert venv_sync.prepare_launch(root, ["kanban", "show", "t_x"]) is None
    return root


def test_prepare_launch_records_a_clean_verdict(tmp_path, monkeypatch):
    root = _drive_prepare_launch(tmp_path, monkeypatch, current=True)
    assert venv_sync._venv_verdict_is_healthy(root)


def test_prepare_launch_records_nothing_when_the_venv_is_stale(tmp_path, monkeypatch):
    root = _drive_prepare_launch(tmp_path, monkeypatch, current=False)
    assert not venv_sync._venv_verdict_is_healthy(root)


def test_update_debt_recovery_clears_the_record(tmp_path, monkeypatch):
    import hermes_cli.update_pause_record
    import hermes_cli.update_cmd_fleet

    monkeypatch.setattr(hermes_cli.update_cmd_fleet, "_warn_pending_fleet_restart_on_startup", lambda: None)
    monkeypatch.setattr(hermes_cli.update_pause_record, "recover", lambda: None)
    cleared = []
    monkeypatch.setattr(venv_sync, "clear_healthy_venv_verdict", lambda: cleared.append(True))
    main_install_repair._recover_update_debts_on_startup()
    assert cleared


def test_boot_maintenance_clears_the_record(tmp_path, monkeypatch):
    cleared = []
    monkeypatch.setattr(venv_sync, "clear_healthy_venv_verdict", lambda: cleared.append(True))
    import hermes_cli.post_update

    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda _root: "identity-1")
    monkeypatch.setattr(boot_bootstrap, "record_path", lambda _root: tmp_path / "record.json")
    monkeypatch.setattr(boot_bootstrap, "read_last_known", lambda _p: {})
    monkeypatch.setattr(boot_bootstrap, "_home_runs_elsewhere", lambda: False)
    monkeypatch.setattr(boot_bootstrap, "_RecordLock", lambda _r: type("L", (), {"acquire": lambda s: True, "release": lambda s: None})())
    monkeypatch.setattr(boot_bootstrap, "_write_record", lambda *a: None)
    ran = []
    monkeypatch.setattr(hermes_cli.post_update, "run_steps",
                        lambda steps: (ran.append(steps), {})[1])
    boot_bootstrap.run_boot_bootstrap(tmp_path)
    assert ran and cleared


def test_quiet_boot_keeps_the_record(tmp_path, monkeypatch):
    cleared = []
    monkeypatch.setattr(venv_sync, "clear_healthy_venv_verdict", lambda: cleared.append(True))
    monkeypatch.setattr(boot_bootstrap, "current_install_identity", lambda _root: "identity-1")
    monkeypatch.setattr(boot_bootstrap, "record_path", lambda _root: tmp_path / "record.json")
    monkeypatch.setattr(boot_bootstrap, "read_last_known", lambda _p: {"identity": "identity-1"})
    monkeypatch.setattr(boot_bootstrap, "_retry_owed_migration", lambda *a: "skipped")
    monkeypatch.setattr(boot_bootstrap, "_recheck_default_plugins", lambda _pu: None)
    boot_bootstrap.run_boot_bootstrap(tmp_path)
    assert cleared == []
