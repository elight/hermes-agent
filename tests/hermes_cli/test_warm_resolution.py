import io
import json

import pytest

from hermes_cli.warm_resolution import WarmRoute, resolve_warm_route


def test_resolves_cachyos_warm_through_its_configured_provider():
    def provider_lookup(box):
        assert box == "cachyos"
        return "custom:gpud-cachyos", {"base_url": "http://192.168.1.164:8080/v1"}

    def opener(request, timeout):
        assert request.full_url == "http://192.168.1.164:8080/gpu/warm"
        assert timeout > 0
        return io.BytesIO(json.dumps({
            "warm_model": "qwen4-35b-a3b",
            "warm": {"model": "qwen4-35b-a3b", "state": "ready"},
        }).encode())

    route = resolve_warm_route("CachyOS:warm", provider_lookup=provider_lookup, opener=opener)

    assert route is not None
    assert route.box == "cachyos"
    assert route.provider == "custom:gpud-cachyos"
    assert route.model == "qwen4-35b-a3b"
    assert route.base_url == "http://192.168.1.164:8080/v1"
    assert route.warm_url == "http://192.168.1.164:8080/gpu/warm"


def test_down_primary_uses_next_warm_fallback_and_skips_paid_entry():
    import urllib.error

    from hermes_cli.warm_resolution import resolve_warm_route_with_fallback

    providers = {
        "cachyos": ("custom:gpud-cachyos", {"base_url": "http://192.168.1.164:8080/v1"}),
        "llmbox": ("custom:gpud", {"base_url": "http://192.168.1.97:8080/v1"}),
    }

    def opener(request, timeout):
        if "192.168.1.164" in request.full_url:
            raise urllib.error.URLError("cachyos is down")
        assert "192.168.1.97" in request.full_url
        return io.BytesIO(json.dumps({
            "warm_model": "glimmer-1.5",
            "warm": {"model": "glimmer-1.5", "state": "ready"},
        }).encode())

    route = resolve_warm_route_with_fallback(
        "cachyos:warm",
        fallback_entries=[
            {"provider": "openrouter", "model": "gpt-5"},
            {"provider": "custom:gpud", "model": "llmbox:warm"},
        ],
        provider_lookup=providers.get,
        opener=opener,
    )

    assert route is not None
    assert route.box == "llmbox"
    assert route.model == "glimmer-1.5"


def test_agent_init_uses_resolved_warm_route():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    route = WarmRoute(
        box="cachyos",
        provider="custom:gpud-cachyos",
        model="qwen4-35b-a3b",
        base_url="http://192.168.1.164:8080/v1",
        warm_url="http://192.168.1.164:8080/gpu/warm",
    )

    def route_resolver(identifier, **kwargs):
        assert identifier == "cachyos:warm"
        return route

    def runtime_resolver(**kwargs):
        assert kwargs["requested"] == "custom:gpud-cachyos"
        assert kwargs["target_model"] == "qwen4-35b-a3b"
        return {
            "provider": "custom",
            "requested_provider": "custom:gpud-cachyos",
            "base_url": route.base_url,
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        }

    resolved = resolve_warm_agent_init(
        {"model": "cachyos:warm", "provider": "custom:gpud-cachyos"},
        route_resolver=route_resolver,
        runtime_resolver=runtime_resolver,
    )

    assert resolved["model"] == "qwen4-35b-a3b"
    assert resolved["provider"] == "custom"
    assert resolved["requested_provider"] == "custom:gpud-cachyos"
    assert resolved["base_url"] == route.base_url
    assert resolved["api_key"] == "no-key-required"


