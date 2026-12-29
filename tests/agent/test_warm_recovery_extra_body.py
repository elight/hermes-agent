"""Warm route identity must survive every auxiliary request rebuild."""
from types import SimpleNamespace

import pytest

import agent.auxiliary_client as aux
from hermes_cli import config
from hermes_cli import fallback_check as fc


BASE_URL = "http://127.0.0.1:9/v1"
WARM_ENTRY = {
    "provider": "custom:gpud-cachyos",
    "provider_key": "gpud-cachyos",
    "base_url": BASE_URL,
    "model": "cachyos:warm",
    "api_mode": "chat_completions",
    "extra_body": {"service_tier": "flex"},
}


def _patch_warm_entry(monkeypatch):
    monkeypatch.setattr(config, "get_compatible_custom_providers", lambda _cfg: [WARM_ENTRY])
    monkeypatch.setattr(config, "load_config_readonly", dict)


def _messages():
    return [{"role": "user", "content": "test"}]


def test_same_provider_retry_preserves_warm_entry_extra_body(monkeypatch):
    _patch_warm_entry(monkeypatch)
    prepared = SimpleNamespace(
        effective_timeout=1.0,
        effective_extra_body={},
        resolved_provider="custom:gpud-cachyos",
        final_model="cachy-B",
        resolved_base_url=BASE_URL,
        resolved_api_key="key",
        resolved_api_mode="chat_completions",
    )
    monkeypatch.setattr(aux, "_prepare_aux_request", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(aux, "_lock_gate", lambda *args, **kwargs: None)

    _req, retry_kwargs, _candidate_kwargs = aux._plan_aux_call(
        "compression",
        async_mode=False,
        provider="custom:gpud-cachyos",
        model="cachyos:warm",
        base_url=BASE_URL,
        api_key="key",
        main_runtime={},
        messages=_messages(),
        temperature=None,
        max_tokens=None,
        tools=None,
        timeout=1.0,
        extra_body={},
        reasoning_config=None,
        extra_headers=None,
        api_mode="chat_completions",
        route_info={},
        warm_identifier="cachyos:warm",
    )
    client = SimpleNamespace(base_url=BASE_URL)
    monkeypatch.setattr(aux, "_get_cached_client", lambda *args, **kwargs: (client, "cachy-B"))
    monkeypatch.setattr(aux, "_effective_provider_for_client", lambda _client, provider: provider)

    _retry_client, kwargs = aux._prepare_same_provider_retry(
        **retry_kwargs,
        resolved_provider="custom:gpud-cachyos",
        resolved_model="cachy-A",
        async_mode=False,
    )

    assert kwargs.get("extra_body") == {"service_tier": "flex"}


def test_fallback_candidate_preserves_warm_entry_extra_body(monkeypatch):
    _patch_warm_entry(monkeypatch)
    monkeypatch.setattr(
        aux,
        "_replan_synchronous_cache_sections",
        lambda messages, tools, destination: (messages, tools),
    )
    destination = aux._fallback_destination_from_entry(
        WARM_ENTRY, SimpleNamespace(base_url=BASE_URL), "cachy-B"
    )

    kwargs = aux._fallback_request_kwargs(
        destination,
        task="compression",
        messages=_messages(),
        tools=None,
        temperature=None,
        max_tokens=None,
        effective_timeout=1.0,
        effective_extra_body={},
        reasoning_config=None,
        fallback_entry=WARM_ENTRY,
        task_config={},
        apply_fast_lane=False,
    )

    assert kwargs.get("extra_body") == {"service_tier": "flex"}


def test_live_fallback_check_preserves_warm_entry_extra_body(monkeypatch):
    _patch_warm_entry(monkeypatch)
    client = SimpleNamespace(base_url=BASE_URL, api_key="key")
    monkeypatch.setattr(
        "agent.route_binding.resolve_route_entry_client",
        lambda *args, **kwargs: SimpleNamespace(client=client, model="cachy-B"),
    )
    monkeypatch.setattr(fc, "_without_sdk_retries", lambda client: client)
    monkeypatch.setattr("hermes_cli.timeouts.get_provider_request_timeout", lambda *args: 1.0)
    sent = {}

    def fake_create(_client, kwargs, _task=None, **_options):
        sent.update(kwargs)
        return SimpleNamespace(
            model=kwargs["model"],
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="OK"), finish_reason="stop"
            )],
        )

    monkeypatch.setattr(aux, "_create_with_progress_once", fake_create)
    entry = dict(WARM_ENTRY)
    result = fc.EntryCheck(
        provider=entry["provider"], model=entry["model"], configured=True, auth_ready=True
    )

    fc.check_entry_live(entry, result)

    assert sent.get("extra_body") == {"service_tier": "flex"}


