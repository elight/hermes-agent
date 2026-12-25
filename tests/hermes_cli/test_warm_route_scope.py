"""Route-scoped warm fallback regression tests."""
import pytest

from hermes_cli import warm_resolution as warm


def _runtime(**kwargs):
    return {
        "provider": "custom",
        "requested_provider": kwargs.get("requested"),
        "base_url": kwargs.get("explicit_base_url"),
        "api_key": "test-key",
        "api_mode": "chat_completions",
        "command": None,
        "args": [],
        "credential_pool": None,
        "request_overrides": {},
        "capabilities": {},
    }


def _routes(monkeypatch):
    routes = {
        "llmbox:warm": warm.WarmRoute(
            "llmbox", "custom:gpud", "glimmer-1.5",
            "http://llmbox.test/v1", "http://llmbox.test/gpu/warm",
        )
    }

    def resolve(identifier, **kwargs):
        if identifier == "cachyos:warm":
            raise warm.WarmUnavailableError("cachyos is down")
        return routes.get(identifier)

    monkeypatch.setattr(warm, "resolve_warm_route", resolve)
    return routes


def test_agent_init_omitted_fallback_keeps_ambient_chain(monkeypatch):
    _routes(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"fallback_providers": [{"model": "llmbox:warm"}]},
    )
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda config: config["fallback_providers"],
    )

    resolved = warm.resolve_warm_agent_init(
        {"model": "cachyos:warm"}, runtime_resolver=_runtime,
    )

    assert resolved["model"] == "glimmer-1.5"


def test_runtime_provider_forwards_explicit_fallback_chain(monkeypatch):
    from hermes_cli import runtime_provider as rp

    seen = []

    class StopResolver(Exception):
        pass

    def resolve(identifier, *, fallback_entries=None, **kwargs):
        seen.append((identifier, fallback_entries))
        raise StopResolver

    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", resolve)
    own = [{"provider": "custom:gpud", "model": "llmbox:warm"}]
    with pytest.raises(StopResolver):
        rp.resolve_runtime_provider(target_model="cachyos:warm", fallback_entries=own)

    assert seen == [("cachyos:warm", own)]


def test_agent_init_ordinary_primary_leaves_unknown_unused_fallback_for_walker():
    resolved = warm.resolve_warm_agent_init(
        {
            "model": "ordinary-model",
            "fallback_model": [{"provider": "custom:gpud", "model": "llm-box:warm"}],
        },
        runtime_resolver=_runtime,
    )

    assert resolved["fallback_model"][0]["model"] == "llm-box:warm"


def test_agent_init_skips_known_warm_fallback_with_missing_provider(monkeypatch):
    _routes(monkeypatch)

    def missing_provider(identifier, **kwargs):
        if identifier == "llmbox:warm":
            raise warm.WarmResolutionError("no configured provider for llmbox")

    monkeypatch.setattr(warm, "resolve_warm_route", missing_provider)
    ordinary = {"provider": "openrouter", "model": "paid-model"}
    resolved = warm.resolve_warm_agent_init(
        {
            "model": "ordinary-model",
            "fallback_model": [{"provider": "custom:gpud", "model": "llmbox:warm"}, ordinary],
        },
        runtime_resolver=_runtime,
    )

    assert resolved["model"] == "ordinary-model"
    assert resolved["fallback_model"] == [ordinary]


def test_agent_init_warm_primary_unknown_fallback_fails_loudly(monkeypatch):
    def resolve(identifier, **kwargs):
        if identifier == "llm-box:warm":
            raise warm.WarmResolutionError("unknown warm box 'llm-box'")
        if identifier == "cachyos:warm":
            raise warm.WarmUnavailableError("cachyos is down")

    monkeypatch.setattr(warm, "resolve_warm_route", resolve)

    with pytest.raises(warm.WarmResolutionError, match="unknown warm box"):
        warm.resolve_warm_agent_init(
            {
                "model": "cachyos:warm",
                "fallback_model": [{"provider": "custom:gpud", "model": "llm-box:warm"}],
            },
            runtime_resolver=_runtime,
        )


def test_agent_init_explicit_empty_fallback_does_not_read_global_chain(monkeypatch):
    _routes(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"fallback_providers": [{"model": "llmbox:warm"}]},
    )
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda config: config["fallback_providers"],
    )

    with pytest.raises(warm.WarmUnavailableError):
        warm.resolve_warm_agent_init(
            {"model": "cachyos:warm", "fallback_model": []},
            runtime_resolver=_runtime,
        )


def test_agent_init_uses_route_fallback_list_instead_of_global_chain(monkeypatch):
    _routes(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"fallback_providers": [{"model": "cachyos:warm"}]},
    )
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda config: config["fallback_providers"],
    )

    resolved = warm.resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "fallback_model": [{"provider": "custom:gpud", "model": "llmbox:warm"}],
        },
        runtime_resolver=_runtime,
    )

    assert resolved["model"] == "glimmer-1.5"
    assert resolved["requested_provider"] == "custom:gpud"


def test_agent_init_warm_fallback_entry_does_not_use_global_chain(monkeypatch):
    _routes(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"fallback_providers": [{"model": "llmbox:warm"}]},
    )
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda config: config["fallback_providers"],
    )

    resolved = warm.resolve_warm_agent_init(
        {
            "model": "ordinary-model",
            "fallback_model": [{"provider": "custom:gpud-cachyos", "model": "cachyos:warm"}],
        },
        runtime_resolver=_runtime,
    )

    assert resolved["fallback_model"] == []


def test_agent_init_ordinary_primary_resolves_warm_fallback_entries(monkeypatch):
    _routes(monkeypatch)

    resolved = warm.resolve_warm_agent_init(
        {
            "model": "ordinary-model",
            "fallback_model": [{"provider": "custom:gpud", "model": "llmbox:warm"}],
        },
        runtime_resolver=_runtime,
    )

    assert resolved["fallback_model"][0]["model"] == "glimmer-1.5"
    assert resolved["fallback_model"][0]["requested_provider"] == "custom:gpud"
