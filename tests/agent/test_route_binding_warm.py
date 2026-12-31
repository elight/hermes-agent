"""A ``:warm`` fallback bound through ``bind_route_entry`` sends the resolved model.

``resolve_provider_client`` already resolves ``gozer:warm`` to the model gozer
keeps loaded; ``resolve_route_entry_client`` must carry that resolved model
forward instead of binding the literal ``gozer:warm`` name, which gpud answers
with HTTP 404 ``model_not_found``.
"""

from types import SimpleNamespace


def _agent():
    return SimpleNamespace(
        model="primary-model",
        provider="custom",
        requested_provider="custom",
        base_url="http://127.0.0.1:9/v1",
        api_mode="chat_completions",
        api_key="primary-key",
        _primary_runtime=None,
        _transport_cache={},
        _config_context_length=None,
        _credential_pool=None,
        _credential_pool_entry_id=None,
        context_compressor=None,
        _fallback_activated=False,
        _fallback_index=0,
        request_overrides={},
        _anthropic_prompt_cache_policy=lambda **kwargs: (False, False),
        _ensure_lmstudio_runtime_loaded=lambda: None,
    )


def _fake_client():
    return SimpleNamespace(base_url="http://192.168.1.97:8080/v1", api_key="no-key-required")


def test_bind_route_entry_sends_resolved_warm_model(monkeypatch):
    import agent.auxiliary_client as aux
    import agent.client_lifecycle as lifecycle
    import agent.chat_completion_helpers as helpers
    import agent.agent_runtime_helpers as runtime_helpers

    swapped = []

    def fake_resolve_warm_aux_route(provider, model=None, **kwargs):
        assert model == "gozer:warm"
        return (
            "custom:gozer", "mistral-5-nano", "http://192.168.1.97:8080/v1",
            "no-key-required", "chat_completions",
        )

    def fake_resolve_provider_client(provider, model=None, **kwargs):
        assert model in {"gozer:warm", "mistral-5-nano"}
        return _fake_client(), "mistral-5-nano"

    def fake_swap(agent, fb_client, fb_provider, fb_model, fb_base_url, fb_api_mode):
        swapped.append((fb_provider, fb_model, fb_base_url, fb_api_mode))
        agent.client, agent.api_key = fb_client, fb_client.api_key

    monkeypatch.setattr("hermes_cli.warm_resolution.resolve_warm_aux_route", fake_resolve_warm_aux_route)
    monkeypatch.setattr(aux, "resolve_provider_client", fake_resolve_provider_client)
    monkeypatch.setattr(lifecycle, "_swap_fallback_clients", fake_swap)
    monkeypatch.setattr(helpers, "_rebind_fallback_credential_pool", lambda *args, **kwargs: None)
    monkeypatch.setattr(helpers, "_reresolve_fallback_reasoning_config", lambda agent: None)
    monkeypatch.setattr(helpers, "_rescope_fallback_extra_body", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime_helpers, "sync_credential_pool_entry_id", lambda agent: None)

    from agent.route_binding import bind_route_entry

    agent = _agent()
    bound = bind_route_entry(
        agent,
        {"provider": "custom:gozer", "model": "gozer:warm", "api_mode": "chat_completions"},
        "custom:gozer",
        "gozer:warm",
    )

    assert bound == ("primary-model", "custom")
    assert agent.model == "mistral-5-nano"
    assert swapped == [("custom:gozer", "mistral-5-nano",
                        "http://192.168.1.97:8080/v1", "chat_completions")]


def test_resolve_route_entry_client_keeps_ordinary_model(monkeypatch):
    import agent.auxiliary_client as aux

    # Even when the resolver reports a different model, an ordinary entry keeps
    # the model the caller asked for (normalized, as before).
    monkeypatch.setattr(
        aux, "resolve_provider_client",
        lambda provider, model=None, **kwargs: (_fake_client(), "resolver-changed"),
    )

    from agent.route_binding import resolve_route_entry_client

    route = resolve_route_entry_client(
        {"provider": "custom:gozer", "model": "some-model", "api_mode": "chat_completions"},
        "custom:gozer",
        "some-model",
    )

    assert route.model == "some-model"


def test_warm_entry_preserves_explicit_api_mode(monkeypatch):
    import agent.auxiliary_client as aux
    import hermes_cli.warm_resolution as warm

    monkeypatch.setattr(
        warm, "resolve_warm_aux_route",
        lambda *args, **kwargs: (
            "custom:gozer", "mistral-5-nano", "http://192.168.1.97:8080/v1",
            "no-key-required", "codex_responses",
        ),
    )
    seen = {}

    def fake_resolve_provider_client(provider, model=None, **kwargs):
        seen.update(kwargs)
        return _fake_client(), model

    monkeypatch.setattr(aux, "resolve_provider_client", fake_resolve_provider_client)

    from agent.route_binding import resolve_route_entry_client

    route = resolve_route_entry_client(
        {"provider": "custom:gozer", "model": "gozer:warm", "api_mode": "chat_completions"},
        "custom:gozer",
        "gozer:warm",
    )

    assert route.api_mode == "chat_completions"
    assert seen["api_mode"] == "chat_completions"


def test_warm_entry_preserves_original_url_api_mode_hint(monkeypatch):
    import agent.auxiliary_client as aux
    import hermes_cli.warm_resolution as warm

    monkeypatch.setattr(
        warm, "resolve_warm_aux_route",
        lambda *args, **kwargs: (
            "custom:gozer", "mistral-5-nano", "https://api.minimax.io/v1",
            "no-key-required", "chat_completions",
        ),
    )
    seen = {}

    def fake_resolve_provider_client(provider, model=None, **kwargs):
        seen.update(kwargs)
        return _fake_client(), model

    monkeypatch.setattr(aux, "resolve_provider_client", fake_resolve_provider_client)

    from agent.route_binding import resolve_route_entry_client

    route = resolve_route_entry_client(
        {
            "provider": "custom:gozer", "model": "gozer:warm",
            "base_url": "https://api.minimax.io/anthropic",
        },
        "custom:gozer",
        "gozer:warm",
    )

    assert route.api_mode == "anthropic_messages"
    assert seen["api_mode"] == "anthropic_messages"


def test_warm_entry_uses_resolved_mode_when_hint_is_default(monkeypatch):
    import agent.auxiliary_client as aux
    import hermes_cli.warm_resolution as warm

    monkeypatch.setattr(
        warm, "resolve_warm_aux_route",
        lambda *args, **kwargs: (
            "custom:gozer", "mistral-5-nano", "http://192.168.1.97:8080/v1",
            "no-key-required", "anthropic_messages",
        ),
    )
    seen = {}

    def fake_resolve_provider_client(provider, model=None, **kwargs):
        seen.update(kwargs)
        return _fake_client(), model

    monkeypatch.setattr(aux, "resolve_provider_client", fake_resolve_provider_client)

    from agent.route_binding import resolve_route_entry_client

    route = resolve_route_entry_client(
        {"provider": "custom:gozer", "model": "gozer:warm"},
        "custom:gozer",
        "gozer:warm",
    )

    assert route.api_mode == "anthropic_messages"
    assert seen["api_mode"] == "anthropic_messages"
