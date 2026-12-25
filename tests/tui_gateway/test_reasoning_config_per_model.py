"""Reasoning resolution tests for the TUI gateway config read.

Regression for vory-dev/vory#1087: ``config.get reasoning`` must use the same
per-model setting as inference and must not invent Medium for an unset value.
"""

from types import SimpleNamespace

import pytest

import tui_gateway.server as tui_server


class TestTUIPerModelReasoningConfig:
    """Test tui_gateway _load_reasoning_config respects per-model overrides."""

    def test_per_model_override_takes_precedence(self, monkeypatch):
        """Per-model override wins over global reasoning_effort."""
        fake_cfg = {
            "model": {"default": "anthropic/claude-opus-4.5"},
            "agent": {
                "reasoning_effort": "medium",
                "reasoning_overrides": {
                    "anthropic/claude-opus-4.5": "xhigh",
                },
            },
        }
        monkeypatch.setattr(tui_server, "_load_cfg", lambda: fake_cfg)

        result = tui_server._load_reasoning_config()
        assert result is not None
        assert result["enabled"] is True
        assert result["effort"] == "xhigh"

    def test_global_fallback_when_no_override(self, monkeypatch):
        """Global reasoning_effort applies when no per-model override matches."""
        fake_cfg = {
            "model": {"default": "gpt-5"},
            "agent": {
                "reasoning_effort": "high",
                "reasoning_overrides": {
                    "anthropic/claude-opus-4.5": "xhigh",
                },
            },
        }
        monkeypatch.setattr(tui_server, "_load_cfg", lambda: fake_cfg)

        result = tui_server._load_reasoning_config()
        assert result is not None
        assert result["effort"] == "high"

    def test_spelling_tolerant_match(self, monkeypatch):
        """Override matches even with different spelling (provider prefix)."""
        fake_cfg = {
            "model": {"default": "claude-opus-4.5"},
            "agent": {
                "reasoning_effort": "medium",
                "reasoning_overrides": {
                    "anthropic/claude-opus-4.5": "high",  # key has prefix, model doesn't
                },
            },
        }
        monkeypatch.setattr(tui_server, "_load_cfg", lambda: fake_cfg)

        result = tui_server._load_reasoning_config()
        assert result is not None
        assert result["effort"] == "high"

    def test_parity_with_gateway_loader(self, monkeypatch):
        """TUI and gateway loaders return identical results for same config."""
        import gateway.run as gateway_run

        fake_cfg = {
            "model": {"default": "openrouter/anthropic/claude-sonnet-4.6"},
            "agent": {
                "reasoning_effort": "low",
                "reasoning_overrides": {
                    "claude-sonnet-4.6": "high",
                },
            },
        }
        monkeypatch.setattr(tui_server, "_load_cfg", lambda: fake_cfg)
        monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: fake_cfg)

        tui_result = tui_server._load_reasoning_config()
        gw_result = gateway_run.GatewayRunner._load_reasoning_config()
        assert tui_result == gw_result


