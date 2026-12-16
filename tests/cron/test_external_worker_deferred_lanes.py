"""The worker defers plugin discovery to what the payload actually needs (t_3adfb2f2).

``_run_external_worker_payload`` used to boot the FULL plugin system on every fire —
measured ~2.3 CPU-s warm self per script watchdog tick, the single biggest slice of the
~4.8 CPU-s boot ops measured (t_5c933c22) — plus a ~2.5 CPU-s ``gateway.run_startup``
import for hook registration whose real cost is the gateway monolith behind a mixin class.

Neither may simply be dropped: #121929 (plugin-registered secret sources must hydrate) and
#131764 (config-declared hooks must register) pin both behaviours. The deferral is
therefore conditional and the registration moves to a lean module:

* discovery runs when the OWNING profile's config enables a secret source the builtin
  registry cannot answer — those only exist via ``ctx.register_secret_source()``;
* the standalone delivery lane already discovers on demand (gateway/outbound/send.py);
* hook registration runs from ``agent.config_hooks`` (same body, no gateway import).
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Launch home without config; profile home configured per-test via ``shape``."""
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    profile = tmp_path / "profile"
    profile.mkdir()
    yield launch, profile
    from agent.secret_sources import registry
    from hermes_cli.env_loader import reset_secret_source_cache
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    registry._reset_registry_for_tests()
    reset_secret_source_cache()
    _reset_plugin_managers_for_tests()


def _payload(tmp_path, profile):
    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps({"job": {"id": "job-1", "execution_id": "exec-1",
                            "no_agent": True, "script": "noop.py"},
                    "profile_home": str(profile), "multiplex_active": False}),
        encoding="utf-8",
    )
    return payload


def _run_worker_payload(scheduler, payload, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "cron.executions.adopt_claimed_execution",
        lambda execution_id: {"id": execution_id, "status": "running"},
    )
    monkeypatch.setattr(scheduler, "run_one_job", lambda *a, **k: True)
    return scheduler._run_external_worker_payload(payload, tmp_path / "exec-1.ready")


def test_no_configured_secret_sources_skips_plugin_discovery(homes, tmp_path, monkeypatch):
    """The fleet case: watchdog profiles without ``secrets:`` never see a plugin-provided
    name, so discovery would hydrate exactly nothing while costing ~2.3 CPU-s per fire."""
    from cron import scheduler
    from hermes_cli import plugins

    _launch, profile = homes
    (profile / "config.yaml").write_text("model: test-model\n", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(plugins, "discover_plugins", lambda *a, **k: calls.append("discover"))

    assert _run_worker_payload(scheduler, _payload(tmp_path, profile), tmp_path, monkeypatch) is True
    assert calls == [], "script-only fire with no secrets config must not boot the plugin system"


def test_builtin_only_secret_config_skips_plugin_discovery(homes, tmp_path, monkeypatch):
    """A builtin-only ``secrets.sources`` list hydrates fully from the builtin registry;
    discovery would register nothing new."""
    from cron import scheduler
    from hermes_cli import plugins

    _launch, profile = homes
    (profile / "config.yaml").write_text(
        "secrets:\n  sources: [command]\n  command:\n    enabled: true\n",
        encoding="utf-8",
    )
    calls: list[str] = []
    monkeypatch.setattr(plugins, "discover_plugins", lambda *a, **k: calls.append("discover"))
    hydrated: list[str] = []
    from hermes_cli import env_loader

    monkeypatch.setattr(
        env_loader, "hydrate_profile_secret_sources",
        lambda home: hydrated.append(str(home)) or {},
    )

    assert _run_worker_payload(scheduler, _payload(tmp_path, profile), tmp_path, monkeypatch) is True
    assert calls == []
    assert hydrated == [str(profile)], "hydrate must still run: builtin sources resolve from it"


def test_plugin_secret_source_config_discovers_before_hydrate(homes, tmp_path, monkeypatch):
    """#121929 preserved: a name the builtin registry cannot answer means a plugin source —
    discovery MUST run, and before hydration."""
    from cron import scheduler
    from hermes_cli import plugins

    _launch, profile = homes
    (profile / "config.yaml").write_text(
        "secrets:\n  sources: [testvault]\n  testvault:\n    enabled: true\n",
        encoding="utf-8",
    )
    events: list[str] = []
    monkeypatch.setattr(plugins, "discover_plugins", lambda *a, **k: events.append("discover"))
    from hermes_cli import env_loader

    monkeypatch.setattr(
        env_loader, "hydrate_profile_secret_sources",
        lambda home: events.append("hydrate") or {},
    )

    assert _run_worker_payload(scheduler, _payload(tmp_path, profile), tmp_path, monkeypatch) is True
    assert events == ["discover", "hydrate"], events


def test_worker_lane_does_not_import_gateway_run_startup(tmp_path):
    """The lean hook-registration module must not drag the gateway startup monolith
    (~2.5 CPU-s warm, t_3adfb2f2) into the worker's import set."""
    out = __import__("subprocess").run(
        [__import__("sys").executable, "-c",
         "import json; import agent.config_hooks;"
         "print(json.dumps('gateway.run_startup' in __import__('sys').modules))"],
        capture_output=True, text=True, timeout=120, check=False,
        cwd=str(__import__("pathlib").Path(__file__).resolve().parents[2]),
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) is False, (
        "agent.config_hooks must not import gateway.run_startup"
    )
