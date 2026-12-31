"""``/force`` opens the model PICKER even when the provider probe dies (t_79075937).

``/model``'s picker blanks out when inventory probing raises or lists nothing — the user gets
usage lines and has to type the model id by hand, which is exactly the moment a dead custom
endpoint makes the command needed. ``/force`` asks the shared payload builder for fail-open
listing (``fail_open=``): probing is forced off, and the configured set (config providers +
the curated catalogs) still produces a clickable list whose selection applies. ``/model``
keeps its usage-lines fallback on the exact same call — the flag is opt-in only.
"""

import pytest

import cli as cli_mod
from hermes_cli import model_switch
from hermes_cli.cli_model_switch_mixin import CLIModelSwitchMixin, _picker_reasoning_rows, _show_model_picker
from hermes_cli.inventory import ConfigContext
from hermes_cli.model_switch import ModelSwitchResult

DEAD_URL = "http://127.0.0.1:59999/v1"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


def _boom(**_kwargs):
    raise RuntimeError("provider inventory is down")


@pytest.fixture
def dead_probe(monkeypatch):
    # Patched where inventory.build_models_payload looks it up (function-local import).
    monkeypatch.setattr(model_switch, "list_authenticated_providers", _boom)
    # Curated catalogs are the recovery listing's partner-in-crime; pin them empty so the
    # rows under test come from config.yaml alone and no catalog path touches the network.
    monkeypatch.setattr("hermes_cli.model_switch_providers._build_curated_lists",
                        lambda *a, **k: {})


def _ctx():
    return ConfigContext(
        current_provider="custom",
        current_model="dead-model",
        current_base_url=DEAD_URL,
        user_providers={},
        custom_providers=[{"name": "glm", "base_url": DEAD_URL, "models": ["glm-4.7"]}],
        excluded_providers=[],
    )


class _PickerCli(CLIModelSwitchMixin):
    """Minimal REPL surface the picker state machine touches."""

    def __init__(self):
        self.model = "dead-model"
        self.provider = "custom"
        self.requested_provider = "custom"
        self.api_key = "sk-dead"
        self.base_url = DEAD_URL
        self.api_mode = "chat_completions"
        self._model_picker_state = None

    def _capture_modal_input_snapshot(self):
        return None

    def _restore_modal_input_snapshot(self, snapshot=None):
        return None

    def _invalidate(self, **_kwargs):
        pass


def test_force_lists_configured_models_when_the_probe_dies(dead_probe):
    cli = _PickerCli()
    _show_model_picker(cli, _ctx(), force_refresh=False, force=True)

    state = cli._model_picker_state
    assert state is not None, "the recovery picker must open even when the probe raises"
    assert state["stage"] == "provider"
    slugs = {p["slug"] for p in state["providers"]}
    assert "custom:glm" in slugs  # the configured custom endpoint is clickable again
    assert "custom" in slugs      # and so is the current route itself
    glm = next(p for p in state["providers"] if p["slug"] == "custom:glm")
    assert glm["models"] == ["glm-4.7"]


def test_selection_from_the_recovery_picker_applies(dead_probe, monkeypatch):
    cli = _PickerCli()
    _show_model_picker(cli, _ctx(), force_refresh=False, force=True)

    state = cli._model_picker_state
    state["selected"] = next(i for i, p in enumerate(state["providers"]) if p["slug"] == "custom:glm")
    cli._handle_model_picker_selection()

    state = cli._model_picker_state
    assert state["stage"] == "model"
    assert state["model_list"] == ["glm-4.7"]
    state["selected"] = 0

    switched = ModelSwitchResult(success=True, new_model="glm-4.7", target_provider="custom:glm",
                                 provider_changed=True, provider_label="glm (custom)")
    monkeypatch.setattr("hermes_cli.cli_model_switch_mixin._switch_model_from",
                        lambda _cli, label, **_kw: switched if label == "glm-4.7" else None)
    applied = []
    monkeypatch.setattr("hermes_cli.cli_model_switch_mixin._run_confirm_and_apply",
                        lambda _cli, _fn, *args: applied.append(args))
    cli._handle_model_picker_selection()

    # The pick flows to the effort step; the keep-current row (empty value) commits it.
    state = cli._model_picker_state
    assert state["stage"] == "reasoning"
    state["selected"] = len(_picker_reasoning_rows()) - 1
    cli._handle_model_picker_selection()

    assert len(applied) == 1
    assert applied[0][0] is switched, "the picker selection must reach the commit path with the switch result"


def test_model_keeps_the_usage_fallback_when_the_probe_dies(dead_probe, monkeypatch):
    printed = []
    monkeypatch.setattr(cli_mod, "_cprint", lambda *a, **k: printed.append(a))
    cli = _PickerCli()
    _show_model_picker(cli, _ctx(), force_refresh=False)

    assert cli._model_picker_state is None, "/model semantics are unchanged: blank listing, no picker"
    assert printed, "/model still prints the usage lines on an empty listing"


class _TypedCli(CLIModelSwitchMixin):
    """Minimal surface the typed ``/model`` / ``/force`` path touches."""

    agent = None
    model = "old-model"
    provider = "copilot"
    requested_provider = "copilot"
    api_key = "sk-old"
    base_url = "https://api.githubcopilot.com"
    api_mode = "chat_completions"
    _explicit_api_key = ""
    _explicit_base_url = ""
    conversation_history = []
    _pending_model_switch_note = ""
    _pending_one_turn_model_restore = None
    _model_picker_state = None

    def _open_model_picker(self, *a, **k):
        raise AssertionError("a typed switch must never open the picker")


def test_force_typed_path_is_the_same_parser_and_switch_as_model(monkeypatch):
    """``/force <name>`` parses and dispatches exactly like ``/model <name>`` (t_79075937 D4:
    no second argument parser anywhere)."""
    calls = []

    def _capture(_cli, name, **kwargs):
        calls.append((name, kwargs))
        return ModelSwitchResult(success=False, error_message="stop-here")

    monkeypatch.setattr("hermes_cli.cli_model_switch_mixin._switch_model_from", _capture)
    monkeypatch.setattr("hermes_cli.inventory.load_picker_context",
                        lambda: (_ for _ in ()).throw(RuntimeError("no picker context in test")))
    monkeypatch.setattr(cli_mod, "_cprint", lambda *a, **k: None)

    _TypedCli()._handle_model_switch("/model MiniMax-M3")
    _TypedCli()._handle_force_switch("/force MiniMax-M3")

    assert len(calls) == 2
    assert calls[0] == calls[1], "typed /force must reach the switch with the same parsed arguments as /model"
    assert calls[0][0] == "MiniMax-M3"
