"""A profile config with `display: null` must not crash turn wiring.

`user_config.get("display", {})` returns None when the key is present but null
(bare `display:` in YAML), so the chained `.get("memory_notifications")` raised
AttributeError on every real gateway turn (#105674). Oneshot turns bypass
`_wire_turn_agent_callbacks`, which masked the regression during smoke tests.
"""

from __future__ import annotations

import types
from types import SimpleNamespace

import pytest

from gateway.run_turn_runner import TurnRunner


def _wire(user_config, platform_key=None, **runner_attrs):
    """Run `_wire_turn_agent_callbacks` over minimal fakes; return the agent."""
    agent = types.SimpleNamespace()
    ctx = types.SimpleNamespace(
        progress_callback=None,
        native_tool_start_callback=None,
        voice_ack_callback=None,
        _voice_ack_guild=[None],
        voice_turn=False,
        _native_slack_task_cards=False,
        native_tool_complete_callback=None,
        _step_callback_sync=None,
        _hooks_ref=types.SimpleNamespace(loaded_hooks=[]),
        _status_callback_sync=None,
        _event_callback_sync=None,
        _status_adapter=None,
        session_key="",
        user_config=user_config,
        source=types.SimpleNamespace(platform="telegram"),
        mute_notification_reply=False,
        _thinking_enabled=False,
        agent_holder=[None],
        tools_holder=[None],
        process_task_id=None,
        process_baseline=None,
        run_generation=0,
    )
    holder = types.SimpleNamespace(
        _ctx=ctx,
        _approval_owner=None,
        _runner=types.SimpleNamespace(
            _service_tier=None,
            _consume_pending_turn_sidecar_notes=lambda key: [],
            **runner_attrs,
        ),
        _make_bg_review_callbacks=lambda: (lambda message: None, lambda: None),
        _merge_turn_request_overrides=TurnRunner._merge_turn_request_overrides,
        _clarify_callback_sync=lambda *a, **k: None,
        _notice_callback_sync=lambda *a, **k: None,
        _attach_session_title_callback=lambda agent, ctx: None,
    )
    TurnRunner._wire_turn_agent_callbacks(
        holder, agent, {}, None, None, None, False, platform_key=platform_key)
    return agent


@pytest.mark.parametrize("user_config", [{"display": None}, {}])
def test_null_or_missing_display_falls_back_to_on(user_config):
    agent = _wire(user_config)
    assert agent.memory_notifications == "on"


def test_memory_notifications_setting_still_applies():
    agent = _wire({"display": {"memory_notifications": "verbose"}})
    assert agent.memory_notifications == "verbose"


# ---------------------------------------------------------------------------
# Per-platform: display.platforms.<platform>.memory_notifications must reach the
# agent on the gateway lane (docs/user-guide/features/memory.md promises it; the
# lane read the GLOBAL display section only — t_abbda2c0).
# ---------------------------------------------------------------------------

def test_platform_override_changes_agent_memory_notifications():
    agent = _wire(
        {"display": {"platforms": {"telegram": {"memory_notifications": "off"}}}},
        platform_key="telegram",
    )
    assert agent.memory_notifications == "off"


def test_platform_override_wins_over_the_global_and_other_platforms_keep_it():
    config = {"display": {
        "memory_notifications": "verbose",
        "platforms": {"telegram": {"memory_notifications": "off"}},
    }}
    assert _wire(config, platform_key="telegram").memory_notifications == "off"
    assert _wire(config, platform_key="discord").memory_notifications == "verbose"


def test_yaml_bare_off_per_platform_normalises_to_off_string():
    # Bare ``off`` in YAML is boolean False; str(False).lower() would poison the mode.
    agent = _wire({"display": {"platforms": {"telegram": {"memory_notifications": False}}}},
                  platform_key="telegram")
    assert agent.memory_notifications == "off"


def test_unsupported_platform_value_does_not_leak_into_the_agent():
    config = {"display": {
        "memory_notifications": "verbose",
        "platforms": {"telegram": {"memory_notifications": "loud"}},
    }}
    assert _wire(config, platform_key="telegram").memory_notifications == "verbose"
    assert _wire({"display": {"platforms": {"telegram": {"memory_notifications": "loud"}}}},
                 platform_key="telegram").memory_notifications == "on"


