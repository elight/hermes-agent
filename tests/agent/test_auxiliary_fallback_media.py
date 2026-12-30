"""Fallback display labels must not change provider-specific wire conversion."""
from types import SimpleNamespace

import agent.auxiliary_client as aux
from hermes_cli import config
from hermes_cli import fallback_config


MINIMAX_BASE_URL = "https://api.minimax.com/v1"
IMAGE_URL = "https://example.test/image.png"


def test_main_fallback_converts_image_blocks_for_minimax(monkeypatch):
    entry = {
        "provider": "minimax",
        "model": "minimax-model",
        "base_url": MINIMAX_BASE_URL,
    }
    client = SimpleNamespace(base_url=MINIMAX_BASE_URL, api_key="key")
    monkeypatch.setattr(config, "load_config_readonly", dict)
    monkeypatch.setattr(fallback_config, "get_fallback_chain", lambda _cfg: [entry])
    monkeypatch.setattr(aux, "_try_main_provider_route", lambda *args: None)
    monkeypatch.setattr(
        aux, "_try_configured_fallback_chain", lambda *args, **kwargs: (None, None, "")
    )
    monkeypatch.setattr(
        aux, "_failed_backend_skip", lambda *args, **kwargs: (lambda *_args: False)
    )
    monkeypatch.setattr(aux, "_is_provider_unhealthy", lambda *args, **kwargs: False)
    monkeypatch.setattr(aux, "_context_too_small", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        aux, "resolve_provider_client", lambda *args, **kwargs: (client, "minimax-model")
    )

    resolved_client, resolved_model, effective_provider = aux._resolve_auto_route(
        main_runtime={}, task="title_generation"
    )
    assert resolved_client is client
    client._hermes_aux_effective_provider = effective_provider
    monkeypatch.setattr(
        aux, "_get_cached_client", lambda *args, **kwargs: (client, resolved_model)
    )
    monkeypatch.setattr(
        aux, "_resolve_task_provider_model",
        lambda *args, **kwargs: ("auto", resolved_model, None, None, "chat_completions"),
    )
    monkeypatch.setattr(aux, "_get_task_extra_body", lambda _task: {})
    monkeypatch.setattr(aux, "_effective_aux_timeout", lambda *_args: 1.0)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": IMAGE_URL}}
            ],
        }
    ]
    prepared = aux._prepare_aux_request(
        "title_generation",
        provider="auto",
        model=resolved_model,
        base_url=None,
        api_key=None,
        main_runtime={},
        messages=messages,
        temperature=None,
        max_tokens=None,
        tools=None,
        timeout=None,
        extra_body=None,
        reasoning_config=None,
        extra_headers=None,
        api_mode="chat_completions",
        route_info={},
        async_mode=False,
    )

    block = prepared.kwargs["messages"][0]["content"][0]
    assert block["type"] == "image"
    assert block["source"] == {"type": "url", "url": IMAGE_URL}
