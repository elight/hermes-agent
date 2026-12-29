"""Tests for custom-provider model matching (extra_body / service_tier drop bug).

July 2026 incident: a custom provider with a multi-model catalog
(``models: {gpt-5.5: {}, gpt-5.6-terra: {}, ...}``) and a ``model``/
``default_model`` differing from the session model failed
``_custom_provider_model_matches``, so ``extra_body: {service_tier: flex}``
was silently dropped — every request billed at standard tier (~2.3x).
"""

from agent.agent_init import (
    _custom_provider_extra_body_for_agent,
    _custom_provider_model_matches,
)

BASE = "https://api.openai.com/v1"


def _entry(**over):
    e = {
        "name": "openai",
        "base_url": BASE,
        "extra_body": {"service_tier": "flex"},
    }
    e.update(over)
    return e


class TestModelMatches:


    def test_catalog_miss_falls_back_to_model_field(self):
        e = _entry(model="gpt-5.5", models={"gpt-5.5": {}})
        assert _custom_provider_model_matches("gpt-5.5", e)
        assert not _custom_provider_model_matches("gpt-4o", e)


    def test_warm_entry_matches_concrete_warm_model(self):
        entry = _entry(
            model="cachyos:warm",
            provider_key="gpud-cachyos",
            base_url="http://192.168.1.164:8080/v1",
        )
        assert _custom_provider_model_matches(
            "qwen4-35b-a3b", entry, warm_identifier="cachyos:warm"
        )
        got = _custom_provider_extra_body_for_agent(
            provider="custom:gpud-cachyos",
            model="qwen4-35b-a3b",
            base_url="http://192.168.1.164:8080/v1",
            custom_providers=[entry],
            warm_identifier="cachyos:warm",
        )
        assert got == {"service_tier": "flex"}

    def test_catalog_case_insensitive(self):
        e = _entry(models={"GPT-5.6-Terra": {}})
        assert _custom_provider_model_matches("gpt-5.6-terra", e)

    def test_warm_catalog_entry_is_scoped_to_its_own_route(self):
        entry = _entry(
            model="cachyos:warm",
            provider_key="gpud-cachyos",
            models={"ordinary-model": {}, "cachy-A": {}},
        )
        assert not _custom_provider_model_matches("ordinary-model", entry)
        assert not _custom_provider_model_matches(
            "cachy-A", entry, warm_identifier="gozer:warm"
        )
        assert _custom_provider_model_matches(
            "cachy-B", entry, warm_identifier="cachyos:warm"
        )
        assert _custom_provider_model_matches("cachyos:warm", entry)


class TestExtraBodyResolution:
    def test_multi_model_provider_yields_extra_body(self):
        # The exact sweeper-profile shape that failed in production.
        entry = _entry(
            model="gpt-5.5",
            models={"gpt-5.5": {}, "gpt-5.6-sol": {}, "gpt-5.6-terra": {}},
        )
        got = _custom_provider_extra_body_for_agent(
            provider="custom", model="gpt-5.6-terra",
            base_url=BASE, custom_providers=[entry],
        )
        assert got == {"service_tier": "flex"}

    def test_non_catalog_model_gets_no_override(self):
        entry = _entry(model="gpt-5.5", models={"gpt-5.5": {}})
        got = _custom_provider_extra_body_for_agent(
            provider="custom", model="gpt-4o",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None

    def test_non_custom_provider_unaffected(self):
        entry = _entry(models={"gpt-5.6-terra": {}})
        got = _custom_provider_extra_body_for_agent(
            provider="openrouter", model="gpt-5.6-terra",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None

    def test_ordinary_model_does_not_inherit_warm_entry_extra_body(self):
        warm = _entry(
            model="cachyos:warm",
            provider_key="gpud-cachyos",
            base_url=BASE,
            extra_body={"service_tier": "flex"},
        )
        plain = _entry(
            model="plain",
            provider_key="plain",
            base_url=BASE,
            extra_body={"service_tier": "priority"},
        )
        got = _custom_provider_extra_body_for_agent(
            provider="custom", model="plain", base_url=BASE,
            custom_providers=[warm, plain],
        )
        assert got == {"service_tier": "priority"}

        warm_only = _custom_provider_extra_body_for_agent(
            provider="custom", model="plain", base_url=BASE,
            custom_providers=[warm],
        )
        assert warm_only is None

    def test_bare_named_custom_alias_matches_only_its_own_entry(self):
        warm = _entry(
            name="My Gateway",
            model="cachyos:warm",
            provider_key="gpud-cachyos",
            base_url=BASE,
            extra_body={"service_tier": "flex"},
        )
        got = _custom_provider_extra_body_for_agent(
            provider="gpud-cachyos", model="cachy-B", base_url=BASE,
            custom_providers=[warm], warm_identifier="cachyos:warm",
        )
        assert got == {"service_tier": "flex"}
        display_alias = _custom_provider_extra_body_for_agent(
            provider="my-gateway", model="cachy-B", base_url=BASE,
            custom_providers=[warm], warm_identifier="cachyos:warm",
        )
        assert display_alias == {"service_tier": "flex"}
        assert _custom_provider_extra_body_for_agent(
            provider="unknown-provider", model="cachy-B", base_url=BASE,
            custom_providers=[warm], warm_identifier="cachyos:warm",
        ) is None
        assert _custom_provider_extra_body_for_agent(
            provider="gpud-cachyos", model="cachy-B", base_url="https://other.example/v1",
            custom_providers=[warm], warm_identifier="cachyos:warm",
        ) is None