def _patch_config_reasoning(monkeypatch, cfg, *, model="", sessions=None):
    monkeypatch.setattr(tui_server, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(tui_server, "_resolve_model", lambda: model)
    monkeypatch.setattr(tui_server, "_sessions", sessions or {})


def _read_config_reasoning(monkeypatch, cfg, *, model="", sessions=None, session_id=""):
    """Read the public config.get reasoning payload with a selected launch or session route."""
    _patch_config_reasoning(monkeypatch, cfg, model=model, sessions=sessions)
    response = tui_server._methods["config.get"](
        "rid-reasoning", {"key": "reasoning", "session_id": session_id}
    )
    assert "error" not in response, response
    return response["result"]


def _read_cfg_get_reasoning(monkeypatch, cfg, *, model="", sessions=None, session_id=""):
    """Call the rebound _cfg_get_reasoning handler directly for unset-shape regressions."""
    _patch_config_reasoning(monkeypatch, cfg, model=model, sessions=sessions)
    return vars(tui_server)["_cfg_get_reasoning"]({"session_id": session_id})


class TestConfigGetReasoning:
    """The read path must use the same effective reasoning setting as inference."""

    def test_sessionless_read_uses_selected_model_override(self, monkeypatch):
        cfg = {
            "model": {"default": "other/model"},
            "agent": {
                "reasoning_effort": "medium",
                "reasoning_overrides": {"anthropic/claude-opus-4.5": "xhigh"},
            },
        }

        result = _read_config_reasoning(
            monkeypatch, cfg, model="anthropic/claude-opus-4.5"
        )

        assert result["value"] == "xhigh"

    def test_sessionless_read_uses_default_for_unset_effort(self, monkeypatch):
        result = _read_config_reasoning(
            monkeypatch,
            {"model": {"default": "other/model"}, "agent": {}},
            model="other/model",
        )

        assert result["value"] == "default"

    def test_session_route_uses_its_own_model_override(self, monkeypatch):
        cfg = {
            "model": {"default": "other/model"},
            "agent": {
                "reasoning_effort": "medium",
                "reasoning_overrides": {"anthropic/claude-opus-4.5": "xhigh"},
            },
        }
        agent = SimpleNamespace(
            model="anthropic/claude-opus-4.5",
            provider="anthropic",
            reasoning_config=None,
        )

        result = _read_config_reasoning(
            monkeypatch,
            cfg,
            sessions={"s1": {"agent": agent}},
            session_id="s1",
        )

        assert result["value"] == "xhigh"

    def test_session_override_precedes_live_agent_config(self, monkeypatch):
        agent = SimpleNamespace(
            model="other/model",
            provider="other",
            reasoning_config={"enabled": True, "effort": "high"},
        )
        session = {
            "agent": agent,
            "create_reasoning_override": {"enabled": True, "effort": "low"},
        }

        result = _read_config_reasoning(
            monkeypatch,
            {"agent": {"reasoning_effort": "medium"}},
            sessions={"s1": session},
            session_id="s1",
        )

        assert result["value"] == "low"

    def test_live_agent_config_precedes_shared_resolution(self, monkeypatch):
        agent = SimpleNamespace(
            model="anthropic/claude-opus-4.5",
            provider="anthropic",
            reasoning_config={"enabled": True, "effort": "high"},
        )
        cfg = {
            "agent": {
                "reasoning_effort": "medium",
                "reasoning_overrides": {"anthropic/claude-opus-4.5": "xhigh"},
            }
        }

        result = _read_config_reasoning(
            monkeypatch,
            cfg,
            sessions={"s1": {"agent": agent}},
            session_id="s1",
        )

        assert result["value"] == "high"

    def test_disabled_reasoning_reads_as_none(self, monkeypatch):
        result = _read_config_reasoning(
            monkeypatch, {"agent": {"reasoning_effort": False}}
        )

        assert result["value"] == "none"

    def test_custom_tier_is_returned_verbatim(self, monkeypatch):
        result = _read_config_reasoning(
            monkeypatch,
            {"agent": {"reasoning_effort": {"enabled": True, "effort": "Turbo"}}},
        )

        assert result["value"] == "Turbo"

    @pytest.mark.parametrize(
        "reasoning_config",
        [
            {"enabled": True},
            {"enabled": True, "effort": ""},
            {"enabled": True, "effort": None},
            {"enabled": True, "effort": " "},
        ],
    )
    def test_live_agent_without_effort_reads_as_default(
        self, monkeypatch, reasoning_config
    ):
        agent = SimpleNamespace(
            model="other/model",
            provider="other",
            reasoning_config=reasoning_config,
        )

        result = _read_cfg_get_reasoning(
            monkeypatch,
            {"agent": {}},
            sessions={"s1": {"agent": agent}},
            session_id="s1",
        )

        assert result["value"] == "default"

    @pytest.mark.parametrize(
        "reasoning_config",
        [
            {"enabled": True},
            {"enabled": True, "effort": ""},
            {"enabled": True, "effort": None},
            {"enabled": True, "effort": " "},
        ],
    )
    def test_session_override_without_effort_reads_as_default(
        self, monkeypatch, reasoning_config
    ):
        agent = SimpleNamespace(
            model="other/model",
            provider="other",
            reasoning_config={"enabled": True, "effort": "high"},
        )
        session = {
            "agent": agent,
            "create_reasoning_override": reasoning_config,
        }

        result = _read_cfg_get_reasoning(
            monkeypatch,
            {"agent": {}},
            sessions={"s1": session},
            session_id="s1",
        )

        assert result["value"] == "default"