def test_runtime_provider_uses_warm_route(monkeypatch):
    from hermes_cli import runtime_provider as rp
    from hermes_cli import warm_resolution as warm
    from hermes_cli.warm_resolution import WarmRoute

    route = WarmRoute(
        box="cachyos",
        provider="custom:gpud-cachyos",
        model="qwen4-35b-a3b",
        base_url="http://192.168.1.164:8080/v1",
        warm_url="http://192.168.1.164:8080/gpu/warm",
    )
    monkeypatch.setattr(
        warm,
        "resolve_warm_route_with_fallback",
        lambda identifier, **kwargs: route if identifier == "cachyos:warm" else None,
    )
    monkeypatch.setattr(rp, "resolve_requested_provider", lambda requested: requested or "")
    monkeypatch.setattr(rp, "_raise_if_provider_disabled", lambda provider: None)
    monkeypatch.setattr(rp, "expand_direct_api_alias", lambda provider, base_url: (provider, base_url))
    monkeypatch.setattr(rp, "_raise_if_local_alias_missing_endpoint", lambda *args: None)
    monkeypatch.setattr(rp, "_get_model_config", dict)
    monkeypatch.setattr(rp, "_maybe_apply_codex_app_server_runtime", lambda **kwargs: kwargs.get("api_mode") or "")
    monkeypatch.setattr("hermes_cli.left_core_migration.recover_for_provider", lambda provider: None)
    monkeypatch.setattr("hermes_cli.runtime_provider_missing_key.raise_if_declared_key_missing", lambda *args, **kwargs: None)
    seen = []

    def ladder(requested_provider, explicit_api_key, explicit_base_url, target_model):
        seen.append(target_model)
        return [{
            "provider": "custom",
            "requested_provider": requested_provider,
            "base_url": explicit_base_url,
            "api_key": explicit_api_key or "no-key-required",
            "api_mode": "chat_completions",
        }]

    monkeypatch.setattr(rp, "_ladder_rungs", ladder)
    resolved = rp.resolve_runtime_provider(
        requested="custom:gpud-cachyos",
        target_model="cachyos:warm",
        explicit_base_url=route.base_url,
        explicit_api_key="no-key-required",
    )

    assert resolved["model"] == "qwen4-35b-a3b"
    assert resolved["requested_provider"] == "custom:gpud-cachyos"
    assert seen == ["qwen4-35b-a3b"]


