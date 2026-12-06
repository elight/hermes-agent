"""The auxiliary lane identifies itself: every OpenAI-wire aux client built with no
route/entry/user ``User-Agent`` carries ``hermes-aux/<base_version>`` (``hermes_user_agent("hermes-aux")``).

llmbox gpud derives caller identity from IP + User-Agent + bearer key against
services/llm-clients.json; the ``hermes`` row matches the agent VM address alone, so aux
traffic (LCM-X compression riding ``auxiliary.compression`` → ``custom:gpud``, titles,
summaries) is inseparable from chat in gpud logs and metrics. Precedence preserved:
provider route UAs (kimi ``claude-code/0.1.0``, NVIDIA NIM, gateway tags) and the user's
``model.default_headers`` win over the marker — the marker is the no-UA fallback only.
The chat/main lane must NOT gain the marker.
"""

from unittest.mock import MagicMock, patch

import pytest

import agent.auxiliary_client as ac


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Redirect HERMES_HOME so load_config() reads our test config.yaml."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    (hermes_home / "config.yaml").write_text("model:\n  default: test-model\n")


def _write_config(tmp_path, config_dict):
    import hermes_yaml as yaml
    (tmp_path / ".hermes" / "config.yaml").write_text(yaml.safe_dump(config_dict))


def _expect_marker(headers):
    from hermes_cli.version_info import hermes_user_agent
    assert headers.get("User-Agent") == hermes_user_agent("hermes-aux")


def _resolve_capture(*args, **kwargs):
    """resolve_provider_client with OpenAI mocked; returns the captured client kwargs."""
    with patch("agent.auxiliary_client.OpenAI") as mock_openai:
        mock_openai.return_value = MagicMock()
        client, _model = ac.resolve_provider_client(*args, **kwargs)
    assert client is not None, "no aux client was built"
    assert mock_openai.called, "OpenAI(...) never constructed"
    return mock_openai.call_args.kwargs.get("default_headers") or {}


class TestNamedCustomLaneGetsMarker:
    """Acceptance 1: the compression slot's own shape — a named custom provider with no UA."""

    _GPUD = {"custom_providers": [
        {"name": "gpud", "base_url": "http://192.168.1.97:8080/v1", "api_key": "k"}]}

    @pytest.mark.parametrize("requested", ["gpud", "custom:gpud"])
    def test_named_custom_entry_without_ua_gets_hermes_aux(self, tmp_path, requested):
        _write_config(tmp_path, self._GPUD)
        headers = _resolve_capture(requested, "qwen3.6-35b-a3b-mtp")
        _expect_marker(headers)

    def test_entry_extra_headers_still_win_over_marker(self, tmp_path):
        """A named entry's own header block (gateway routing tags) is provider-specific
        identity and must not be displaced; only a missing UA gets the fallback."""
        _write_config(tmp_path, {"custom_providers": [
            {"name": "gpud", "base_url": "http://192.168.1.97:8080/v1", "api_key": "k",
             "extra_headers": {"User-Agent": "gateway-router/1", "X-Route-Token": "tok"}}]})
        headers = _resolve_capture("custom:gpud", "m")
        assert headers.get("User-Agent") == "gateway-router/1"
        assert headers.get("X-Route-Token") == "tok"


class TestAnonymousCustomLaneGetsMarker:
    """Bare ``custom``/main-context endpoints (local vLLM/llama.cpp/gpud by base_url)."""

    def test_main_context_custom_gets_marker(self, tmp_path):
        _write_config(tmp_path, {"model": {
            "default": "my-model", "provider": "custom", "base_url": "http://localhost:8080/v1"}})
        _expect_marker(_resolve_capture("main", "my-model"))

    def test_explicit_custom_endpoint_gets_marker(self, tmp_path):
        headers = _resolve_capture("custom", model="m",
                                   explicit_base_url="http://gpud.lan:8080/v1",
                                   explicit_api_key="sk-x")
        _expect_marker(headers)

    def test_chain_custom_arm_gets_marker(self, monkeypatch):
        """The auto-detection chain's local/custom arm (_try_custom_endpoint).

        _resolve_custom_runtime is patched rather than env-seeded: bare custom with an
        unconfigured profile deliberately returns (None, None, None) so a stale env never
        hijacks the lane — the arm's header wiring is what this pins."""
        monkeypatch.setattr(ac, "_resolve_custom_runtime",
                            lambda: ("http://127.0.0.1:8080/v1", "sk-local", None))
        with patch("agent.auxiliary_client.OpenAI") as mock_openai:
            mock_openai.return_value = MagicMock()
            client, _model = ac._try_custom_endpoint()
        assert client is not None, "custom endpoint arm built nothing"
        _expect_marker(mock_openai.call_args.kwargs.get("default_headers") or {})