def test_lane_resolves_through_display_config_not_a_hand_rolled_read(monkeypatch):
    """The defect was a hand-rolled global read; pin that the shared resolver is consulted."""
    calls = []
    from gateway import display_config

    real = display_config.resolve_display_setting

    def spy(user_config, platform_key, setting, fallback=None):
        calls.append((platform_key, setting, fallback))
        return real(user_config, platform_key, setting, fallback)

    monkeypatch.setattr(display_config, "resolve_display_setting", spy)
    agent = _wire({"display": {"platforms": {"telegram": {"memory_notifications": "off"}}}},
                  platform_key="telegram")
    assert agent.memory_notifications == "off"
    assert ("telegram", "memory_notifications", "on") in calls


def test_lane_passes_the_turns_own_platform_key_into_the_resolver():
    """End-to-end lane guard through the real executor body (``_run_sync_scoped``).

    Everything below the wiring call site is unit-proven in this file, so the remaining link
    this test owns is the call site itself: it computes the turn's ``platform_key`` (policy
    platform, else the Platform value) and must hand it to ``_wire_turn_agent_callbacks``. The
    fake agent captures ``memory_notifications`` the instant the wiring sets it and stops the
    turn there — a dropped argument at the call site resolves under key ``""`` (global-only,
    the original defect) and reddens this test.
    """
    from gateway.config import Platform
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner

    class _WiredStop(Exception):
        pass

    wired = {}

    class _Recorder:
        def __setattr__(self, name, value):
            object.__setattr__(self, name, value)
            if name == "memory_notifications":
                wired["mode"] = value
                raise _WiredStop

    turn = TurnRunner.__new__(TurnRunner)
    runner = SimpleNamespace(
        _provider_routing={}, _peek_session_state=lambda key: None, _prefill_messages=None,
        _session_db=None, _refresh_fallback_model=lambda: None,
        session_authority=SimpleNamespace(profile_id="t_abbda2c0"),
        _resolve_session_agent_runtime=lambda **kw: ("m", {"provider": "custom"}),
        _resolve_session_reasoning_config=lambda **kw: None,
        _resolve_session_service_tier=lambda **kw: None,
        _consume_pending_turn_sidecar_notes=lambda key: [],
    )
    runner._resolve_turn_agent_config = lambda *a, **k: GatewayRunner._resolve_turn_agent_config(runner, *a, **k)
    turn._runner = runner
    source = SimpleNamespace(platform=Platform.MATRIX, chat_id="c", user_id="u", user_id_alt=None,
                             user_name=None, chat_name=None, chat_type="dm", thread_id=None)
    turn._ctx = SimpleNamespace(
        source=source, session_key="c", session_id="c", message="hi", inbound_message_id=None,
        enabled_toolsets=[], disabled_toolsets=None, progress_callback=None,
        _voice_ack_guild=[None], _native_slack_task_cards=False,
        _hooks_ref=SimpleNamespace(loaded_hooks=[]), _status_callback_sync=None,
        _event_callback_sync=None, _step_callback_sync=None, _status_adapter=None,
        run_generation=0, voice_turn=False, AIAgent=None,
        # The reported incident: Matrix quiets the 💾 family per-platform while the global stays verbose.
        user_config={"display": {
            "memory_notifications": "verbose",
            "platforms": {"matrix": {"memory_notifications": "off"}},
        }},
    )
    turn._approval_owner = None
    turn._combined_ephemeral_prompt = lambda: None
    turn._setup_stream_consumer = lambda platform_key: (None, None, None, False)
    turn._resolve_turn_agent = lambda *a, **k: (_Recorder(), False)
    turn._make_bg_review_callbacks = lambda: (lambda message: None, lambda: None)
    turn._merge_turn_request_overrides = TurnRunner._merge_turn_request_overrides
    turn._clarify_callback_sync = lambda *a, **k: None
    turn._notice_callback_sync = lambda *a, **k: None
    turn._attach_session_title_callback = lambda agent, ctx: None

    with pytest.raises(_WiredStop):
        turn._run_sync_scoped()
    assert wired.get("mode") == "off", (
        f"matrix per-platform override never reached the agent (got {wired.get('mode')!r})")


def test_owner_surface_is_recorded_apart_from_the_daybreak_switch():
    """Daybreak delegation routes read the chat's owner verdict, which holds with the switch off."""
    agent = _wire({}, _load_daybreak=lambda source: False, _daybreak_surface=lambda source: True)
    assert (agent.daybreak, agent.daybreak_surface) == (False, True)
    assert _wire({}).daybreak_surface is False
