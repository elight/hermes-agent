"""Background gateway tasks must not perform warm network lookups on the event loop."""
import asyncio
import threading

import pytest

from gateway.config import Platform
from gateway.run_background import GatewayBackgroundMixin
from gateway.session import SessionSource


@pytest.mark.asyncio
async def test_background_route_resolution_runs_off_the_event_loop(monkeypatch):
    lookup_threads = []

    class Adapter:
        async def send(self, *_args, **_kwargs):
            pass

        async def emit_warning(self, *_args, **_kwargs):
            pass

    class Runner(GatewayBackgroundMixin):
        _provider_routing = {}
        _service_tier = None

        def _delivery_adapter_for(self, _source):
            return Adapter()

        def _thread_metadata_for_source(self, *_args):
            return {}

        def _resolve_session_agent_runtime(self, **_kwargs):
            lookup_threads.append(threading.current_thread())
            return "gozer:warm", {"api_key": "test-key"}

        def _resolve_turn_toolsets(self, *_args):
            return [], []

        def _resolve_session_reasoning_config(self, **_kwargs):
            return None

        def _resolve_session_service_tier(self, **_kwargs):
            return None

        def _resolve_turn_agent_config(self, *_args, **_kwargs):
            lookup_threads.append(threading.current_thread())
            raise RuntimeError("stop after recording the lookup thread")

        async def _run_in_executor_with_context(self, func, *args):
            return await asyncio.get_running_loop().run_in_executor(None, func, *args)

    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    monkeypatch.setattr("gateway.bot_peer_notices.automatic_notices_allowed", lambda: False)

    await Runner()._run_background_task_inner(
        "hello",
        SessionSource(platform=Platform.LOCAL, chat_id="chat"),
        "background-task",
    )

    assert len(lookup_threads) == 2
    assert all(thread is not threading.main_thread() for thread in lookup_threads)


@pytest.mark.asyncio
async def test_hygiene_settings_warm_lookup_runs_off_the_event_loop(monkeypatch):
    from gateway.run import GatewayRunner
    from gateway.run_turn_hygiene import GatewayTurnHygieneMixin

    lookup_threads = []

    class Runner(GatewayTurnHygieneMixin):
        _HygieneSettings = GatewayRunner._HygieneSettings

        def _resolve_session_agent_runtime(self, **_kwargs):
            lookup_threads.append(threading.current_thread())
            return "gozer:warm", {"provider": "custom"}

    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    source = SessionSource(platform=Platform.MATRIX, chat_id="!room")

    await Runner()._hmwa_hygiene_settings(source, "matrix-room")

    assert len(lookup_threads) == 1
    assert lookup_threads[0] is not threading.main_thread()