def test_fallback_auth_rebuild_preserves_warm_entry_extra_body(monkeypatch):
    _patch_warm_entry(monkeypatch)
    monkeypatch.setattr(
        aux,
        "_replan_synchronous_cache_sections",
        lambda messages, tools, destination: (messages, tools),
    )
    monkeypatch.setattr(aux, "_fallback_entry_timeout", lambda *_args: None)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: {})
    monkeypatch.setattr(aux, "_fallback_chain_entry", lambda *_args: WARM_ENTRY)
    client = SimpleNamespace(base_url=BASE_URL)
    client._hermes_fallback_destination = aux._fallback_destination_from_entry(
        WARM_ENTRY, client, "cachy-B"
    )

    _destination, _kwargs, rebuild = aux._plan_fallback_candidate(
        client,
        "cachy-B",
        "fallback_chain[0](custom:gpud-cachyos)",
        task="compression",
        effective_timeout=1.0,
        apply_fast_lane=False,
        messages=_messages(),
        tools=None,
        temperature=None,
        max_tokens=None,
        effective_extra_body={},
        reasoning_config=None,
    )
    _retry_destination, retry_kwargs = rebuild("custom:gpud-cachyos", client, "cachy-C")

    assert retry_kwargs.get("extra_body") == {"service_tier": "flex"}


def test_live_fallback_check_supports_bare_named_custom_alias(monkeypatch):
    _patch_warm_entry(monkeypatch)
    client = SimpleNamespace(base_url=BASE_URL, api_key="key")
    monkeypatch.setattr(
        "agent.route_binding.resolve_route_entry_client",
        lambda *args, **kwargs: SimpleNamespace(client=client, model="cachy-B"),
    )
    monkeypatch.setattr(fc, "_without_sdk_retries", lambda client: client)
    monkeypatch.setattr("hermes_cli.timeouts.get_provider_request_timeout", lambda *args: 1.0)
    sent = {}

    def fake_create(_client, kwargs, _task=None, **_options):
        sent.update(kwargs)
        return SimpleNamespace(
            model=kwargs["model"],
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="OK"), finish_reason="stop"
            )],
        )

    monkeypatch.setattr(aux, "_create_with_progress_once", fake_create)
    entry = dict(WARM_ENTRY, provider="gpud-cachyos")
    result = fc.EntryCheck(
        provider=entry["provider"], model=entry["model"], configured=True, auth_ready=True
    )

    fc.check_entry_live(entry, result)

    assert sent.get("extra_body") == {"service_tier": "flex"}


