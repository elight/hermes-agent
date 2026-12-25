"""Warm names must be resolved before the gateway chooses a cached agent."""
from types import SimpleNamespace

from gateway.run import GatewayRunner
from hermes_cli import warm_resolution as warm


def _runtime_kwargs():
    return {
        "api_key": "test-key-1234567890",
        "base_url": "http://gozer.test/v1",
        "provider": "custom",
        "requested_provider": "custom:gozer",
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
        "capabilities": {},
        "request_overrides": {},
    }


def _resolved(model):
    return {
        "model": model,
        "provider": "custom",
        "requested_provider": "custom:gozer",
        "base_url": "http://gozer.test/v1",
        "api_key": "test-key-1234567890",
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
        "capabilities": {},
        "request_overrides": {},
    }


def test_gateway_turn_uses_current_warm_model_in_route_and_cache_key(monkeypatch):
    current = {"model": "model-A"}
    monkeypatch.setattr(
        warm,
        "resolve_warm_agent_init",
        lambda init_kwargs, **kwargs: _resolved(current["model"]),
    )
    runner = SimpleNamespace(_service_tier=None)

    first = GatewayRunner._resolve_turn_agent_config(
        runner, "hi", "gozer:warm", _runtime_kwargs()
    )
    first_sig = GatewayRunner._agent_config_signature(first["model"], first["runtime"], [], "")
    current["model"] = "model-B"
    second = GatewayRunner._resolve_turn_agent_config(
        runner, "hi", "gozer:warm", _runtime_kwargs()
    )
    second_sig = GatewayRunner._agent_config_signature(second["model"], second["runtime"], [], "")

    assert first["model"] == "model-A"
    assert second["model"] == "model-B"
    assert first_sig != second_sig
