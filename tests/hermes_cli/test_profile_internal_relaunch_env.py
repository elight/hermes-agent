"""Internal Hermes-to-Hermes relaunches carry their profile, not their session (t_2e83bf2b).

The fix for "plain `hermes` inherits the launching session's profile" teaches the CLI
startup gate to treat a session-marker-bearing ``HERMES_HOME`` as inherited residue and
scrub it. These tests pin the other half of the contract: relaunches that carry their
profile THROUGH ``HERMES_HOME`` on purpose — the detached ``/restart`` watcher of a
named standalone gateway (``gateway/run_shutdown.py``), the ``/update`` helper
(``gateway/slash_commands.py``), and the in-place ``relaunch()`` — ship a marker-FREE
env so the pin reads as trusted, exactly like a unit file or wrapper script (#22502).
Without the strip, ``/restart`` on alice's standalone gateway restarted the DEFAULT
profile's gateway instead, and ``/update`` updated the wrong install.

The third group proves the ``tui_gateway`` ``cli.exec`` verdict: a desktop-routed CLI
child runs as the default profile under the new doctrine, and that is safe because
``profile <verb> <name>`` operands resolve through the profiles root anchored to the
hermes ROOT (``hermes_cli/profiles.py::_get_profiles_root``), and explicit
``--profile <name>`` argv selectors win outright.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

INHERITED_SESSION_MARKERS = (
    "HERMES_SESSION_ID",
    "HERMES_GATEWAY_SESSION",
    "HERMES_KANBAN_TASK",
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_CRON_SESSION",
)

_HOST_RESIDUE = (
    "HERMES_SUPERVISED_CHILD", "HERMES_S6_SUPERVISED_CHILD", "INVOCATION_ID",
    "HERMES_GATEWAY_EXTERNAL_SUPERVISOR", "HERMES_GATEWAY_PROFILE_PIN",
    "HERMES_PROFILE", "HERMES_PROFILE_NAME", *INHERITED_SESSION_MARKERS,
)


@pytest.fixture(autouse=True)
def _platform_home(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants._get_platform_default_hermes_home", lambda: tmp_path / ".hermes")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def _prepare_profile_home(tmp_path, monkeypatch, name="alice"):
    """A named standalone profile + a scrubbed process env shaped like that gateway's
    own shell AFTER a turn (HERMES_HOME pinned to it, session markers mirrored)."""
    root = tmp_path / ".hermes"
    home = root / "profiles" / name
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    for var in _HOST_RESIDUE:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", name)
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-abc")   # mirrored by a gateway turn
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")     # set by _enable_gateway_prompts
    return root, home


def _resolve_with_gate(monkeypatch, child_env, argv):
    """Run ``_apply_profile_override`` exactly as the relaunched child would see it:
    the child's env block IS its os.environ. Returns the settled HERMES_HOME."""
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(child_env)
        monkeypatch.setattr(sys, "argv", argv)
        from hermes_cli.main import _apply_profile_override
        _apply_profile_override()
        return os.environ.get("HERMES_HOME")
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_restart_watcher_env_carries_a_trusted_profile_pin(tmp_path, monkeypatch):
    """A named standalone gateway's detached restart watcher must relaunch ITS profile.

    Builds the real ``_restart_watcher_env()`` with a bound session id in the gateway
    env (the reviewer's probe shape) and feeds the result to the CLI gate with argv
    ``gateway restart`` (no -p): the watcher must be marker-free so the exported home
    reads as a trusted pin, resolving back to the named profile, not the default root.
    ``restart_when_idle`` funnels through the same spawn, so this covers it too.
    """
    _root, home = _prepare_profile_home(tmp_path, monkeypatch)

    from gateway.run_shutdown import GatewayShutdownMixin
    watcher_env = GatewayShutdownMixin._restart_watcher_env()

    assert watcher_env.get("HERMES_HOME") == str(home)
    leaked = {k: watcher_env[k] for k in INHERITED_SESSION_MARKERS if watcher_env.get(k)}
    assert not leaked, f"session markers must not ride into the restart relaunch: {leaked}"
    # Identity travels with an intentional pin — the watcher stays labelled alice.
    assert watcher_env.get("HERMES_PROFILE") == "alice"

    settled = _resolve_with_gate(monkeypatch, watcher_env, ["hermes", "gateway", "restart"])
    assert settled == str(home), (
        f"`hermes gateway restart` must relaunch the profile that armed the watcher; "
        f"resolved to {settled!r} (expected {str(home)!r})"
    )