@pytest.mark.parametrize("prepared_warm", ["cachyos:warm", None])
def test_plan_aux_call_preserves_prepared_fallback_warm_identity(monkeypatch, prepared_warm):
    prepared = SimpleNamespace(
        effective_timeout=1.0,
        effective_extra_body={},
        resolved_provider="fallback_chain[0](custom:gpud-cachyos)",
        final_model="cachy-B",
        resolved_base_url=BASE_URL,
        resolved_api_key="key",
        resolved_api_mode="chat_completions",
        warm_identifier=prepared_warm,
    )
    monkeypatch.setattr(aux, "_prepare_aux_request", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(aux, "_lock_gate", lambda *args, **kwargs: None)

    _req, retry_kwargs, _candidate_kwargs = aux._plan_aux_call(
        "compression",
        async_mode=False,
        provider="custom:primary",
        model="primary-model",
        base_url=BASE_URL,
        api_key="key",
        main_runtime={},
        messages=_messages(),
        temperature=None,
        max_tokens=None,
        tools=None,
        timeout=1.0,
        extra_body={},
        reasoning_config=None,
        extra_headers=None,
        api_mode="chat_completions",
        route_info={},
        resolved_route=(
            "custom:primary", "primary-model", BASE_URL, "key", "chat_completions"
        ),
        warm_identifier="primary:warm",
    )

    assert retry_kwargs["warm_identifier"] == prepared_warm


@pytest.mark.parametrize("async_mode", [False, True])
def test_unavailable_primary_uses_fallback_destination_for_initial_kwargs(monkeypatch, async_mode):
    _patch_warm_entry(monkeypatch)
    fallback_client = SimpleNamespace(base_url=BASE_URL, api_key="fallback-key")
    fallback_client._hermes_fallback_destination = aux._fallback_destination_from_entry(
        WARM_ENTRY, fallback_client, "cachy-B"
    )
    if async_mode:
        async_client = SimpleNamespace(base_url=BASE_URL, api_key="fallback-key")
        monkeypatch.setattr("openai.AsyncOpenAI", lambda **_kwargs: async_client)
        monkeypatch.setattr("agent.auxiliary_async_rebuild.async_api_key", lambda _client: "fallback-key")
        monkeypatch.setattr("agent.auxiliary_async_rebuild.configured_default_headers", lambda _client: {})
    monkeypatch.setattr(aux, "_get_cached_client", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(
        aux,
        "_try_configured_fallback_for_unavailable_client",
        lambda *_args: (
            fallback_client,
            "cachy-B",
            "fallback_chain[0](custom:gpud-cachyos)",
        ),
    )
    monkeypatch.setattr(aux, "_get_task_extra_body", lambda _task: {})
    monkeypatch.setattr(aux, "_effective_aux_timeout", lambda *_args: 1.0)

    prepared = aux._prepare_aux_request(
        "title_generation",
        provider="custom:primary",
        model="primary-model",
        base_url=BASE_URL,
        api_key="primary-key",
        main_runtime={},
        messages=_messages(),
        temperature=None,
        max_tokens=None,
        tools=None,
        timeout=1.0,
        extra_body={},
        reasoning_config=None,
        extra_headers=None,
        api_mode="chat_completions",
        route_info={},
        async_mode=async_mode,
        resolved_route=(
            "custom:primary", "primary-model", BASE_URL, "primary-key", "chat_completions"
        ),
        warm_identifier="primary:warm",
    )

    assert prepared.request_provider == "fallback_chain[0](custom:gpud-cachyos)"
    assert prepared.warm_identifier == "cachyos:warm"
    assert prepared.kwargs.get("extra_body") == {"service_tier": "flex"}


@pytest.mark.parametrize("conversion", ["sdk", "adapter"])
def test_async_conversion_preserves_fallback_destination(monkeypatch, conversion):
    destination = aux._fallback_destination_from_entry(
        WARM_ENTRY, SimpleNamespace(base_url=BASE_URL), "cachy-B"
    )
    if conversion == "sdk":
        sync_client = SimpleNamespace(base_url=BASE_URL, api_key="key")
        async_client = SimpleNamespace(base_url=BASE_URL, api_key="key")
        monkeypatch.setattr("openai.AsyncOpenAI", lambda **_kwargs: async_client)
        monkeypatch.setattr("agent.auxiliary_async_rebuild.async_api_key", lambda _client: "key")
        monkeypatch.setattr("agent.auxiliary_async_rebuild.configured_default_headers", lambda _client: {})
    else:
        class AsyncAdapter:
            def __init__(self, sync_client):
                self.sync_client = sync_client

        class SyncAdapter:
            HERMES_ASYNC_CLIENT = AsyncAdapter
            base_url = BASE_URL
            api_key = "key"

        sync_client = SyncAdapter()
    sync_client._hermes_fallback_destination = destination

    converted, model = aux._to_async_client(sync_client, "cachy-B")

    assert model == "cachy-B"
    assert converted._hermes_fallback_destination is destination


def test_fallback_destination_reconstructs_main_chain_entry(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    monkeypatch.setattr("hermes_cli.fallback_config.get_fallback_chain", lambda _cfg: [WARM_ENTRY])
    client = SimpleNamespace(base_url=BASE_URL)

    destination = aux._fallback_destination(
        "title_generation", client, "cachy-B",
        "fallback_providers[0](custom:gpud-cachyos)",
    )

    assert destination.provider == "custom:gpud-cachyos"
    assert destination.warm_identifier == "cachyos:warm"


def test_main_fallback_chain_returns_its_entry_label(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    monkeypatch.setattr("hermes_cli.fallback_config.get_fallback_chain", lambda _cfg: [WARM_ENTRY])
    client = SimpleNamespace(base_url=BASE_URL)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda _entry: (client, "cachy-B"))
    monkeypatch.setattr(aux, "_is_provider_unhealthy", lambda *_args, **_kwargs: False)

    _client, _model, label = aux._try_main_fallback_chain(
        "title_generation", failed_provider="auto"
    )

    assert label == "fallback_providers[0](custom:gpud-cachyos)"


def test_build_call_kwargs_warm_catalog_does_not_leak(monkeypatch):
    entry = dict(WARM_ENTRY, models={"ordinary-model": {}, "cachy-A": {}})
    monkeypatch.setattr(config, "get_compatible_custom_providers", lambda _cfg: [entry])
    monkeypatch.setattr(config, "load_config_readonly", dict)

    ordinary = aux._build_call_kwargs(
        "custom", "ordinary-model", _messages(), base_url=BASE_URL
    )
    wrong_identifier = aux._build_call_kwargs(
        "custom:gpud-cachyos", "cachy-A", _messages(), base_url=BASE_URL,
        warm_identifier="gozer:warm",
    )
    correct = aux._build_call_kwargs(
        "custom:gpud-cachyos", "cachy-B", _messages(), base_url=BASE_URL,
        warm_identifier="cachyos:warm",
    )

    assert "extra_body" not in ordinary
    assert "extra_body" not in wrong_identifier
    assert correct.get("extra_body") == {"service_tier": "flex"}


def test_auto_unavailable_client_uses_attached_fallback_destination(monkeypatch):
    _patch_warm_entry(monkeypatch)
    fallback_client = SimpleNamespace(base_url=BASE_URL, api_key="fallback-key")
    fallback_client._hermes_fallback_destination = aux._fallback_destination_from_entry(
        WARM_ENTRY, fallback_client, "cachy-B"
    )
    builds = iter([(None, None), (fallback_client, "cachy-B")])
    monkeypatch.setattr(aux, "_get_cached_client", lambda *args, **kwargs: next(builds))
    monkeypatch.setattr(aux, "_get_task_extra_body", lambda _task: {})
    monkeypatch.setattr(aux, "_effective_aux_timeout", lambda *_args: 1.0)

    prepared = aux._prepare_aux_request(
        "title_generation",
        provider="auto",
        model="primary-model",
        base_url=None,
        api_key=None,
        main_runtime={},
        messages=_messages(),
        temperature=None,
        max_tokens=None,
        tools=None,
        timeout=1.0,
        extra_body={},
        reasoning_config=None,
        extra_headers=None,
        api_mode="chat_completions",
        route_info={},
        async_mode=False,
        resolved_route=("auto", "primary-model", None, None, "chat_completions"),
        warm_identifier="primary:warm",
    )

    assert prepared.warm_identifier == "cachyos:warm"
    assert prepared.kwargs.get("extra_body") == {"service_tier": "flex"}


def test_ladder_lock_gate_uses_provider_not_display_label(monkeypatch):
    seen = []
    monkeypatch.setattr(aux, "_lock_gate", lambda provider, **_kwargs: seen.append(provider))
    req = SimpleNamespace(
        resolved_provider="auto",
        resolved_api_mode="chat_completions",
        resolved_base_url="https://openrouter.ai/api/v1",
        final_model="test/model",
    )
    fallback_label = "fallback_providers[0](openrouter)"
    fallback_step = aux._LadderStep(
        "fallback",
        (SimpleNamespace(base_url="https://openrouter.ai/api/v1"), "test/model", fallback_label),
    )
    retry_step = aux._LadderStep(
        "retry_same_provider", (fallback_label, "test/model", ())
    )

    _kind, _args, _kwargs = aux._ladder_step_call(fallback_step, req, {}, {})
    _kind, _args, _kwargs = aux._ladder_step_call(retry_step, req, {}, {})

    assert seen == ["openrouter", "openrouter"]
