"""Regression tests for the native gateway config.get reasoning read (#1087)."""

from types import SimpleNamespace

from gateway import session_config


def test_native_read_uses_the_agents_selected_model_override():
    cfg = {
        "model": {"default": "other/different"},
        "agent": {
            "reasoning_effort": "medium",
            "reasoning_overrides": {"selected/model": "xhigh"},
        },
    }
    agent = SimpleNamespace(model="selected/model", reasoning_config=None)

    result = session_config._reasoning(agent, None, cfg)

    assert result["value"] == "xhigh"


def test_native_read_uses_default_for_unset_effort():
    agent = SimpleNamespace(model="other/model", reasoning_config=None)

    result = session_config._reasoning(agent, None, {"agent": {}})

    assert result["value"] == "default"


def test_native_read_preserves_disabled_reasoning():
    result = session_config._reasoning(
        None, None, {"agent": {"reasoning_effort": False}}
    )

    assert result["value"] == "none"


def test_native_read_preserves_custom_tier_verbatim():
    result = session_config._reasoning(
        None,
        None,
        {"agent": {"reasoning_effort": {"enabled": True, "effort": "Turbo"}}},
    )

    assert result["value"] == "Turbo"