def test_update_helper_env_carries_a_trusted_profile_pin(tmp_path, monkeypatch):
    """`/update` on a named standalone gateway must update THAT profile's install.

    ``_spawn_detached_update`` re-execs ``hermes update --gateway`` with no ``-p``; the
    child env must arrive marker-free so the exported profile home is a trusted pin."""
    _root, home = _prepare_profile_home(tmp_path, monkeypatch)

    import subprocess
    captured: dict = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    from gateway.slash_commands import _spawn_detached_update
    _spawn_detached_update(["hermes"], tmp_path / "update.log", tmp_path / "update.exit")

    assert "env" in captured, "the update spawn must pass an explicit env block"
    child_env = captured["env"]
    assert child_env.get("HERMES_HOME") == str(home)
    leaked = {k: child_env[k] for k in INHERITED_SESSION_MARKERS if child_env.get(k)}
    assert not leaked, f"session markers must not ride into the update helper: {leaked}"

    settled = _resolve_with_gate(monkeypatch, child_env, ["hermes", "update", "--gateway"])
    assert settled == str(home)


def test_relaunch_carries_the_settled_profile_not_the_session(tmp_path, monkeypatch):
    """``relaunch(preserve_inherited=False)`` drops ``-p`` from argv on purpose; the
    run's settled identity must survive in a marker-free env instead of being scrubbed
    back to the default tree by the startup gate."""
    _root, home = _prepare_profile_home(tmp_path, monkeypatch)

    captured: dict = {}

    def fake_execvp(path, argv):
        captured.update(path=path, argv=list(argv), env=dict(os.environ))
        raise SystemExit(0)

    monkeypatch.setattr(os, "execvp", fake_execvp)
    monkeypatch.setattr(os, "execve", fake_execvp)  # fail-loud either way on regression
    monkeypatch.setattr("hermes_cli.cpu_profile.write_cpu_profile", lambda: None)
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_startup.mark_in_place_relaunch", lambda: None)
    monkeypatch.setattr("hermes_cli.terminal_notify.restore_osc7577_token", lambda: None)

    from hermes_cli.relaunch import relaunch
    with pytest.raises(SystemExit):
        relaunch(["update"], preserve_inherited=False, original_argv=["-p", "alice", "--tui"])

    assert captured["argv"][-1] == "update"
    leaked = {k: captured["env"][k] for k in INHERITED_SESSION_MARKERS if captured["env"].get(k)}
    assert not leaked, f"relaunch is a fresh run of this profile, not of the session: {leaked}"
    settled = _resolve_with_gate(monkeypatch, captured["env"], ["hermes", "update"])
    assert settled == str(home)


def test_cli_exec_named_operand_hits_the_named_profile(tmp_path, monkeypatch):
    """cli.exec verdict proof: the desktop-routed child runs as DEFAULT (doctrine) and
    still operates on the named profile — ``profile`` operands resolve through the
    profiles root anchored to the hermes root, never through the run's own home."""
    root, _home = _prepare_profile_home(tmp_path, monkeypatch, name="backend")
    worker = root / "profiles" / "worker"
    worker.mkdir(parents=True, exist_ok=True)
    (worker / "config.yaml").write_text("{}\n", encoding="utf-8")

    child_env = dict(os.environ)
    settled = _resolve_with_gate(
        monkeypatch, child_env, ["hermes", "profile", "describe", "worker", "--text", "x"])
    assert settled in (None, ""), "the cli.exec child runs as the default profile"
    from hermes_cli.profiles import get_profile_dir
    assert get_profile_dir("worker").resolve() == worker.resolve()

    # And the explicit-selector desktop shape is decided by argv, marker env or not.
    settled = _resolve_with_gate(
        monkeypatch, child_env, ["hermes", "--profile", "worker", "config", "unset", "model"])
    assert settled == str(worker)


def test_pinned_predicate_is_pure_and_scrub_is_self_gating(tmp_path, monkeypatch):
    """Command/query separation: the query never touches the env; only the scrub acts,
    and only on genuine inherited profile residue."""
    _root, home = _prepare_profile_home(tmp_path, monkeypatch)
    from hermes_cli._startup_fast import exported_profile_home_is_pinned, scrub_inherited_profile_export

    before = {k: os.environ.get(k) for k in ("HERMES_HOME", "HERMES_PROFILE", "HERMES_PROFILE_NAME")}
    assert exported_profile_home_is_pinned() is False          # markers => inherited
    after = {k: os.environ.get(k) for k in before}
    assert after == before, "the predicate must not mutate os.environ"

    scrub_inherited_profile_export()
    assert not os.environ.get("HERMES_HOME")
    assert not os.environ.get("HERMES_PROFILE")

    # Marker-free pin: the scrub is a no-op (the #22502 contract stays intact).
    monkeypatch.setenv("HERMES_HOME", str(home))
    for marker in INHERITED_SESSION_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    assert exported_profile_home_is_pinned() is True
    scrub_inherited_profile_export()
    assert os.environ.get("HERMES_HOME") == str(home)
