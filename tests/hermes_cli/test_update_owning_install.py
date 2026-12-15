"""``hermes update`` from a PM environment's workspace goes to the checkout that owns it (#122627)."""
import subprocess
import sys

import pytest

from hermes_cli.update_owning_install import owning_install_root, retarget_to_owning_install
from pm.environments import install_key


def test_pm_generation_venv_is_owned_by_the_checkout_its_install_key_names(tmp_path, monkeypatch):
    checkout = tmp_path / "hermes-agent"
    (checkout / "hermes_cli").mkdir(parents=True)
    (checkout / "hermes_cli" / "main.py").write_text("", encoding="utf-8")
    state = tmp_path / "installs" / install_key(checkout)
    generation = state / "environments" / "0123abcd"
    (generation / "venv").mkdir(parents=True)
    workspace = generation / "workspace"
    (workspace / "hermes_cli").mkdir(parents=True)
    (workspace / "hermes_cli" / "main.py").write_text("", encoding="utf-8")
    (state / "inputs").mkdir()
    record = state / "inputs" / ".project-root"
    record.write_text(str(checkout), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(generation / "venv"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    monkeypatch.delenv("PYTHONPATH", raising=False)

    assert owning_install_root(workspace) == checkout.resolve()

    record.write_text(str(tmp_path / "elsewhere"), encoding="utf-8")  # not the path the key hashes
    assert owning_install_root(workspace) is None


def _redirected_install(tmp_path, monkeypatch):
    """A checkout whose in-tree venv this process pretends to run on, plus a foreign project root."""
    checkout = tmp_path / "app-install"
    (checkout / "hermes_cli").mkdir(parents=True)
    (checkout / "hermes_cli" / "main.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(checkout / ".venv"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return checkout


def test_retarget_homes_a_cli_dispatched_update_to_the_owning_install(tmp_path, monkeypatch):
    checkout = _redirected_install(tmp_path, monkeypatch)
    calls = []

    def fake_call(command, *args, **kwargs):
        calls.append((command, args, kwargs))
        return 0

    monkeypatch.setattr(subprocess, "call", fake_call)
    with pytest.raises(SystemExit) as error:
        retarget_to_owning_install(tmp_path / "foreign-tree", cli_command="update")
    assert error.value.code == 0
    assert len(calls) == 1
    command, _args, kwargs = calls[0]
    assert command[:3] == [sys.executable, "-m", "hermes_cli.main"]
    assert kwargs["cwd"] == checkout.resolve()
    assert kwargs["env"]["PYTHONPATH"] == str(checkout.resolve())


def test_retarget_never_fires_outside_update_cli_dispatch(tmp_path, monkeypatch):
    """A process that was not dispatched to ``hermes update`` must never be re-execed.

    The update test family patches ``cli_main.PROJECT_ROOT`` to a fake install while the
    pytest process runs on a real venv elsewhere. That is exactly the redirect shape the
    retarget matches, so an in-process ``cmd_update`` test re-executed the WHOLE pytest
    argv as a CLI command — a real update mid-suite, with a uv child OOM-killed in the
    worker memcg and the canonical clone's venv redirected (t_2ffaf1ac). Only the
    argparse dispatch of the ``update`` subcommand may retarget.
    """
    _redirected_install(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda *a, **k: calls.append((a, k)) or 0)
    retarget_to_owning_install(tmp_path / "foreign-tree")  # test/legacy call: no dispatch marker
    retarget_to_owning_install(tmp_path / "foreign-tree", cli_command="gateway")  # a different command
    assert calls == []  # no child spawned, no SystemExit