def test_aux_resolution_uses_warm_route(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import runtime_provider as rp
    from hermes_cli import warm_resolution as warm
    from hermes_cli.warm_resolution import WarmRoute

    route = WarmRoute(
        box="cachyos",
        provider="custom:gpud-cachyos",
        model="qwen4-35b-a3b",
        base_url="http://192.168.1.164:8080/v1",
        warm_url="http://192.168.1.164:8080/gpu/warm",
    )
    monkeypatch.setattr(
        warm,
        "resolve_warm_route_with_fallback",
        lambda identifier, **kwargs: route if identifier == "cachyos:warm" else None,
    )
    monkeypatch.setattr(
        rp,
        "resolve_runtime_provider",
        lambda **kwargs: {
            "provider": "custom",
            "base_url": route.base_url,
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        },
    )
    monkeypatch.setattr(
        "hermes_cli.runtime_provider_custom.expand_direct_api_alias",
        lambda provider, base_url: (provider, base_url),
    )
    monkeypatch.setattr(
        "agent.auxiliary_client._preserve_provider_with_base_url",
        lambda provider: True,
    )

    provider, model, base_url, api_key, api_mode = _resolve_task_provider_model(model="cachyos:warm")

    assert provider == "custom:gpud-cachyos"
    assert model == "qwen4-35b-a3b"
    assert base_url == route.base_url
    assert api_key == "no-key-required"
    assert api_mode == "chat_completions"


def test_aux_warm_hook_does_not_adopt_mismatched_task_endpoint_for_ordinary_model(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {
            "provider": "deepinfra",
            "model": "ordinary-model",
            "base_url": "https://deepinfra.example/v1",
            "api_key": "deepinfra-key",
        },
    )
    monkeypatch.setattr(
        "hermes_cli.runtime_provider_custom.expand_direct_api_alias",
        lambda provider, base_url: (provider, base_url),
    )
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", lambda identifier, **kwargs: None)

    provider, model, base_url, api_key, _api_mode = _resolve_task_provider_model(
        task="compression", provider="openrouter", model="gpt-5"
    )

    assert provider == "openrouter"
    assert model == "gpt-5"
    assert base_url is None
    assert api_key is None


def test_aux_warm_model_rejects_explicit_paid_provider(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm
    from hermes_cli.warm_resolution import WarmResolutionError, WarmRoute

    route = WarmRoute("cachyos", "custom:gpud-cachyos", "qwen4-35b-a3b",
                      "http://192.168.1.164:8080/v1", "http://192.168.1.164:8080/gpu/warm")
    monkeypatch.setattr(
        warm,
        "resolve_warm_route_with_fallback",
        lambda identifier, **kwargs: route if identifier == "cachyos:warm" else None,
    )
    monkeypatch.setattr(
        "hermes_cli.runtime_provider_custom.expand_direct_api_alias",
        lambda provider, base_url: (provider, base_url),
    )

    with pytest.raises(WarmResolutionError, match="does not match warm box"):
        _resolve_task_provider_model(provider="openrouter", model="cachyos:warm")


def test_unknown_warm_box_fails_loudly():
    from hermes_cli.warm_resolution import WarmResolutionError, resolve_warm_route

    with pytest.raises(WarmResolutionError, match="unknown warm box"):
        resolve_warm_route("paid:warm")


def test_warm_down_does_not_substitute_paid_fallback():
    import urllib.error

    from hermes_cli.warm_resolution import WarmUnavailableError, resolve_warm_route_with_fallback

    def opener(request, timeout):
        raise urllib.error.URLError("box is down")

    with pytest.raises(WarmUnavailableError):
        resolve_warm_route_with_fallback(
            "cachyos:warm",
            fallback_entries=[{"provider": "openrouter", "model": "gpt-5"}],
            provider_lookup=lambda box: (
                "custom:gpud-cachyos",
                {"base_url": "http://192.168.1.164:8080/v1"},
            ),
            opener=opener,
        )


def test_warm_resolution_reads_each_request():
    from hermes_cli.warm_resolution import resolve_warm_route

    models = iter(("model-a", "model-b"))

    def opener(request, timeout):
        model = next(models)
        return io.BytesIO(json.dumps({
            "warm_model": model,
            "warm": {"model": model, "state": "ready"},
        }).encode())

    first = resolve_warm_route(
        "llmbox:warm",
        provider_lookup=lambda box: ("custom:gpud", {"base_url": "http://192.168.1.97:8080/v1"}),
        opener=opener,
    )
    second = resolve_warm_route(
        "llmbox:warm",
        provider_lookup=lambda box: ("custom:gpud", {"base_url": "http://192.168.1.97:8080/v1"}),
        opener=opener,
    )

    assert first is not None
    assert second is not None
    assert first.model == "model-a"
    assert second.model == "model-b"


def test_agent_init_resolves_warm_fallbacks_and_keeps_ordinary_entries():
    # Inverted contract (t_dd9d676d): a fallback the user wrote in the list is
    # not a silent paid substitution, so ordinary entries stay, in order.
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    primary = WarmRoute("cachyos", "custom:gpud-cachyos", "qwen4-35b-a3b",
                        "http://192.168.1.164:8080/v1", "http://192.168.1.164:8080/gpu/warm")
    fallback = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                         "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")
    routes = {"cachyos:warm": primary, "llmbox:warm": fallback}

    def route_resolver(identifier, **kwargs):
        return routes.get(identifier)

    def runtime_resolver(**kwargs):
        return {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        }

    resolved = resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "fallback_model": [
                {"provider": "openrouter", "model": "gpt-5"},
                {"provider": "custom:gpud", "model": "llmbox:warm"},
            ],
        },
        route_resolver=route_resolver,
        runtime_resolver=runtime_resolver,
    )

    assert resolved["fallback_model"][0] == {"provider": "openrouter", "model": "gpt-5"}
    assert len(resolved["fallback_model"]) == 2
    assert resolved["fallback_model"][1]["model"] == "llmbox:warm"
    assert "requested_provider" not in resolved["fallback_model"][1]


def test_agent_init_warm_main_keeps_ordinary_fallbacks_in_order():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    primary = WarmRoute("gozer", "custom:gozer", "mistral-5-nano",
                        "http://192.168.1.10:8080/v1", "http://192.168.1.10:8080/gpu/warm")
    fallback = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                         "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")
    routes = {"gozer:warm": primary, "llmbox:warm": fallback}

    def route_resolver(identifier, **kwargs):
        return routes.get(identifier)

    def runtime_resolver(**kwargs):
        return {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        }

    resolved = resolve_warm_agent_init(
        {
            "model": "gozer:warm",
            "fallback_model": [
                {"provider": "claude-sub", "model": "opus-5.6"},
                {"provider": "custom:gpud", "model": "llmbox:warm"},
                {"provider": "openrouter", "model": "gpt-5"},
                {"provider": "custom:gpud", "model": "llmbox:warm"},
                {"provider": "custom:gozer", "model": "gozer:warm"},
            ],
        },
        route_resolver=route_resolver,
        runtime_resolver=runtime_resolver,
    )

    assert resolved["fallback_model"][0] == {"provider": "claude-sub", "model": "opus-5.6"}
    assert resolved["fallback_model"][1]["model"] == "llmbox:warm"
    assert "requested_provider" not in resolved["fallback_model"][1]
    assert resolved["fallback_model"][2] == {"provider": "openrouter", "model": "gpt-5"}
    assert len(resolved["fallback_model"]) == 3


