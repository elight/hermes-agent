"""Session-side scoped spawning (t_7ecb3de3): the warm spare and the cold managed
worker leave the gateway service's cgroup through the restart-safe wrapper, and the
resulting unit is registered with the reaper. Pins the shapes at the exact moment
the spawn happens: which argv reaches ``Popen``, which unit gets owned, and that an
unscoped host (every test env, every dev box) is byte-identical to the old path."""
import json
import os
import re
import sys

import pytest

from gateway.session_worker_pool import WarmWorkerPool
from gateway.session_worker_spawn import register_scoped_process, scoped_session_command
from gateway.worker_scope_reaper import _OWNED
from tests.gateway.test_warm_worker_pool import FakeWarmChild, _settings


@pytest.fixture(autouse=True)
def _clean_registry():
    owned = dict(_OWNED)
    _OWNED.clear()
    yield
    _OWNED.clear()
    _OWNED.update(owned)


def _fake_dispatch(monkeypatch, mode):
    """Replace the mint behind ``scoped_session_command`` with a deterministic one."""
    from gateway import systemd_scope  # nmm home of the scope family

    def fake(command, unit_suffix, require_restart_safe_scope=False, outlives_parent=False):
        if mode == "scoped":
            argv = ["systemd-run-fake", "--unit", f"hermes-worker-{unit_suffix}", *command]
            return systemd_scope.GatewayChildDispatch("scoped", argv)
        return systemd_scope.GatewayChildDispatch(mode, command)
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv", fake)


@pytest.mark.parametrize("mode", ["in_process", "degraded"])
def test_unscoped_paths_keep_the_bare_command(mode):
    command = [sys.executable, "-m", "agent.warm_worker", "--home", "/h"]
    argv, unit = scoped_session_command(command, "alpha-warm")
    assert argv is command
    assert unit is None
    assert not _OWNED


def test_scoped_path_names_the_future_unit_and_owns_it(monkeypatch):
    # The real mint (no fake): a supervised-gateway stand-in produces the real wrapper.
    from gateway import systemd_scope

    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setenv("INVOCATION_ID", "testinvocationid")
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available",
                        lambda: "/usr/bin/systemd-run")
    command = [sys.executable, "-m", "agent.warm_worker", "--home", "/h"]
    argv, unit = scoped_session_command(command, "alpha-warm")
    assert argv is not command and argv[0] == "/usr/bin/systemd-run"
    assert unit is not None
    assert argv[argv.index("--unit") + 1] == unit
    assert re.fullmatch(rf"hermes-worker-session-g{os.getpid()}-alpha-warm-[0-9a-f]{{12}}",
                        unit), unit
    props = [argv[i + 1] for i, a in enumerate(argv) if a == "--property"]
    assert "CPUWeight=50" in props, props  # process.worker_cpu_weight default
    assert "MemoryAccounting=yes" in props, props
    assert "--collect" in argv and "--scope" in argv and "--quiet" in argv

    class Handle:
        def __init__(self):
            self.running = True

        def poll(self):
            return None if self.running else 0
    handle = Handle()
    register_scoped_process(unit, handle)
    assert unit in _OWNED and _OWNED[unit]() is True
    handle.running = False
    assert _OWNED[unit]() is False  # the lambda tracks the handle, not capture-time


def test_warm_spawn_routes_scoped_argv_into_the_popen_and_owns_the_unit(tmp_path, monkeypatch):
    _fake_dispatch(monkeypatch, "scoped")
    seen = {}

    def spawn(argv, **kw):
        seen["argv"] = argv
        return FakeWarmChild(argv, **kw)

    home = tmp_path / "alpha"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"model": {"default": "m"},
                                                  "plugins": {"enabled": []}}), encoding="utf-8")
    pool = WarmWorkerPool(_settings(), tmp_path, spawn=spawn)
    pool._homes = {str(home): "alpha"}
    spare = pool._warm_spawn(home)
    # What Popen received is the WRAPPER argv, wrapper first, worker command intact
    # at the tail — the pipes in the test grammar flow through it unchanged.
    argv = seen["argv"]
    assert argv[0] == "systemd-run-fake"
    expected_tail = [sys.executable, "-m", "agent.warm_worker", "--home", str(home)]
    assert argv[-len(expected_tail):] == expected_tail
    unit = argv[argv.index("--unit") + 1]
    assert unit in _OWNED, (unit, list(_OWNED))
    # RSS budgeting reads the interpreter's hello-pid, not the trampoline's handle.
    assert spare.live_pid == spare.hello["pid"]
