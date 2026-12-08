"""What a served profile's rescan reports about its adapters, and what it may touch.

A profile that writes its own ``config.yaml``/``.env`` mid-turn (routine for agents doing ops work)
fires the multiplex rescan. The rescan's log line used to print the number of adapters *that call*
newly connected, so a benign write — a key no platform owns — printed::

    [MULTIPLEX] Re-scanned profile 'code-monkey' after config/.env change (0 adapter(s) connected)

while the profile's Matrix socket was up and delivering the whole time (measured on the hermes box,
2026-12-07 07:28:05: the profile's own traffic continues at 07:36:16 and 07:41:55, and no
``matrix stopped``/``matrix restarting`` line exists in that window). An operator reading ``0``
diagnosed a dropped socket that had not dropped. The line must report the profile's LIVE adapters.

These drive the real ``reconcile_served_profiles`` → ``_start_one_profile_adapters`` path (real build
prints, real ``plan_platform_changes``, real retire), with only the leaf edges stubbed: config load,
adapter creation, and connect.
"""
import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.run_profile_reconcile import profile_serve_signature

_RECONCILE_LOGGER = "gateway.run_profile_reconcile"


class _Adapter:
    """Minimal secondary adapter: enough for claims, teardown, and the wiring the runner installs."""

    platform = Platform.DISCORD

    def __init__(self, token):
        self.token = token
        self.config = PlatformConfig(enabled=True, token=token)
        self.connected = False
        self.disconnected = False
        self.cancelled = False

    async def disconnect(self):
        self.disconnected = True

    async def cancel_background_tasks(self):
        self.cancelled = True

    def set_message_handler(self, handler):
        pass

    def set_fatal_error_handler(self, handler):
        pass

    def set_session_store(self, store):
        pass

    def set_busy_session_handler(self, handler):
        pass

    def set_topic_recovery_fn(self, handler):
        pass

    def set_topic_transfer_fn(self, handler):
        pass

    def set_authorization_check(self, handler):
        pass

    def set_platform_event_handler(self, handler):
        pass


def _mkprofile(home, name, env=""):
    d = home / "profiles" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text("model: {default: m}\n", encoding="utf-8")
    (d / ".env").write_text(env, encoding="utf-8")
    return d