def test_agent_init_preserves_caller_request_overrides():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    route = WarmRoute("cachyos", "custom:gpud-cachyos", "qwen4-35b-a3b",
                      "http://192.168.1.164:8080/v1", "http://192.168.1.164:8080/gpu/warm")

    resolved = resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "request_overrides": {"service_tier": "priority"},
        },
        route_resolver=lambda identifier, **kwargs: route,
        runtime_resolver=lambda **kwargs: {
            "provider": "custom",
            "requested_provider": "custom:gpud-cachyos",
            "base_url": route.base_url,
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
            "request_overrides": None,
        },
    )

    assert resolved["request_overrides"] == {"service_tier": "priority"}


def test_agent_init_does_not_repeat_selected_warm_fallback():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    fallback = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                         "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")

    resolved = resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "fallback_model": [{"provider": "custom:gpud", "model": "llmbox:warm"}],
        },
        route_resolver=lambda identifier, **kwargs: fallback,
        runtime_resolver=lambda **kwargs: {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        },
    )

    assert resolved["model"] == "glimmer-1.5"
    assert resolved["fallback_model"] == []


def test_agent_init_allows_selected_warm_fallback_for_primary_provider():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    fallback = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                         "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")

    resolved = resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "provider": "custom:gpud-cachyos",
        },
        route_resolver=lambda identifier, **kwargs: fallback,
        runtime_resolver=lambda **kwargs: {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "no-key-required",
            "api_mode": "chat_completions",
        },
    )

    assert resolved["model"] == "glimmer-1.5"
    assert resolved["requested_provider"] == "custom:gpud"


def test_runtime_provider_preserves_pinned_key_only_for_matching_warm_provider(monkeypatch):
    from hermes_cli import runtime_provider as rp
    from hermes_cli import warm_resolution as warm
    from hermes_cli.warm_resolution import WarmRoute

    route = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                      "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")
    monkeypatch.setattr(
        warm,
        "resolve_warm_route_with_fallback",
        lambda identifier, **kwargs: route if identifier == "llmbox:warm" else None,
    )
    monkeypatch.setattr(rp, "resolve_requested_provider", lambda requested: requested or "")
    monkeypatch.setattr(rp, "_raise_if_provider_disabled", lambda provider: None)
    monkeypatch.setattr(rp, "expand_direct_api_alias", lambda provider, base_url: (provider, base_url))
    monkeypatch.setattr(rp, "_raise_if_local_alias_missing_endpoint", lambda *args: None)
    monkeypatch.setattr(rp, "_get_model_config", dict)
    monkeypatch.setattr(rp, "_maybe_apply_codex_app_server_runtime", lambda **kwargs: kwargs.get("api_mode") or "")
    monkeypatch.setattr("hermes_cli.left_core_migration.recover_for_provider", lambda provider: None)
    monkeypatch.setattr("hermes_cli.runtime_provider_missing_key.raise_if_declared_key_missing", lambda *args, **kwargs: None)
    seen = []

    def ladder(requested_provider, explicit_api_key, explicit_base_url, target_model):
        seen.append((target_model, explicit_api_key))
        return [{
            "provider": "custom",
            "requested_provider": requested_provider,
            "base_url": explicit_base_url,
            "api_key": explicit_api_key or "no-key-required",
            "api_mode": "chat_completions",
        }]

    monkeypatch.setattr(rp, "_ladder_rungs", ladder)

    rp.resolve_runtime_provider(requested="custom:gpud", target_model="llmbox:warm", explicit_api_key="pinned-key")
    rp.resolve_runtime_provider(requested="openrouter", target_model="llmbox:warm", explicit_api_key="wrong-key")

    assert seen == [("glimmer-1.5", "pinned-key"), ("glimmer-1.5", None)]


def test_aux_down_primary_uses_task_chain_before_global_chain(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    def down(identifier, **kwargs):
        if identifier == "gozer:warm":
            raise warm.WarmUnavailableError("gozer is down")
        return WarmRoute(
            "llmbox", "custom:gpud", "glimmer-1.5",
            "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm",
        )

    monkeypatch.setattr(warm, "resolve_warm_route", down)
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", down)
    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {
            "provider": "gozer",
            "model": "gozer:warm",
            "fallback_chain": [{"provider": "custom:gpud", "model": "ordinary-fallback"}],
        },
    )
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {"fallback_providers": [{"provider": "custom:gpud", "model": "llmbox:warm"}]},
    )

    provider, model, _base_url, _api_key, _api_mode = _resolve_task_provider_model(task="compression")

    assert (provider, model) == ("custom:gpud", "ordinary-fallback")


