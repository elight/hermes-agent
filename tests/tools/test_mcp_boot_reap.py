"""Boot-discovery storm / leaked-stdio-child contracts (t_6e9db496).

Three mechanisms, one file:

1. ``recycle_stdio_servers()`` latches a FORCED recycle on every connected stdio
   server so the gateway can reap the npm/node children that boot discovery
   spawned (they otherwise sit resident for the life of the gateway — 13 leaked
   processes 2h16m post-boot in the incident). Forced recycle reuses the idle/
   lifetime recycle semantics: tools stay registered, the child dies, the first
   real call reconnects.
2. ``mcp.lazy_stdio_bootstrap`` (default ON) lets a stdio server with NO explicit
   ``lazy`` key register from the per-profile schema cache when the cache is warm,
   so a restart does not re-boot every npm pair serially at all. Cache miss still
   boots eagerly (and writes the cache for next boot). HTTP servers never take the
   default — they cost no child process.
3. The recycled-wake wait honours the server's own ``connect_timeout`` (floored at
   the historical 15 s, capped at 60 s) instead of a fixed 15 s, so a reaped
   npm server whose cold boot measured 10.6-11.8 s (and up to its configured 180 s
   for karakeep) does not fail the first call after a reap.
"""

import asyncio
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tools.mcp_tool as mcp
from tools import mcp_tool_discovery as _discovery
from tools import mcp_tool_lifecycle as _lifecycle
from tools.mcp_tool import MCPServerTask


@pytest.fixture(autouse=True)
def _reset_mcp_state():
    # Snapshot every global the registration/recycle paths touch: tests that
    # register "rea" from cache must not hand its lazy state to the next test.
    registries = (
        "_servers", "_lazy_server_configs", "_lazy_server_fingerprints",
        "_lazy_server_tool_names", "_server_connect_errors",
        "_server_scope_keys", "_server_tool_scopes",
    )
    sets = ("_server_connecting",)
    saved = {name: dict(getattr(mcp, name)) for name in registries}
    saved_sets = {name: set(getattr(mcp, name)) for name in sets}
    yield
    for name in registries:
        target = getattr(mcp, name)
        target.clear()
        target.update(saved[name])
    for name in sets:
        target = getattr(mcp, name)
        target.clear()
        target.update(saved_sets[name])


def _stdio_server(name="rea", *, session=True, **cfg_extra):
    srv = MCPServerTask(name)
    srv._config = {"command": "npx", "args": ["-y", "rea-agents"], **cfg_extra}
    srv.session = object() if session else None
    return srv


def _http_server(name="ha"):
    srv = MCPServerTask(name)
    srv._config = {"url": "https://example.invalid/mcp"}
    srv.session = object()
    return srv


class TestForcedRecycleLatch:
    def test_recycle_stdio_servers_latches_connected_stdio_only(self):
        live_stdio = _stdio_server("rea")
        http = _http_server("ha")
        dormant = _stdio_server("karakeep", session=False)
        mcp._servers[("scope", "rea")] = live_stdio
        mcp._servers[("scope", "ha")] = http
        mcp._servers[("scope", "karakeep")] = dormant

        _lifecycle.recycle_stdio_servers(reason="post_discovery_reap")

        assert live_stdio._force_recycle_reason == "post_discovery_reap"
        assert live_stdio._recycle_request_event.is_set()
        assert http._force_recycle_reason is None
        assert not http._recycle_request_event.is_set()
        assert dormant._force_recycle_reason is None

    def test_forced_deadline_is_prepended_and_wins(self):
        srv = _stdio_server("rea")
        srv._lifecycle_started_at = time.monotonic()
        srv._max_lifetime_seconds = 3600.0  # a long way off
        srv._force_recycle_reason = "post_discovery_reap"

        deadlines = srv._stdio_recycle_deadlines()
        assert deadlines[0] == (0.0, "post_discovery_reap")
        assert srv._stdio_recycle_reason() == "post_discovery_reap"

    def test_forced_deadline_hidden_while_rpc_in_flight(self):
        # A reap must never cut an in-flight tool call; the existing RPC-lock
        # hiding of recycle deadlines must cover the forced latch too.
        srv = _stdio_server("rea")
        srv._force_recycle_reason = "post_discovery_reap"
        srv._rpc_lock._locked = True
        try:
            assert srv._stdio_recycle_deadlines() == []
            assert srv._stdio_recycle_reason() is None
        finally:
            srv._rpc_lock._locked = False

    def test_recycle_if_due_fires_and_clears_the_latch(self):
        srv = _stdio_server("rea")
        srv.session = object()
        srv._force_recycle_reason = "post_discovery_reap"
        srv._recycle_request_event.set()

        assert srv._recycle_if_due() is True
        assert srv._recycled_reason == "post_discovery_reap"
        assert srv.session is None
        # The latch must not survive into the NEXT session or the wake re-boots
        # straight back into a forced reap.
        assert srv._force_recycle_reason is None
        assert not srv._recycle_request_event.is_set()

    def test_recycle_is_a_noop_without_targets(self):
        assert _lifecycle.recycle_stdio_servers(reason="post_discovery_reap") == 0