def _runner(tmp_path, monkeypatch, built):
    """A multiplexing runner whose REAL secondary start path runs: only config load, adapter
    creation, and connect are stubbed, so the rescan's plan (keep / restart / stop) is the
    production one."""
    import gateway.run as gateway_run

    home = tmp_path / ".hermes"
    (home / "profiles").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    @contextmanager
    def _no_scope(profile_home, *args, **kwargs):
        yield

    def _load_config():
        # The profile's .env is the credential layer, exactly as production reads it.
        token = ""
        env_path = Path(profile_home_of[0]) / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "DISCORD_BOT_TOKEN":
                    token = value.strip()
        return GatewayConfig(multiplex_profiles=True,
                             platforms={Platform.DISCORD: PlatformConfig(enabled=True, token=token)})

    profile_home_of = [home / "profiles" / "unused"]

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner.session_authorities = None  # adapters-only runner: no per-profile session authority
    runner._running = True
    runner._primary_profile_name = "default"
    runner.adapters = {}
    runner._profile_adapters = {}
    runner._profile_failed_platforms = {}
    runner._failed_platforms = {}
    runner._agent_cache = {}
    runner._agent_cache_lock = None
    runner.pairing_store = None
    runner.pairing_stores = {}
    runner.session_store = object()
    runner._handle_active_session_busy_message = object()
    runner._recover_telegram_topic_thread_id = object()
    runner._snapshot_running_agents = dict
    runner._get_cached_session_source = lambda session_key: None
    runner._bind_voice_input_callback = lambda adapter: None
    runner._evict_cached_agent = lambda session_key, **_kw: None
    runner._adapter_disconnect_timeout_secs = lambda: 0.5
    runner._adapter_credential_fingerprint = lambda adapter: getattr(adapter, "token", None)
    runner._snapshot_profile_busy_modes = lambda *a, **k: None
    runner._sync_voice_mode_state_to_adapter = lambda adapter: None
    runner._renew_systemd_boot_during_prep = lambda *a, **k: None
    runner._extend_systemd_boot_for = lambda platform: None
    runner._make_adapter_auth_check = lambda platform, profile_name=None: (lambda *a, **k: True)
    runner.session_runtime_descriptor = {"state": "ready", "served_profiles": [], "capabilities": []}
    runner.session_ticket_store = None

    def _create_adapter(platform, platform_config):
        adapter = _Adapter(platform_config.token)
        built.append(adapter)
        return adapter

    async def _connect(adapter, platform):
        adapter.connected = True
        return True

    async def _load_secondary_profile_config(profile_name, profile_home):
        profile_home_of[0] = Path(profile_home)
        return _load_config()

    monkeypatch.setattr(gateway_run, "_profile_runtime_scope", _no_scope)
    monkeypatch.setattr(gateway_run, "_platform_has_bot_credential", lambda p, c: bool(c.token))
    monkeypatch.setattr(runner, "_create_adapter", _create_adapter)
    monkeypatch.setattr(runner, "_connect_initial_adapter_with_timeout", _connect)
    monkeypatch.setattr(runner, "_load_secondary_profile_config", _load_secondary_profile_config)
    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", lambda home: {})
    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", lambda home, **kw: [])
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    # ``platform_build_print`` reads the registry under the manager's discovery lock; this runner
    # never ran plugin discovery, so hand it a lock holder rather than a half-loaded plugin system.
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager",
                        lambda: SimpleNamespace(_discovery_lock=threading.Lock()))
    monkeypatch.setattr(runner, "_subscribe_plugin_rewire", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_register_config_hooks", lambda *a, **k: None)
    return runner, home


def _boot(runner, home):
    """What ``start_gateway`` does before the runner exists: reserve every profile that exists now."""
    from gateway.run import _multiplex_profile_homes
    from gateway.runtime_ownership import process_ownership
    boot_set = _multiplex_profile_homes(runner.config)
    process_ownership.reserve([h for _n, h in boot_set])
    runner.config._runtime_profile_homes = tuple(boot_set)


@pytest.fixture(autouse=True)
def _release_reservations():
    from gateway.runtime_ownership import process_ownership
    yield
    for reserved in process_ownership.homes:
        process_ownership.release(reserved)


def _rescan_line(caplog, profile_name):
    lines = [r.getMessage() for r in caplog.records
             if r.name == _RECONCILE_LOGGER and "Re-scanned profile" in r.getMessage()
             and f"'{profile_name}'" in r.getMessage()]
    assert len(lines) == 1, lines
    return lines[0]


@pytest.mark.asyncio
async def test_benign_env_write_keeps_the_live_adapter_and_reports_it(tmp_path, monkeypatch, caplog):
    """A key no platform owns must not touch the socket, and the line must say so truthfully.

    This is the production shape: an append of ``HINDSIGHT_RECALL_INDICATOR`` to a served profile's
    ``.env``. The rescan fires (the file digest changed), the platform's build print does not, so
    nothing is retired — and the line used to print ``0 adapter(s) connected`` anyway.
    """
    built = []
    runner, home = _runner(tmp_path, monkeypatch, built)
    gamma = _mkprofile(home, "gamma", "DISCORD_BOT_TOKEN=gamma-token\n")
    caplog.set_level(logging.INFO, logger=_RECONCILE_LOGGER)
    async with _served(runner, home, built):
        live = runner._profile_adapters["gamma"][Platform.DISCORD]

        (gamma / ".env").write_text(
            "DISCORD_BOT_TOKEN=gamma-token\nHINDSIGHT_RECALL_INDICATOR=1\n", encoding="utf-8")
        result = await runner.reconcile_served_profiles()

        assert result["rescanned"] == ["gamma"], result
        # Nothing was rebuilt: the same adapter object, never disconnected, still the only build.
        assert runner._profile_adapters["gamma"][Platform.DISCORD] is live
        assert live.disconnected is False
        assert len(built) == 1, [a.token for a in built]
        # The truthful count: one live adapter, not the zero this call newly connected.
        assert "1 adapter(s) connected" in _rescan_line(caplog, "gamma")


@pytest.mark.asyncio
async def test_changed_credential_rebuilds_and_reports_the_new_adapter(tmp_path, monkeypatch, caplog):
    """The other half of the acceptance: a credential that DID change retires the old adapter and
    serves a live one, and the count still describes what is running (one, not zero, not two)."""
    built = []
    runner, home = _runner(tmp_path, monkeypatch, built)
    gamma = _mkprofile(home, "gamma", "DISCORD_BOT_TOKEN=gamma-token\n")
    caplog.set_level(logging.INFO, logger=_RECONCILE_LOGGER)
    async with _served(runner, home, built):
        stale = runner._profile_adapters["gamma"][Platform.DISCORD]

        (gamma / ".env").write_text("DISCORD_BOT_TOKEN=gamma-token-rotated\n", encoding="utf-8")
        result = await runner.reconcile_served_profiles()

        assert result["rescanned"] == ["gamma"], result
        fresh = runner._profile_adapters["gamma"][Platform.DISCORD]
        assert fresh is not stale, "the rotated credential must not keep the stale adapter"
        assert stale.disconnected is True
        assert fresh.connected is True and fresh.disconnected is False
        assert len(built) == 2, [a.token for a in built]
        assert "1 adapter(s) connected" in _rescan_line(caplog, "gamma")


@pytest.mark.asyncio
async def test_removed_credential_reports_zero_because_it_is_zero(tmp_path, monkeypatch, caplog):
    """Guards the count against being a constant: with the credential gone the platform really is
    down, and that — and only that — is when the line may read zero."""
    built = []
    runner, home = _runner(tmp_path, monkeypatch, built)
    gamma = _mkprofile(home, "gamma", "DISCORD_BOT_TOKEN=gamma-token\n")
    caplog.set_level(logging.INFO, logger=_RECONCILE_LOGGER)
    async with _served(runner, home, built):
        stale = runner._profile_adapters["gamma"][Platform.DISCORD]

        (gamma / ".env").write_text("", encoding="utf-8")
        result = await runner.reconcile_served_profiles()

        assert result["rescanned"] == ["gamma"], result
        assert stale.disconnected is True
        assert Platform.DISCORD not in runner._profile_adapters.get("gamma", {})
        assert "0 adapter(s) connected" in _rescan_line(caplog, "gamma")


@pytest.mark.asyncio
async def test_failed_rebuild_reports_zero_while_a_retry_is_queued(tmp_path, monkeypatch, caplog):
    """``connected`` means connected: a rebuild that could not connect reports zero even with a retry
    pending. Padding the count with a queued reconnect would be the same lie in the other direction."""
    built = []
    runner, home = _runner(tmp_path, monkeypatch, built)
    gamma = _mkprofile(home, "gamma", "DISCORD_BOT_TOKEN=gamma-token\n")
    queued = []
    monkeypatch.setattr(runner, "_schedule_secondary_profile_startup_reconnect",
                        lambda profile_name, platform, adapter=None: queued.append((profile_name, platform)))

    async def _refuse(adapter, platform):
        return False  # the rebuild's connect fails

    caplog.set_level(logging.INFO, logger=_RECONCILE_LOGGER)
    async with _served(runner, home, built):
        stale = runner._profile_adapters["gamma"][Platform.DISCORD]
        monkeypatch.setattr(runner, "_connect_initial_adapter_with_timeout", _refuse)

        (gamma / ".env").write_text("DISCORD_BOT_TOKEN=gamma-token-rotated\n", encoding="utf-8")
        result = await runner.reconcile_served_profiles()

        assert result["rescanned"] == ["gamma"], result
        assert stale.disconnected is True
        assert Platform.DISCORD not in runner._profile_adapters.get("gamma", {})
        assert queued == [("gamma", Platform.DISCORD)], "a retry must be owed, or zero means given-up"
        assert "0 adapter(s) connected" in _rescan_line(caplog, "gamma")


@pytest.mark.asyncio
async def test_rescan_signature_covers_a_benign_write(tmp_path, monkeypatch):
    """Premise check for the tests above: the benign append really is a signature change, so the
    rescan under test is the one the production log shows (not a no-op that skipped the log line)."""
    built = []
    runner, home = _runner(tmp_path, monkeypatch, built)
    gamma = _mkprofile(home, "gamma", "DISCORD_BOT_TOKEN=gamma-token\n")
    async with _served(runner, home, built):
        before = profile_serve_signature(gamma)
        (gamma / ".env").write_text(
            "DISCORD_BOT_TOKEN=gamma-token\nHINDSIGHT_RECALL_INDICATOR=1\n", encoding="utf-8")
        assert profile_serve_signature(gamma) != before
        assert profile_serve_signature(gamma) != runner._served_profile_signatures["gamma"]


def _served(runner, home, built):
    """Boot + first start as an async context manager (releases the served set for the next test)."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _ctx():
        from unittest.mock import patch
        with patch("hermes_cli.profiles.get_active_profile_name", return_value="default"):
            _boot(runner, home)
            await runner._start_secondary_profile_adapters()
            assert runner._profile_adapters["gamma"][Platform.DISCORD] is built[-1]
            yield

    return _ctx()
