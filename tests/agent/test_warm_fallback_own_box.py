"""Regression tests for resolving each ``:warm`` fallback against its own box."""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


_ENTRIES = [
    {"provider": "custom:gpud-cachyos", "model": "cachyos:warm"},
    {"provider": "custom:paid", "model": "paid-A"},
    {"provider": "custom:gpud", "model": "llmbox:warm"},
]


def _install_real_warm_resolver(monkeypatch, entries, *, down=()):
    """Use the production warm resolver; fake only box HTTP and provider lookup."""
    import agent.auxiliary_client as aux
    import hermes_cli.warm_resolution as warm
    from hermes_constants import get_hermes_home

    urls = {
        "gozer": "http://gozer.test/v1",
        "cachyos": "http://cachyos.test/v1",
        "llmbox": "http://llmbox.test/v1",
        "paid": "http://paid.test/v1",
    }
    models = {"gozer": "goz-A", "cachyos": "cac-A", "llmbox": "llm-A"}
    providers = {
        "gozer": ("custom:gozer", {"base_url": urls["gozer"]}),
        "cachyos": ("custom:gpud-cachyos", {"base_url": urls["cachyos"]}),
        "llmbox": ("custom:gpud", {"base_url": urls["llmbox"]}),
    }
    warm_urls = {
        box: url.rstrip("/").removesuffix("/v1") + "/gpu/warm"
        for box, url in urls.items()
        if box in models
    }

    def provider_lookup(box):
        return providers[box]

    def opener(request, timeout):
        assert timeout > 0
        for box, warm_url in warm_urls.items():
            if request.full_url == warm_url:
                if box in down:
                    raise urllib.error.URLError(f"{box} is down")
                model = models[box]
                return io.BytesIO(json.dumps({
                    "warm_model": model,
                    "warm": {"model": model, "state": "ready"},
                }).encode())
        raise AssertionError(f"unexpected warm URL: {request.full_url}")

    def runtime_resolver(**kwargs):
        return {
            "provider": "custom",
            "requested_provider": kwargs["requested"],
            "base_url": kwargs.get("explicit_base_url"),
            "api_key": "test-key",
            "api_mode": "chat_completions",
        }

    monkeypatch.setattr(warm, "_default_provider_lookup", provider_lookup)
    monkeypatch.setattr(warm, "_default_runtime_resolver", runtime_resolver)
    monkeypatch.setattr(warm.urllib.request, "urlopen", opener)

    # The global chain is needed by the old resolver when it incorrectly searches
    # for another warm box while resolving one list entry.
    home = get_hermes_home()
    (home / "config.yaml").write_text(
        json.dumps({"fallback_providers": entries}), encoding="utf-8"
    )
    from hermes_cli import config as config_mod
    for name in ("invalidate_config_cache", "clear_config_cache"):
        if hasattr(config_mod, name):
            getattr(config_mod, name)()

    provider_urls = {
        "custom:gozer": urls["gozer"],
        "custom:gpud-cachyos": urls["cachyos"],
        "custom:gpud": urls["llmbox"],
        "custom:paid": urls["paid"],
    }

    def resolve_provider_client(provider, model=None, **kwargs):
        # Keep the real warm resolver in this path. In particular, on the old
        # head a down entry can still be replaced by another box here.
        resolved_provider, resolved_model, base_url, api_key, _api_mode = (
            warm.resolve_warm_aux_route(
                provider=provider,
                model=model,
                base_url=kwargs.get("explicit_base_url"),
                api_key=kwargs.get("explicit_api_key"),
                api_mode=kwargs.get("api_mode"),
                fallback_entries=kwargs.get("fallback_entries"),
                runtime_resolver=runtime_resolver,
            )
        )
        client = MagicMock()
        client.base_url = base_url or provider_urls.get(resolved_provider, urls["gozer"])
        client.api_key = api_key or "test-key"
        return client, resolved_model

    monkeypatch.setattr(aux, "resolve_provider_client", resolve_provider_client)
    return urls