class TestLifecycleLoopForcedRecycle:
    def test_forced_recycle_event_wakes_an_idle_stdio_loop(self):
        # A proven stdio session with no keepalive and no configured limits
        # waits with timeout=None; only the recycle event can wake it.
        srv = _stdio_server("rea")
        srv._session_proven = True
        srv._force_recycle_reason = "post_discovery_reap"
        srv._recycle_request_event.set()

        async def run():
            return await asyncio.wait_for(srv._wait_for_lifecycle_event(), timeout=5)

        assert asyncio.run(run()) == "recycle"
        assert srv._recycled_reason == "post_discovery_reap"


class TestBootstrapLazyStdio:
    """``mcp.lazy_stdio_bootstrap`` (default ON) gates lazy registration for
    stdio servers that never set ``lazy`` themselves; cache miss falls back to
    the eager boot (which records the cache for the next boot)."""

    def _cache_hit(self):
        return patch("tools.mcp_schema_cache.config_fingerprint", return_value="fp1"), patch(
            "tools.mcp_schema_cache.get_cached_entry",
            return_value={
                "fingerprint": "fp1",
                "tools": [{
                    "name": "remember",
                    "description": "Remember",
                    "inputSchema": {"type": "object", "properties": {}},
                }],
                "utility_tools": [],
            },
        )

    def test_stdio_server_without_lazy_key_registers_from_cache_by_default(self):
        config = {"rea": {"command": "npx", "args": ["-y", "rea-agents"]}}
        p1, p2 = self._cache_hit()
        with patch("tools.mcp_tool._MCP_AVAILABLE", True), p1, p2, \
             patch("tools.mcp_tool_registration._register_from_cache_sync",
                   return_value=["mcp_rea_remember"]) as mock_register, \
             patch("tools.mcp_tool_discovery._discover_and_register_server",
                   new_callable=AsyncMock) as mock_discover, \
             patch("tools.mcp_tool_loop._ensure_mcp_loop"), \
             patch("tools.mcp_tool_loop._run_on_mcp_loop") as mock_run:

            _discovery.register_mcp_servers(config)

        mock_register.assert_called_once()
        mock_discover.assert_not_called()
        mock_run.assert_not_called()

    def test_http_server_never_takes_the_bootstrap_default(self):
        config = {"ha": {"url": "https://example.invalid/mcp"}}
        with patch("tools.mcp_tool._MCP_AVAILABLE", True), \
             patch("tools.mcp_schema_cache.get_cached_entry") as mock_get, \
             patch("tools.mcp_tool_loop._ensure_mcp_loop"), \
             patch("tools.mcp_tool_loop._run_on_mcp_loop") as mock_run:

            _discovery.register_mcp_servers(config)

        mock_get.assert_not_called()
        mock_run.assert_called_once()

    def test_explicit_lazy_false_overrides_the_bootstrap_default(self):
        config = {"rea": {"command": "npx", "args": [], "lazy": False}}
        with patch("tools.mcp_tool._MCP_AVAILABLE", True), \
             patch("tools.mcp_schema_cache.get_cached_entry") as mock_get, \
             patch("tools.mcp_tool_loop._ensure_mcp_loop"), \
             patch("tools.mcp_tool_loop._run_on_mcp_loop") as mock_run:

            _discovery.register_mcp_servers(config)

        mock_get.assert_not_called()
        mock_run.assert_called_once()

    def test_bootstrap_default_can_be_turned_off_by_config(self):
        config = {"rea": {"command": "npx", "args": []}}
        with patch("tools.mcp_tool._MCP_AVAILABLE", True), \
             patch("hermes_cli.config.load_config",
                   return_value={"mcp": {"lazy_stdio_bootstrap": False}}), \
             patch("tools.mcp_schema_cache.get_cached_entry") as mock_get, \
             patch("tools.mcp_tool_loop._ensure_mcp_loop"), \
             patch("tools.mcp_tool_loop._run_on_mcp_loop") as mock_run:

            _discovery.register_mcp_servers(config)

        mock_get.assert_not_called()
        mock_run.assert_called_once()

    def test_warm_default_but_cold_cache_still_boots_eager(self):
        config = {"rea": {"command": "npx", "args": []}}
        with patch("tools.mcp_tool._MCP_AVAILABLE", True), \
             patch("tools.mcp_schema_cache.config_fingerprint", return_value="fp1"), \
             patch("tools.mcp_schema_cache.get_cached_entry", return_value=None), \
             patch("tools.mcp_tool_loop._ensure_mcp_loop"), \
             patch("tools.mcp_tool_loop._run_on_mcp_loop") as mock_run:

            _discovery.register_mcp_servers(config)

        mock_run.assert_called_once()