class TestMarkerNeverOverridesARouteUserAgent:
    """Acceptance 2: provider-specific UAs win — the marker fills only the no-UA hole."""

    @pytest.mark.parametrize("headers", [
        {"User-Agent": "claude-code/0.1.0"},                       # kimi
        {"user-agent": "HermesAgent/9.9.9"},                        # Vercel gateway, any case
        {"X-BILLING-INVOKE-ORIGIN": "HermesAgent", "User-Agent": "nim/1"},
    ])
    def test_helper_keeps_existing_user_agent(self, headers):
        before = dict(headers)
        assert ac._ensure_aux_lane_ua(headers) == before

    def test_helper_fills_none_and_ua_free_dicts(self):
        _expect_marker(ac._ensure_aux_lane_ua(None))
        _expect_marker(ac._ensure_aux_lane_ua({"X-Route-Token": "tok"}))

    def test_kimi_endpoint_headers_survive_the_marker(self):
        """Route-level: the kimi host's claude-code UA passes _endpoint_default_headers
        and the lane marker must leave it untouched."""
        route = ac._endpoint_default_headers("https://api.kimi.com/coding/v1", "kimi-coding")
        assert route and route.get("User-Agent") == "claude-code/0.1.0"
        assert ac._ensure_aux_lane_ua(dict(route)).get("User-Agent") == "claude-code/0.1.0"

    def test_marker_shape_is_product_slash_version(self):
        from hermes_cli.version_info import get_version_info, hermes_user_agent
        ua = hermes_user_agent("hermes-aux")
        assert ua == f"hermes-aux/{get_version_info().base_version}"


class TestUserDefaultHeadersBeatTheMarker:
    """Acceptance 3: model.default_headers / extra_headers override the lane fallback."""

    def test_named_custom_user_ua_wins(self, tmp_path):
        _write_config(tmp_path, {
            "model": {"default": "test-model",
                      "default_headers": {"User-Agent": "curl/8.7.1", "X-Extra": "1"}},
            "custom_providers": [
                {"name": "gpud", "base_url": "http://192.168.1.97:8080/v1", "api_key": "k"}]})
        headers = _resolve_capture("custom:gpud", "m")
        assert headers.get("User-Agent") == "curl/8.7.1"
        assert headers.get("X-Extra") == "1"

    def test_anonymous_custom_user_ua_wins(self, tmp_path):
        _write_config(tmp_path, {"model": {
            "default": "my-model", "provider": "custom", "base_url": "http://localhost:8080/v1",
            "default_headers": {"User-Agent": "curl/8.7.1"}}})
        headers = _resolve_capture("main", "my-model")
        assert headers.get("User-Agent") == "curl/8.7.1"


class TestChatMainLaneUnchanged:
    """Acceptance 4: the marker lives in the aux lane only — the main lane's defensive
    header injector must not grow it."""

    def test_main_lane_route_headers_do_not_gain_marker(self):
        from agent.agent_runtime_helpers import _ensure_route_client_headers
        kwargs = {"base_url": "http://192.168.1.97:8080/v1", "api_key": "k",
                  "default_headers": {}}
        _ensure_route_client_headers(kwargs, "custom")
        assert "User-Agent" not in kwargs["default_headers"]
        assert "hermes-aux" not in str(kwargs)
