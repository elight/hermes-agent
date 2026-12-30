"""A no-human session that is gateway-present must resolve BEFORE any gateway wait (t_9f1b9c35).

A kanban worker turn is simultaneously FINITE (``session_kanban.py`` stamps ``finite=True``;
nobody can answer an approval in a card) and gateway-present with a notify callback (the generic
TurnRunner registers one for every turn — notifier presence is not someone attached). Every
no-human guard lived in the gates' no-presence branch only, so the gateway-wait branch parked the
turn for the full ``approvals.timeout`` (live incident: gpud t_c5d8db63 parked 4 h on a protected
AGENTS.md write). These tests pin the repaired contract: finite + registered notifier resolves in
well under a second (no enqueue, no notify, no park), while non-finite gateway sessions — chat,
ask-mode, and the api_server approval bridge — keep their prompt and full timeout.
"""

import json
import logging
import time

import pytest

from approval import gate as approval_module
from approval import gateway_wait as wait_mod

SESSION = "agent:code-monkey:kanban:t_nohuman"


def _no_park(*_args, **_kwargs):
    """Tripwire: reaching the poll loop AT ALL means the session was parked."""
    raise AssertionError("PARKED: the gateway human-wait loop was reached in a no-human session")


def _assert_no_wait(notified):
    assert notified == [], "the approval prompt was handed to the notifier in a no-human session"
    with approval_module._lock:
        assert not approval_module._gateway_queues.get(SESSION), "entry was enqueued into _gateway_queues"


@pytest.fixture(autouse=True)
def _warm_plugin_discovery():
    """One-time plugin discovery (~4 s on the very first ``invoke_hook``) is paid at gateway boot
    in production, never on an approval resolution. Pay it off the clock here too so the <1 s
    assertions measure the RESOLVE, not a cold import the shipped process can never hit."""
    from hermes_cli.lifecycle import invoke_hook
    invoke_hook("pre_approval_request", session_key="warmup", command="", description="",
                pattern_key="", pattern_keys=[], surface="test")


@pytest.fixture
def kanban_turn(monkeypatch):
    """The incident shape: finite True + gateway platform + TurnRunner-registered notifier.

    ``HERMES_EXEC_ASK=1`` mirrors ``start_gateway()`` setting it process-wide; the marker is
    cleared for no-human contexts by ``_presence()``, and the repaired gates must not care.
    """
    from gateway.session_finite import finite_turn_scope
    from approval.context import reset_current_session_key, set_current_session_key
    from tools.terminal_tool import set_approval_callback

    notified = []
    for name in ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION", "HERMES_INTERACTIVE",
                 "HERMES_YOLO_MODE", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "cli")  # the kanban launch policy's platform
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    monkeypatch.setattr(wait_mod, "_poll_event", _no_park)
    set_approval_callback(None)
    token = set_current_session_key(SESSION)
    approval_module.register_gateway_notify(SESSION, lambda data: notified.append(data))
    try:
        with finite_turn_scope(True):
            yield notified
    finally:
        approval_module.unregister_gateway_notify(SESSION)
        reset_current_session_key(token)
        set_approval_callback(None)
        with approval_module._lock:
            approval_module._gateway_queues.pop(SESSION, None)


@pytest.fixture
def protected_gate_on(monkeypatch):
    import tools.builtin.files.guards as guards
    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, []))


def _write_protected(tmp_path, name="AGENTS.md"):
    from tools.builtin.files.tool import write_file_tool
    target = tmp_path / name
    started = time.monotonic()
    res = json.loads(write_file_tool(str(target), "# injected instructions"))
    return res, time.monotonic() - started, target


def test_protected_instruction_write_resolves_instantly(tmp_path, kanban_turn, protected_gate_on):
    """The incident itself: an AGENTS.md patch in a card must BLOCK, not park 4 h."""
    res, elapsed, target = _write_protected(tmp_path)
    assert elapsed < 1.0, f"resolved in {elapsed:.1f}s — the park is back"
    assert "no interactive user or gateway is present" in res["error"]
    assert "timed out" not in res["error"]
    _assert_no_wait(kanban_turn)
    assert not target.exists()


def test_dangerous_terminal_command_resolves_instantly(kanban_turn):
    result = approval_module.check_all_command_guards("git push --force origin topic", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]
    assert "single-query mode" in result["message"]
    _assert_no_wait(kanban_turn)


def test_execute_code_resolves_instantly(kanban_turn):
    result = approval_module.check_execute_code_guard("import os", "local")
    assert result["approved"] is False
    assert "BLOCKED" in result["message"]
    assert "execute_code runs arbitrary local Python" in result["message"]
    _assert_no_wait(kanban_turn)


