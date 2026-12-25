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