def test_aux_down_primary_explicit_empty_chain_does_not_inherit_global(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    def down(identifier, **kwargs):
        raise warm.WarmUnavailableError(f"{identifier} is down")

    monkeypatch.setattr(warm, "resolve_warm_route", down)
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", down)
    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {
            "provider": "gozer",
            "model": "gozer:warm",
            "fallback_chain": [],
        },
    )
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {
            "fallback_providers": [{"provider": "openrouter", "model": "paid-model"}]
        },
    )
    global_reads = []

    def global_chain(config):
        global_reads.append(config)
        return config["fallback_providers"]

    monkeypatch.setattr("hermes_cli.fallback_config.get_fallback_chain", global_chain)

    with pytest.raises(warm.WarmUnavailableError):
        _resolve_task_provider_model(task="compression")

    assert global_reads == []


def test_aux_down_primary_absent_chain_inherits_global(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    def down(identifier, **kwargs):
        raise warm.WarmUnavailableError(f"{identifier} is down")

    monkeypatch.setattr(warm, "resolve_warm_route", down)
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", down)
    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {"provider": "gozer", "model": "gozer:warm"},
    )
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {
            "fallback_providers": [{"provider": "openrouter", "model": "paid-model"}]
        },
    )
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda config: config["fallback_providers"],
    )

    provider, model, _base_url, _api_key, _api_mode = _resolve_task_provider_model(
        task="compression"
    )

    assert (provider, model) == ("openrouter", "paid-model")


def test_aux_down_primary_uses_task_warm_chain_without_global_chain(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    def down(identifier, **kwargs):
        if identifier == "gozer:warm":
            raise warm.WarmUnavailableError("gozer is down")
        return WarmRoute(
            "llmbox", "custom:gpud", "glimmer-1.5",
            "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm",
        )

    monkeypatch.setattr(warm, "resolve_warm_route", down)
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", down)
    monkeypatch.setattr(warm, "_default_runtime_resolver", lambda **kwargs: {
        "provider": "custom",
        "requested_provider": kwargs["requested"],
        "base_url": kwargs["explicit_base_url"],
        "api_key": "no-key-required",
        "api_mode": "chat_completions",
    })
    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {
            "provider": "gozer",
            "model": "gozer:warm",
            "fallback_chain": [{"provider": "custom:gpud", "model": "llmbox:warm"}],
        },
    )
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    monkeypatch.setattr(
        "agent.auxiliary_client._preserve_provider_with_base_url", lambda provider: True
    )

    provider, model, base_url, _api_key, _api_mode = _resolve_task_provider_model(task="compression")

    assert provider == "custom:gpud"
    assert model == "glimmer-1.5"
    assert base_url == "http://192.168.1.97:8080/v1"


def test_hindsight_config_resolves_warm_primary_and_keeps_ordinary_members():
    from hermes_cli.warm_resolution import WarmRoute, resolve_hindsight_config

    routes = {
        "cachyos:warm": WarmRoute("cachyos", "custom:gpud-cachyos", "qwen4-35b-a3b",
                                  "http://192.168.1.164:8080/v1", "http://192.168.1.164:8080/gpu/warm"),
        "llmbox:warm": WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                                 "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm"),
    }

    def route_resolver(identifier, **kwargs):
        return routes.get(identifier)

    ordinary = {"provider": "openrouter", "model": "gpt-5", "base_url": "https://openrouter.ai/v1"}
    resolved = resolve_hindsight_config(
        {
            "llm_model": "cachyos:warm",
            "llm_base_url": "http://old.example/v1",
            "llm_members": [
                {"provider": "openai", "model": "llmbox:warm", "base_url": "http://old.example/v1"},
                ordinary,
            ],
        },
        route_resolver=route_resolver,
    )

    assert resolved["llm_model"] == "qwen4-35b-a3b"
    assert resolved["llm_base_url"] == "http://192.168.1.164:8080/v1"
    assert len(resolved["llm_members"]) == 2
    assert resolved["llm_members"][0]["model"] == "glimmer-1.5"
    assert resolved["llm_members"][0]["base_url"] == "http://192.168.1.97:8080/v1"
    assert resolved["llm_members"][1] == ordinary


