"""Warm route identity must survive every auxiliary request rebuild."""
from types import SimpleNamespace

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