@pytest.mark.parametrize("no_human_shape", ["finite", "cron", "webhook"], ids=["finite", "cron", "webhook"])
def test_gateway_wait_itself_refuses_to_park_a_no_human_session(monkeypatch, caplog, no_human_shape):
    """D1 chokepoint: even a caller that forgot its own guard resolves instantly at the wait."""
    from approval import context as approval_context
    from approval.context import reset_current_session_key, set_current_session_key
    from gateway.session_finite import finite_turn_scope

    notified = []
    for name in ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    if no_human_shape == "cron":
        monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    elif no_human_shape == "webhook":
        # The notifier-blind shape: the TurnRunner lane registers a notifier for EVERY turn,
        # but the webhook adapter renders no approval surface — the callback answers nothing.
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "webhook")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    monkeypatch.setattr(wait_mod, "_poll_event", _no_park)
    hooks = []
    monkeypatch.setattr(approval_context, "_fire_approval_hook", lambda name, **kw: hooks.append((name, kw)))
    token = set_current_session_key(SESSION)
    data = {"command": "rm -rf /tmp/x", "description": "recursive delete",
            "pattern_key": "k", "pattern_keys": ["k"]}

    def _call():
        return wait_mod._await_gateway_decision(SESSION, lambda d: notified.append(d), data)

    try:
        with finite_turn_scope(True) if no_human_shape == "finite" else _nullscope():
            with caplog.at_level(logging.WARNING, logger="tools.approval"):
                started = time.monotonic()
                decision = _call()
                elapsed = time.monotonic() - started
    finally:
        reset_current_session_key(token)
        with approval_module._lock:
            approval_module._gateway_queues.pop(SESSION, None)

    assert elapsed < 1.0
    assert decision == {"resolved": False, "choice": None, "notify_failed": True, "no_human": True}
    _assert_no_wait(notified)
    # Observers see the whole lifecycle with a distinct choice (mirrors the notify_failed path).
    assert [name for name, _ in hooks] == ["pre_approval_request", "post_approval_response"]
    post = hooks[1][1]
    assert post["choice"] == "no_human" and post["session_key"] == SESSION
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("request_id=" in m and no_human_shape.split("_")[0] in m for m in warnings), warnings


class _nullscope:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("platform", ["discord", "api_server"], ids=["chat_ask", "api_server_bridge"])
def test_answerable_gateway_sessions_still_prompt_and_wait(monkeypatch, platform):
    """Acceptance guard: non-finite gateway turns keep the prompt + full-timeout wait.

    ``api_server`` with a registered notifier is the documented answer bridge
    (``approval.request`` → ``POST /v1/runs/{id}/approval``), so it must NOT be chokepointed.
    """
    from approval.context import reset_current_session_key, set_current_session_key

    notified = []
    for name in ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", platform)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    # The wait itself stands in for the human window: it ends the way an unanswered prompt does.
    monkeypatch.setattr(wait_mod, "_poll_event", lambda event, session_key, **kw: "timeout")
    token = set_current_session_key(SESSION)
    approval_module.register_gateway_notify(SESSION, lambda data: notified.append(data))
    data = {"command": "rm -rf /tmp/x", "description": "recursive delete",
            "pattern_key": "k", "pattern_keys": ["k"]}
    try:
        decision = wait_mod._await_gateway_decision(SESSION, lambda d: notified.append(d), data)
    finally:
        approval_module.unregister_gateway_notify(SESSION)
        reset_current_session_key(token)
        with approval_module._lock:
            approval_module._gateway_queues.pop(SESSION, None)

    assert decision == {"resolved": False, "choice": None, "reason": None}
    assert "no_human" not in decision and "notify_failed" not in decision
    assert len(notified) == 1, "the answerable session must still be handed the prompt"


@pytest.mark.parametrize("mode", ["deny", "approve"])
def test_single_query_mode_governs_the_gates_but_never_the_write_guard(
        tmp_path, monkeypatch, kanban_turn, protected_gate_on, mode):
    """D2 + its security exception: ``approvals.single_query_mode`` auto-approves the gates in
    finite sessions but the protected-instruction gate stays fail-closed in BOTH modes."""
    from approval import context as approval_context
    monkeypatch.setattr(approval_context, "_get_single_query_approval_mode", lambda: mode)

    cmd = approval_module.check_all_command_guards("git push --force origin topic", "local")
    code = approval_module.check_execute_code_guard("import os", "local")
    assert cmd["approved"] is (mode == "approve")
    assert code["approved"] is (mode == "approve")

    res, elapsed, target = _write_protected(tmp_path)
    assert elapsed < 1.0
    assert "no interactive user or gateway is present" in res["error"]
    assert not target.exists()
    _assert_no_wait(kanban_turn)


def test_no_human_gate_resolutions_fire_no_prompt_hooks(kanban_turn, monkeypatch):
    """House doctrine (test_approval_plugin_hooks: nobody is waiting, so observers hear nothing):
    a mode-resolved gate is not a prompt. The chokepoint lifecycle is covered separately above."""
    from approval import context as approval_context
    hooks = []
    monkeypatch.setattr(approval_context, "_fire_approval_hook", lambda name, **kw: hooks.append(name))
    approval_module.check_all_command_guards("git push --force origin topic", "local")
    approval_module.check_execute_code_guard("import os", "local")
    assert hooks == []
