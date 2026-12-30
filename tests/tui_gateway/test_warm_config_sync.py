"""Config-driven model sync must notice a warm box changing its model."""
from types import SimpleNamespace

from hermes_cli import warm_resolution as warm
from tui_gateway import model_switch as model_switch_module


def test_warm_config_sync_switches_on_the_next_turn(monkeypatch):
    current = {"model": "model-A"}
    monkeypatch.setattr(
        model_switch_module,
        "_config_model_target",
        lambda: ("gozer:warm", "custom:gozer"),
        raising=False,
    )
    monkeypatch.setattr(
        warm,
        "resolve_warm_agent_init",
        lambda init_kwargs, **kwargs: {
            "model": current["model"],
            "provider": "custom",
            "requested_provider": "custom:gozer",
            "base_url": "http://gozer.test/v1",
            "api_key": "test-key-1234567890",
            "api_mode": "chat_completions",
        },
    )
    calls = []
    monkeypatch.setattr(
        model_switch_module,
        "_apply_model_switch",
        lambda sid, session, raw, **kwargs: calls.append(raw),
    )
    session = {
        "agent": SimpleNamespace(model="model-A", provider="custom:gozer"),
    }

    model_switch_module._sync_agent_model_with_config("sid", session)
    assert calls == []

    current["model"] = "model-B"
    model_switch_module._sync_agent_model_with_config("sid", session)
    assert calls == ["model-B --provider custom:gozer"]


def test_warm_config_sync_skips_pinned_session_without_resolving(monkeypatch):
    monkeypatch.setattr(
        model_switch_module,
        "_config_model_target",
        lambda: ("gozer:warm", "custom:gozer"),
        raising=False,
    )

    def unexpected_resolve(*args, **kwargs):
        raise AssertionError("a pinned session must not resolve the configured warm name")

    monkeypatch.setattr(warm, "resolve_warm_agent_init", unexpected_resolve)
    calls = []
    monkeypatch.setattr(
        model_switch_module,
        "_apply_model_switch",
        lambda sid, session, raw, **kwargs: calls.append(raw),
    )
    session = {
        "agent": SimpleNamespace(model="pinned/model"),
        "model_override": {"model": "pinned/model"},
        "config_model_seen": ("old/model", ""),
    }

    model_switch_module._sync_agent_model_with_config("sid", session)

    assert calls == []