def test_hindsight_config_resolves_members_when_primary_is_ordinary():
    from hermes_cli.warm_resolution import WarmRoute, resolve_hindsight_config

    route = WarmRoute("llmbox", "custom:gpud", "glimmer-1.5",
                      "http://192.168.1.97:8080/v1", "http://192.168.1.97:8080/gpu/warm")
    ordinary = {"provider": "openrouter", "model": "gpt-5"}
    resolved = resolve_hindsight_config(
        {
            "llm_model": "ordinary-primary",
            "llm_members": [
                {"provider": "custom:gpud", "model": "llmbox:warm"},
                ordinary,
            ],
        },
        route_resolver=lambda identifier, **kwargs: route if identifier == "llmbox:warm" else None,
    )

    assert resolved["llm_model"] == "ordinary-primary"
    assert resolved["llm_members"][0]["model"] == "glimmer-1.5"
    assert resolved["llm_members"][1] == ordinary


def test_agent_init_warm_none_route_raises():
    from hermes_cli.warm_resolution import WarmUnavailableError, resolve_warm_agent_init

    with pytest.raises(WarmUnavailableError):
        resolve_warm_agent_init(
            {"model": "gozer:warm"},
            route_resolver=lambda identifier, **kwargs: None,
        )


def test_aux_none_route_uses_explicit_fallback():
    from hermes_cli.warm_resolution import resolve_warm_aux_route

    _provider, model, _base_url, _api_key, _api_mode = resolve_warm_aux_route(
        "gozer",
        "gozer:warm",
        fallback_entries=[{"provider": "openrouter", "model": "paid-model"}],
        route_resolver=lambda identifier, **kwargs: None,
    )

    assert model == "paid-model"


def test_hindsight_none_primary_uses_ordinary_member():
    from hermes_cli.warm_resolution import resolve_hindsight_config

    resolved = resolve_hindsight_config(
        {
            "llm_model": "gozer:warm",
            "llm_members": [{"provider": "openrouter", "model": "paid-model"}],
        },
        route_resolver=lambda identifier, **kwargs: None,
    )

    assert resolved["llm_model"] == "paid-model"


def test_aux_provider_only_fallback_uses_registered_default(monkeypatch):
    from hermes_cli.warm_resolution import (
        WarmUnavailableError, resolve_warm_aux_route, warm_aux_fallback_entries,
    )

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)

    def down(identifier, **kwargs):
        raise WarmUnavailableError("gozer is down")

    entries = warm_aux_fallback_entries(
        "gozer:warm",
        {"fallback_chain": [{"provider": "openrouter"}]},
        default_model_resolver=lambda provider: "default-model",
    )
    provider, model, _base_url, _api_key, _api_mode = resolve_warm_aux_route(
        "gozer",
        "gozer:warm",
        fallback_entries=entries,
        route_resolver=down,
    )

    assert provider == "openrouter"
    assert model == "default-model"


def test_aux_provider_only_fallback_without_default_is_skipped():
    from hermes_cli.warm_resolution import WarmUnavailableError, resolve_warm_aux_route

    def down(identifier, **kwargs):
        raise WarmUnavailableError("gozer is down")

    with pytest.raises(WarmUnavailableError):
        resolve_warm_aux_route(
            "gozer",
            "gozer:warm",
            fallback_entries=[{"provider": "openrouter"}],
            route_resolver=down,
        )


def test_aux_ordinary_fallback_uses_env_key(monkeypatch):
    from hermes_cli.warm_resolution import WarmUnavailableError, resolve_warm_aux_route

    def down(identifier, **kwargs):
        raise WarmUnavailableError("gozer is down")

    monkeypatch.setattr(
        "agent.secret_scope.get_secret",
        lambda name: "env-key" if name == "BACKUP_KEY" else None,
    )
    _provider, _model, _base_url, api_key, _api_mode = resolve_warm_aux_route(
        "gozer",
        "gozer:warm",
        fallback_entries=[{
            "provider": "openrouter", "model": "paid-model", "key_env": "BACKUP_KEY",
        }],
        route_resolver=down,
    )

    assert api_key == "env-key"