def _make_agent(entries, base_url):
    from run_agent import AIAgent

    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key",
            base_url=base_url,
            model="goz-A",
            provider="custom:gozer",
            requested_provider="custom:gozer",
            api_mode="chat_completions",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            enabled_toolsets=[],
            fallback_model=entries,
        )
    agent.client = MagicMock()
    agent.model = "goz-A"
    agent.provider = "custom:gozer"
    agent.requested_provider = "custom:gozer"
    agent.base_url = base_url
    agent.api_key = "test-key"
    agent.api_mode = "chat_completions"
    agent._fallback_chain = [dict(entry) for entry in entries]
    agent._fallback_index = 0
    agent._unavailable_fallback_keys = set()
    agent._fallback_activated = False
    return agent


def test_warm_main_fallback_list_stays_literal_for_lazy_own_box_resolution(monkeypatch):
    _install_real_warm_resolver(monkeypatch, _ENTRIES, down={"cachyos"})

    from hermes_cli.warm_resolution import resolve_warm_agent_init

    resolved = resolve_warm_agent_init({
        "model": "gozer:warm",
        "fallback_model": _ENTRIES,
    })

    assert [entry["model"] for entry in resolved["fallback_model"]] == [
        "cachyos:warm", "paid-A", "llmbox:warm",
    ]
    assert resolved["fallback_model"][0] == _ENTRIES[0]
    assert resolved["fallback_model"][1] == _ENTRIES[1]
    assert resolved["fallback_model"][2] == _ENTRIES[2]


def test_ordinary_main_skips_down_warm_entry_and_uses_paid_next(monkeypatch):
    urls = _install_real_warm_resolver(monkeypatch, _ENTRIES, down={"cachyos"})
    agent = _make_agent(_ENTRIES, urls["gozer"])

    assert agent._try_activate_fallback() is True
    assert agent.model == "paid-A"
    assert agent.provider == "custom:paid"
    assert agent._fallback_index == 2


def test_live_check_down_warm_entry_is_not_ready(monkeypatch):
    entries = [_ENTRIES[0], _ENTRIES[2]]
    _install_real_warm_resolver(monkeypatch, entries, down={"cachyos"})

    import agent.auxiliary_client as aux
    from hermes_cli import fallback_check as fc

    calls = []

    def fake_create(client, kwargs, task=None, **options):
        calls.append(kwargs["model"])
        return SimpleNamespace(
            model=kwargs["model"],
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="OK"), finish_reason="stop"
            )],
        )

    monkeypatch.setattr(aux, "_create_with_progress_once", fake_create)
    entry = entries[0]
    result = fc.check_entry_live(
        entry,
        fc.EntryCheck(
            provider=entry["provider"], model=entry["model"],
            configured=True, auth_ready=True,
        ),
    )

    assert result.inference_ready is False
    assert calls == []


def test_init_fallback_skips_down_warm_entry_before_ordinary(monkeypatch):
    _install_real_warm_resolver(monkeypatch, _ENTRIES, down={"cachyos"})
    import agent.auxiliary_client as aux
    from agent import agent_init

    real_resolve = aux.resolve_provider_client

    def resolve(provider, model=None, **kwargs):
        if model == "ordinary-primary":
            return None, None
        return real_resolve(provider, model, **kwargs)

    monkeypatch.setattr(aux, "resolve_provider_client", resolve)
    monkeypatch.setattr(agent_init, "_client_kwargs_from_routed", lambda *_args: {})
    monkeypatch.setattr(agent_init, "recompute_init_fallback_api_mode", lambda *_args: None)
    agent = SimpleNamespace(
        provider="deepseek", model="ordinary-primary", requested_provider="deepseek",
    )

    result = agent_init._routed_client_kwargs(
        agent, [_ENTRIES[0], _ENTRIES[1]], None,
    )

    assert result == {}
    assert agent.model == "paid-A"
    assert agent.provider == "custom:paid"


def test_aux_fallback_chain_skips_down_warm_entry_before_ordinary(monkeypatch):
    _install_real_warm_resolver(monkeypatch, _ENTRIES, down={"cachyos"})
    import agent.auxiliary_client as aux

    monkeypatch.setattr(
        aux, "_get_auxiliary_task_config",
        lambda _task: {"fallback_chain": [_ENTRIES[0], _ENTRIES[1]]},
    )

    _client, model, _label = aux._try_configured_fallback_chain(
        "compression", "custom:gozer",
    )

    assert model == "paid-A"