class TestRecycledWakeBudget:
    """The lazy-reconnect wait must cover a real npm boot, not a fixed 15 s."""

    def test_floor_is_the_historical_timeout(self):
        srv = _stdio_server("rea")
        assert _discovery._lazy_reconnect_wait_seconds(srv) == mcp._RECYCLED_RECONNECT_TIMEOUT

    def test_server_connect_timeout_raises_the_budget_up_to_the_cap(self):
        srv = _stdio_server("karakeep", connect_timeout=180)
        assert _discovery._lazy_reconnect_wait_seconds(srv) == 60.0

    def test_short_connect_timeout_keeps_the_floor(self):
        srv = _stdio_server("rea", connect_timeout=5)
        assert _discovery._lazy_reconnect_wait_seconds(srv) == mcp._RECYCLED_RECONNECT_TIMEOUT

    def test_garbage_connect_timeout_falls_back_to_floor(self):
        srv = _stdio_server("rea", connect_timeout="soon")
        assert _discovery._lazy_reconnect_wait_seconds(srv) == mcp._RECYCLED_RECONNECT_TIMEOUT


class TestGatewayBootReapWiring:
    """The gateway boot reaps discovery-era stdio children once discovery ends
    (``mcp.reap_stdio_after_discovery``, default ON) — after ALL profile passes,
    so cross-profile adoption could dedupe first."""

    def _run_discovery(self, *, multiplex, profiles=(("alpha", "/h/a"), ("beta", "/h/b")),
                       reap_enabled=True, discover_side_effect=None):
        import gateway.run as grun

        calls = []

        def _discover():
            calls.append("discover")

        if discover_side_effect is not None:
            _discover = discover_side_effect(calls)

        cfg = SimpleNamespace(multiplex_profiles=multiplex)
        # Stub only the outermost seam (recycle_stdio_servers): the real scope and the real
        # config gate run, so the config toggle is exercised, not mocked away.
        with patch("tools.mcp_tool_discovery.discover_mcp_tools", side_effect=_discover), \
             patch("tools.mcp_tool_discovery.reap_stdio_after_discovery_enabled", return_value=reap_enabled), \
             patch("tools.mcp_tool_lifecycle.recycle_stdio_servers",
                   side_effect=lambda *a, **k: (calls.append("reap"), 0)[1]), \
             patch("gateway.run._multiplex_profile_homes", return_value=list(profiles)), \
             patch("gateway.run._profile_runtime_scope", side_effect=lambda home: nullcontext()), \
             patch("hermes_startup_watchdog.report_startup_progress"), \
             patch("tools.mcp_oauth.suppress_interactive_oauth", new=MagicMock()):
            asyncio.run(grun._discover_gateway_mcp_tools(cfg))
        return calls

    def test_single_profile_mode_reaps_after_discovery(self):
        calls = self._run_discovery(multiplex=False)
        assert calls == ["discover", "reap"]

    def test_multiplex_reaps_once_after_every_profile(self):
        calls = self._run_discovery(multiplex=True)
        assert calls.count("reap") == 1
        assert calls[-1] == "reap"
        assert calls.count("discover") == 2

    def test_reap_runs_even_when_a_profile_discovery_fails(self):
        def boom(calls):
            def _f():
                calls.append("discover")
                raise RuntimeError("profile down")
            return _f

        calls = self._run_discovery(multiplex=True, discover_side_effect=boom)
        assert calls[-1] == "reap"
        assert calls.count("discover") == 2

    def test_config_can_disable_the_reap(self):
        calls = self._run_discovery(multiplex=False, reap_enabled=False)
        assert calls == ["discover"]