def test_aux_down_primary_uses_named_custom_default(monkeypatch):
    from agent.auxiliary_client import _resolve_task_provider_model
    from hermes_cli import warm_resolution as warm

    def down(identifier, **kwargs):
        raise warm.WarmUnavailableError("gozer is down")

    monkeypatch.setattr(warm, "resolve_warm_route", down)
    monkeypatch.setattr(warm, "resolve_warm_route_with_fallback", down)
    monkeypatch.setattr(
        "agent.auxiliary_client._get_auxiliary_task_config",
        lambda task: {
            "provider": "gozer",
            "model": "gozer:warm",
            "fallback_chain": [{"provider": "custom:gpud"}],
        },
    )
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    monkeypatch.setattr("agent.auxiliary_client._get_aux_model_for_provider", lambda provider: "")
    monkeypatch.setattr(
        "hermes_cli.runtime_provider._get_named_custom_provider",
        lambda provider, resolve_credentials=True: (
            {"model": "custom-model"} if provider == "custom:gpud" else None
        ),
    )

    provider, model, _base_url, _api_key, _api_mode = _resolve_task_provider_model(task="compression")

    assert (provider, model) == ("custom:gpud", "custom-model")


def test_agent_init_accepts_primary_box_provider_for_cross_box_fallback(monkeypatch):
    from hermes_cli import warm_resolution as warm

    cachyos_route = WarmRoute(
        "cachyos", "custom:gpud-cachyos", "cachy-A",
        "http://cachyos.test/v1", "http://cachyos.test/gpu/warm",
    )
    providers = {
        "llmbox": ("custom:gpud", {"base_url": "http://llmbox.test/v1"}),
        "cachyos": ("custom:gpud-cachyos", {"base_url": "http://cachyos.test/v1"}),
    }
    monkeypatch.setattr(warm, "_default_provider_lookup", lambda box: providers[box])

    def resolve_own_box(identifier, **kwargs):
        if identifier == "llmbox:warm":
            raise warm.WarmUnavailableError("llmbox is down")
        if identifier == "cachyos:warm":
            return cachyos_route
        raise AssertionError(identifier)

    monkeypatch.setattr(warm, "resolve_warm_route", resolve_own_box)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    monkeypatch.setattr(
        "hermes_cli.fallback_config.get_fallback_chain",
        lambda _config: [{"model": "cachyos:warm"}],
    )

    def runtime_resolver(**kwargs):
        return {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "box-key",
            "api_mode": "chat_completions",
            "command": None,
            "args": [],
            "credential_pool": None,
            "request_overrides": {},
            "capabilities": {},
        }

    resolved = warm.resolve_warm_agent_init(
        {"model": "llmbox:warm", "provider": "custom:gpud"},
        runtime_resolver=runtime_resolver,
    )

    assert resolved["model"] == "cachy-A"
    assert resolved["requested_provider"] == "custom:gpud-cachyos"
    assert resolved["base_url"] == "http://cachyos.test/v1"

    with pytest.raises(warm.WarmResolutionError, match="does not match warm box"):
        warm.resolve_warm_agent_init(
            {"model": "llmbox:warm", "provider": "openrouter"},
            runtime_resolver=runtime_resolver,
        )


def test_hindsight_down_primary_copies_the_complete_ordinary_backup_route():
    from hermes_cli.warm_resolution import WarmUnavailableError, resolve_hindsight_config

    def down(_identifier, **kwargs):
        raise WarmUnavailableError("primary box is down")

    resolved = resolve_hindsight_config(
        {
            "llm_provider": "openai_compatible",
            "llm_api_key": "PRIMARY-KEY",
            "llm_model": "gozer:warm",
            "llm_base_url": "http://primary.test/v1",
            "llm_members": [{
                "provider": "openrouter",
                "model": "paid-model",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key": "BACKUP-KEY",
            }],
        },
        route_resolver=down,
    )

    assert resolved["llm_provider"] == "openrouter"
    assert resolved["llm_model"] == "paid-model"
    assert resolved["llm_base_url"] == "https://openrouter.ai/api/v1"
    assert resolved["llm_api_key"] == "BACKUP-KEY"


