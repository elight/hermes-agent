"""One persistently-failing optional platform must not hold worker admission hostage.

t_fcc0463e (2026-11-19): the host rebooted with 14 platforms and matrix down (homeserver
moved; every login 429'd). The gateway never published READY — clients saw
``starting: deadline`` and every kanban worker died on
``Kanban owner refused: Kanban owner silent for 300s: Gateway starting: deadline``
for 5 h 34 m. Fleet lanes were dead all day on ONE optional channel.

The repair (bounded cold-start connects, retryable failures handed to the reconnect
watcher, degraded-not-started boot) is pinned from both ends here: startup completes
with the platform still failed, the watcher owns it, and the very next READY
publication — the admission gate every client's ``attachable()`` reads — opens while
that platform is still in the queue.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.run import GatewayRunner
from gateway.run_runtime import publish_gateway_runtime_ready
from gateway.status import read_runtime_status
from hermes_cli.gateway_client import GatewayUnavailableError
from hermes_cli.gateway_runtime import GatewayDiscovery, GatewayEndpoint, attachable


class _AlwaysRefusedAdapter(BasePlatformAdapter):
    """A matrix-shaped permanent failure: connect returns False with a RETRYABLE fatal
    error (429 Too Many Requests). The reconnect watcher owns it from then on."""

    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.DISCORD)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._set_fatal_error("too_many_requests", "429 Too Many Requests", retryable=True)
        return False

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        raise NotImplementedError

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


class _HealthyAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        raise NotImplementedError

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


@pytest.mark.asyncio
async def test_one_failed_optional_platform_leaves_admission_open(monkeypatch, tmp_path):
    """One platform down → admission open: start() completes, the failed platform stays
    in the reconnect watcher, and READY publishes anyway — the state a client's
    attachable() admits on. A regression to the 2026-11-19 hostage boot fails here."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(enabled=True, token="***"),
            Platform.DISCORD: PlatformConfig(enabled=True, token="***"),
        },
        sessions_dir=tmp_path / "sessions",
    )
    runner = GatewayRunner(config)
    monkeypatch.setattr(
        runner, "_create_adapter",
        lambda platform, platform_config: (
            _AlwaysRefusedAdapter() if platform is Platform.DISCORD else _HealthyAdapter()
        ),
    )

    async def _no_secondary_profiles():
        return 0

    monkeypatch.setattr(runner, "_start_secondary_profile_adapters", _no_secondary_profiles)

    # Startup must COMPLETE — not wait on the failing platform's next dial.
    assert await runner.start() is True

    # The failed optional platform sits in the reconnection watcher, surfaced as health.
    assert list(runner._failed_platforms) == [Platform.DISCORD]
    platform_status = read_runtime_status()["platforms"]["discord"]
    assert platform_status["state"] == "retrying"

    # And admission opens while it is still queued: exactly what run_bootstrap does after
    # start() — publish READY — must not be gated on the failed platform.
    runner.session_runtime_descriptor = {
        "instance_id": "test", "runtime_protocol": 1,
        "state": "starting", "capabilities": [], "served_profiles": [],
    }
    pend = asyncio.ensure_future(asyncio.Event().wait())
    runner.session_api = SimpleNamespace(task=pend)
    try:
        publish_gateway_runtime_ready(runner)
        assert runner.session_runtime_descriptor["state"] == "ready"
        assert "session-authority-v1" in runner.session_runtime_descriptor["capabilities"]
        # A client's verdict of this descriptor admits: this is the gate whose refusal
        # ("Gateway starting: deadline") killed every worker for 5.5 h.
        endpoint = GatewayEndpoint(
            profile_id="default", instance_id="test", authority_epoch=1,
            runtime_protocol=1, api_origin="http://localhost", supervisor="none",
            capabilities=frozenset(),
        )
        assert attachable(GatewayDiscovery("ready", endpoint=endpoint)) is True
        # ...while the failed platform has NOT left the watcher.
        assert list(runner._failed_platforms) == [Platform.DISCORD]
    finally:
        pend.cancel()
        # The stub answers publish's readiness check only; the real stop path owns a
        # uvicorn handle, so hand it back the no-session-API shape the fast tests use.
        runner.session_api = None
        await runner.stop()
