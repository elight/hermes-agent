"""The scope-unit mint and its mirror must not drift (t_7ecb3de3), and the opt-in
``op`` daemon guard must default to touching nothing."""
import pytest

from gateway import systemd_scope  # nmm home of the scope family (moved out of tools.process_registry)
from tools.process_registry_cgroup import op_daemon_guard_env, scope_unit_name


@pytest.mark.platforms("linux")
def test_build_scope_argv_mints_the_mirrored_unit(monkeypatch):
    """Whatever ``_build_systemd_scope_argv`` stamps into ``--unit`` must equal what
    ``scope_unit_name`` predicts — owners register that name before the unit exists,
    and the reaper matches owned units by it. A drift would let scopes escape the
    reaper silently."""
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available",
                        lambda: "/usr/bin/systemd-run")
    argv = systemd_scope._build_systemd_scope_argv(["python", "-m", "x"],
                                                       unit_suffix="session-g1-alpha-warm-ab12cd34")
    assert argv[argv.index("--unit") + 1] == scope_unit_name("session-g1-alpha-warm-ab12cd34")


def test_minted_shape_is_the_reaper_glob():
    # The reaper lists exactly 'hermes-worker-*'; a renamed prefix would hide units.
    assert scope_unit_name("session-g1-s-0123456789ab") == "hermes-worker-session-g1-s-0123456789ab"


def _patch_config(monkeypatch, value):
    from hermes_cli import config as config_module
    monkeypatch.setattr(config_module, "read_raw_config",
                        lambda: {"process": {"op_daemon_guard": value}})


def test_op_guard_is_identity_when_unset(monkeypatch):
    from hermes_cli import config as config_module
    monkeypatch.setattr(config_module, "read_raw_config", dict)
    env = {"PATH": "/x"}
    assert op_daemon_guard_env(env) is env


def test_op_guard_flips_cache_when_opted_in(monkeypatch):
    _patch_config(monkeypatch, True)
    env = {"PATH": "/x"}
    assert op_daemon_guard_env(env) is env  # mutates the caller's dict
    assert env["OP_CACHE"] == "false"


def test_op_guard_copies_the_environ_for_a_none_env(monkeypatch):
    import os
    _patch_config(monkeypatch, True)
    guarded = op_daemon_guard_env(None)
    assert guarded is not None and guarded is not os.environ
    assert guarded["OP_CACHE"] == "false"


def test_op_guard_survives_a_broken_config(monkeypatch):
    from hermes_cli import config as config_module

    def _boom():
        raise RuntimeError("unparseable config.yaml")
    monkeypatch.setattr(config_module, "read_raw_config", _boom)
    env = {"PATH": "/x"}
    assert op_daemon_guard_env(env) is env