def test_hindsight_down_primary_copies_the_complete_warm_backup_route():
    from hermes_cli.warm_resolution import WarmRoute, WarmUnavailableError, resolve_hindsight_config

    backup_route = WarmRoute(
        "llmbox", "custom:gpud", "glimmer-1.5",
        "http://backup.test/v1", "http://backup.test/gpu/warm",
    )

    def resolve(identifier, **kwargs):
        if identifier == "gozer:warm":
            raise WarmUnavailableError("primary box is down")
        if identifier == "llmbox:warm":
            return backup_route
        raise AssertionError(identifier)

    resolved = resolve_hindsight_config(
        {
            "llm_provider": "primary-provider",
            "llm_api_key": "PRIMARY-KEY",
            "llm_model": "gozer:warm",
            "llm_base_url": "http://primary.test/v1",
            "llm_members": [{
                "provider": "backup-provider",
                "model": "llmbox:warm",
                "base_url": "http://old-backup.test/v1",
                "api_key": "BACKUP-KEY",
            }],
        },
        route_resolver=resolve,
    )

    assert resolved["llm_provider"] == "backup-provider"
    assert resolved["llm_model"] == "glimmer-1.5"
    assert resolved["llm_base_url"] == "http://backup.test/v1"
    assert resolved["llm_api_key"] == "BACKUP-KEY"


def test_agent_init_ordinary_primary_leaves_warm_fallbacks_literal():
    from hermes_cli.warm_resolution import resolve_warm_agent_init

    fallback = [{"provider": "custom:gozer", "model": "gozer:warm"}]
    warm_lookups = []

    def route_resolver(identifier, **_kwargs):
        if identifier == "gozer:warm":
            warm_lookups.append(identifier)
            raise AssertionError("an ordinary primary must not resolve backups at construction")

    resolved = resolve_warm_agent_init(
        {"model": "ordinary-model", "fallback_model": fallback},
        route_resolver=route_resolver,
    )

    assert resolved["fallback_model"] == fallback
    assert warm_lookups == []


def test_agent_init_warm_primary_keeps_fallback_entries_literal():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    primary = WarmRoute(
        "cachyos", "custom:gpud-cachyos", "cachy-A",
        "http://cachyos.test/v1", "http://cachyos.test/gpu/warm",
    )
    fallback = [{
        "provider": "custom:gpud",
        "model": "llmbox:warm",
        "api_mode": "anthropic_messages",
        "request_overrides": {"extra_body": {"service_tier": "entry-tier"}},
    }]

    def route_resolver(identifier, **_kwargs):
        assert identifier == "cachyos:warm"
        return primary

    resolved = resolve_warm_agent_init(
        {"model": "cachyos:warm", "fallback_model": fallback},
        route_resolver=route_resolver,
        runtime_resolver=lambda **kwargs: {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs["explicit_base_url"],
            "api_key": "box-key",
            "api_mode": "chat_completions",
        },
    )

    assert resolved["fallback_model"] == fallback


def test_agent_init_preserves_explicit_warm_transport_and_overrides():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    route = WarmRoute(
        "cachyos", "custom:gpud-cachyos", "cachy-A",
        "http://cachyos.test/v1", "http://cachyos.test/gpu/warm",
    )
    entry_overrides = {"extra_body": {"service_tier": "entry-tier"}}
    resolved = resolve_warm_agent_init(
        {
            "model": "cachyos:warm",
            "api_mode": "anthropic_messages",
            "request_overrides": {},
            "fallback_model": [{
                "provider": "custom:gpud",
                "model": "llmbox:warm",
                "request_overrides": entry_overrides,
            }],
        },
        route_resolver=lambda identifier, **_kwargs: route,
        runtime_resolver=lambda **_kwargs: {
            "provider": "custom",
            "requested_provider": "custom:gpud-cachyos",
            "base_url": route.base_url,
            "api_key": "runtime-credential",
            "api_mode": "chat_completions",
            "request_overrides": {"extra_body": {"service_tier": "provider-tier"}},
        },
    )

    assert resolved["api_mode"] == "anthropic_messages"
    assert resolved["request_overrides"] == {}
    assert resolved["fallback_model"][0]["request_overrides"] == entry_overrides


def test_agent_init_records_selected_warm_identifier():
    from hermes_cli.warm_resolution import WarmRoute, resolve_warm_agent_init

    route = WarmRoute(
        "llmbox", "custom:gpud", "glimmer-1.5",
        "http://llmbox.test/v1", "http://llmbox.test/gpu/warm",
    )
    resolved = resolve_warm_agent_init(
        {"model": "cachyos:warm"},
        route_resolver=lambda identifier, **_kwargs: route,
        runtime_resolver=lambda **_kwargs: {
            "provider": "custom",
            "requested_provider": "custom:gpud",
            "base_url": route.base_url,
            "api_key": "runtime-credential",
            "api_mode": "chat_completions",
        },
    )

    assert resolved["model"] == "glimmer-1.5"
    assert resolved["warm_identifier"] == "llmbox:warm"
