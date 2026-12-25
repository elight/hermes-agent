"""Warm entries in runtime and readiness fallback paths stay on their own box."""
from hermes_cli import fallback_check as fc
from hermes_cli import runtime_provider as rp
from hermes_cli import warm_resolution as warm
from hermes_cli.auth import AuthError
from hermes_cli.warm_resolution import WarmRoute, WarmUnavailableError


def _runtime(provider, model, base_url):
    return {
        "provider": provider,
        "requested_provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": "test-key-1234567890",
        "api_mode": "chat_completions",
        "source": "test",
    }


def _down_or_llmbox(identifier, **kwargs):
    if identifier == "cachyos:warm":
        raise WarmUnavailableError("cachyos is down")
    return WarmRoute(
        "llmbox", "custom:gpud", "glimmer-1.5",
        "http://llmbox.test/v1", "http://llmbox.test/gpu/warm",
    )


def test_runtime_walker_skips_down_warm_entry_before_paid_entry(monkeypatch):
    monkeypatch.setattr(warm, "resolve_warm_route", _down_or_llmbox)

    def resolve(**kwargs):
        target = kwargs.get("target_model")
        if target == "primary-model":
            raise AuthError("primary unavailable", provider="primary", code="auth")
        if target == "cachyos:warm":
            resolver = kwargs.get("warm_route_resolver")
            if resolver is None:
                # The old global-chain path incorrectly substitutes llmbox.
                return _runtime("custom:gpud", "glimmer-1.5", "http://llmbox.test/v1")
            resolver(target)
        if target == "paid-model":
            return _runtime("openrouter", "paid-model", "https://paid.test/v1")
        if target == "glimmer-1.5":
            return _runtime("custom:gpud", "glimmer-1.5", "http://llmbox.test/v1")
        raise AssertionError(target)

    monkeypatch.setattr(rp, "resolve_runtime_provider", resolve)
    config = {
        "fallback_providers": [
            {"provider": "custom:gpud-cachyos", "model": "cachyos:warm"},
            {"provider": "openrouter", "model": "paid-model"},
            {"provider": "custom:gpud", "model": "llmbox:warm"},
        ]
    }

    _runtime_result, entry = rp.resolve_runtime_with_fallback(
        config, requested="primary", target_model="primary-model"
    )
    assert entry is not None
    assert entry["model"] == "paid-model"


def test_static_check_marks_down_warm_entry_unavailable(monkeypatch):
    monkeypatch.setattr(warm, "resolve_warm_route", _down_or_llmbox)

    def resolve(**kwargs):
        target = kwargs.get("target_model")
        if target == "cachyos:warm":
            resolver = kwargs.get("warm_route_resolver")
            if resolver is None:
                return _runtime("custom:gpud", "glimmer-1.5", "http://llmbox.test/v1")
            resolver(target)
        raise AssertionError(target)

    monkeypatch.setattr(rp, "resolve_runtime_provider", resolve)
    result = fc.check_entry_static(
        {"provider": "custom:gpud-cachyos", "model": "cachyos:warm"}
    )

    assert not result.ready
    assert result.status == "warm_unavailable"


def test_static_check_reports_unknown_warm_as_config_error():
    result = fc.check_entry_static({"provider": "custom:gpud", "model": "paid:warm"})

    assert not result.ready
    assert result.error_class == "config"
    assert "unknown warm box" in result.error


def test_runtime_walker_skips_stale_warm_provider_and_uses_paid(monkeypatch):
    def stale_provider(identifier, **kwargs):
        raise warm.WarmResolutionError("provider configuration is missing")

    monkeypatch.setattr(warm, "resolve_warm_route", stale_provider)

    def resolve(**kwargs):
        target = kwargs.get("target_model")
        if target == "primary-model":
            raise AuthError("primary unavailable", provider="primary", code="auth")
        if target == "cachyos:warm":
            raise warm.WarmResolutionError("provider configuration is missing")
        if target == "paid-model":
            return _runtime("openrouter", "paid-model", "https://paid.test/v1")
        raise AssertionError(target)

    monkeypatch.setattr(rp, "resolve_runtime_provider", resolve)
    config = {
        "fallback_providers": [
            {"provider": "custom:gpud-cachyos", "model": "cachyos:warm"},
            {"provider": "openrouter", "model": "paid-model"},
        ]
    }

    _runtime_result, entry = rp.resolve_runtime_with_fallback(
        config, requested="primary", target_model="primary-model"
    )

    assert entry is not None
    assert entry["model"] == "paid-model"
