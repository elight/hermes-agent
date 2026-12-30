"""Delegation routes must pass their own warm fallback chain to runtime resolution."""
from types import SimpleNamespace

from tools.delegate_tool_config import _resolve_delegation_credentials


def _runtime(**kwargs):
    return {
        "provider": "custom",
        "requested_provider": kwargs.get("requested"),
        "base_url": "http://llmbox.test/v1",
        "api_key": "test-key",
        "api_mode": "chat_completions",
    }


def _resolve_with_config(monkeypatch, fallback):
    seen = []

    def resolve(**kwargs):
        seen.append(kwargs)
        return _runtime(**kwargs)

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    parent = SimpleNamespace(
        _fallback_chain=[{"provider": "custom:gpud-cachyos", "model": "cachyos:warm"}]
    )
    config = {
        "provider": "custom:gpud-cachyos",
        "model": "cachyos:warm",
        "fallback_providers": fallback,
    }
    _resolve_delegation_credentials(config, parent)
    return seen


def test_delegation_uses_route_own_warm_fallback_list(monkeypatch):
    own = [{"provider": "custom:gpud", "model": "llmbox:warm"}]
    seen = _resolve_with_config(monkeypatch, own)

    assert seen[0].get("fallback_entries") == own


def test_delegation_explicit_empty_list_disables_ambient_warm_fallback(monkeypatch):
    seen = _resolve_with_config(monkeypatch, [])

    assert seen[0].get("fallback_entries") == []


def test_profile_route_uses_legacy_fallback_model_for_warm_lookup(monkeypatch):
    from contextlib import nullcontext
    from pathlib import Path
    from tools import delegate_tool_routes as routes

    legacy = [{"provider": "custom:gpud", "model": "llmbox:warm"}]
    seen = []
    monkeypatch.setattr(
        routes, "_profile_model_request",
        lambda _cfg: {"target_model": "cachyos:warm", "requested": "custom:gpud-cachyos"},
    )
    monkeypatch.setattr(routes, "_refuse_under_worker_snapshot", lambda _home: None)
    monkeypatch.setattr(routes, "delegated_profile_scope", lambda _home: nullcontext())
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"fallback_model": legacy})
    monkeypatch.setattr("hermes_constants.resolve_reasoning_config", lambda _cfg, _model: None)

    def resolve(**kwargs):
        seen.append(kwargs)
        return {
            "provider": "custom:gpud-cachyos",
            "requested_provider": "custom:gpud-cachyos",
            "model": "cachy-A",
            "base_url": "http://cachyos.test/v1",
            "api_key": "test-key",
            "api_mode": "chat_completions",
        }

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    route = routes._profile_route(Path("/tmp/profile"))

    assert seen[0]["fallback_entries"] == legacy
    assert route.routing_cfg["fallback_providers"] == legacy
