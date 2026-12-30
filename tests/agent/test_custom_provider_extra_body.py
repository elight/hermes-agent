from types import SimpleNamespace

from agent.agent_init import _merge_custom_provider_extra_body




def test_custom_provider_extra_body_preserves_caller_override():
    agent = SimpleNamespace(
        provider="custom",
        model="google/gemma-4-31b-it",
        base_url="https://example.test/v1",
        request_overrides={
            "extra_body": {
                "reasoning_effort": "low",
                "caller_only": True,
            }
        },
    )

    _merge_custom_provider_extra_body(
        agent,
        [
            {
                "name": "gemma",
                "base_url": "https://example.test/v1",
                "model": "google/gemma-4-31b-it",
                "extra_body": {
                    "enable_thinking": True,
                    "reasoning_effort": "high",
                },
            }
        ],
    )

    assert agent.request_overrides["extra_body"] == {
        "enable_thinking": True,
        "reasoning_effort": "low",
        "caller_only": True,
    }




def test_named_custom_provider_extra_body_matches_provider_key():
    agent = SimpleNamespace(
        provider="custom:zai-coding-plan",
        model="glm-5.2",
        base_url="https://api.z.ai/api/coding/paas/v4",
        request_overrides={},
    )

    _merge_custom_provider_extra_body(
        agent,
        [
            {
                "provider_key": "other-provider",
                "name": "Other Provider",
                "base_url": "https://api.z.ai/api/coding/paas/v4",
                "model": "glm-5.2",
                "extra_body": {"enable_thinking": True},
            },
            {
                "provider_key": "zai-coding-plan",
                "name": "Z.AI Coding Plan",
                "base_url": "https://api.z.ai/api/coding/paas/v4/",
                "model": "glm-5.2",
                "extra_body": {"enable_thinking": False},
            },
        ],
    )

    assert agent.request_overrides == {"extra_body": {"enable_thinking": False}}


def test_warm_extra_body_is_scoped_to_requested_route():
    base_url = "https://shared.example.test/v1"
    entries = [
        {
            "provider_key": "gpud-cachyos", "base_url": base_url,
            "model": "cachyos:warm", "extra_body": {"service_tier": "flex"},
        },
        {
            "provider_key": "plain", "base_url": base_url,
            "model": "plain", "extra_body": {"service_tier": "priority"},
        },
    ]
    ordinary = SimpleNamespace(
        provider="custom", model="plain", base_url=base_url, request_overrides={},
    )
    _merge_custom_provider_extra_body(ordinary, entries)
    assert ordinary.request_overrides["extra_body"] == {"service_tier": "priority"}

    warm = SimpleNamespace(
        provider="custom:gpud-cachyos", model="resolved-warm", base_url=base_url,
        warm_identifier="cachyos:warm", request_overrides={},
    )
    _merge_custom_provider_extra_body(warm, entries)
    assert warm.request_overrides["extra_body"] == {"service_tier": "flex"}
