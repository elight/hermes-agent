"""``on_session_prompt`` for the prompts tui_gateway opens for a PERSON.

The desktop-chat approval wait lives in the gateway's request frames; a push plugin can only notify
what it observes. Until these frames fired ``on_session_prompt``, a local desktop-chat approval fired
no observer the push platform adapter listens to, and the ONE channel that reached the user carried
no id: tapping the push landed where no pending-approval card could be shown. These tests pin the
correlation contract: an approval announces under the approval-queue ``request_id`` — the same
correlation id the handoff INFO names — and every announce settles exactly once.
"""

from __future__ import annotations

import logging
import threading

import pytest

from gateway import session_prompt_hooks
from tui_gateway import server_requests
from tests.waiting import wait_until

OPENED, SETTLED = "on_session_prompt", "on_session_prompt_settled"
TOKEN = "ghp_" + "Z" * 36


class Recorder:
    """A plugin's two callbacks; ``calls`` is ``[(hook, kwargs), ...]`` without the
    ``telemetry_schema_version`` the plugin manager stamps on every observer call."""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def opened(self, **kwargs):
        kwargs.pop("telemetry_schema_version", None)
        with self.lock:
            self.calls.append((OPENED, kwargs))

    def settled(self, **kwargs):
        kwargs.pop("telemetry_schema_version", None)
        with self.lock:
            self.calls.append((SETTLED, kwargs))

    def wait(self, hook, *, prompt_id):
        def found():
            with self.lock:
                return [kw for name, kw in self.calls
                        if name == hook and kw.get("prompt_id") == prompt_id] or None
        return wait_until(found, timeout=10, what=f"{hook} for {prompt_id}")

    def of(self, hook):
        with self.lock:
            return [kw for name, kw in self.calls if name == hook]


@pytest.fixture()
def plugin():
    from hermes_cli.plugins import get_plugin_manager
    manager, recorder = get_plugin_manager(), Recorder()
    manager._discovered = True  # no on-disk plugins in the test home
    manager._hooks.setdefault(OPENED, []).append(recorder.opened)
    manager._hooks.setdefault(SETTLED, []).append(recorder.settled)
    yield recorder
    for hook, callback in ((OPENED, recorder.opened), (SETTLED, recorder.settled)):
        manager._hooks[hook] = [cb for cb in manager._hooks.get(hook, []) if cb is not callback]


@pytest.fixture()
def wire(monkeypatch):
    frames: list[dict] = []
    monkeypatch.setattr(server_requests, "_write", lambda frame: frames.append(frame))
    monkeypatch.setattr(server_requests, "_emit", lambda event, sid, payload: None)
    monkeypatch.setattr(server_requests, "_answerable", lambda sid: True)
    monkeypatch.setattr(server_requests, "_clients", lambda sid: [])
    server_requests.reset_for_tests()
    yield frames
    server_requests.reset_for_tests()


def test_approval_announces_under_its_answer_queue_id_and_the_two_log_lines_join(wire, plugin, caplog):
    """The acceptance join: the handoff line (PR #51's ``Server request approval srq-… correlation=…``)
    and the announce line name the SAME approval request_id, so a push arriving in that second is the
    push answering THAT approval — and the announce kwargs carry the id the app answers with."""
    with caplog.at_level(logging.INFO):
        pending = server_requests.send_async(
            "approval", "s1",
            {"request_id": "bd48f2f8cafe4f0d9a1b", "command": "rm -rf build", "description": "delete build"},
            lambda result: None)

    opened = plugin.wait(OPENED, prompt_id="bd48f2f8cafe4f0d9a1b")[0]
    assert opened["kind"] == "approval"
    assert opened["session_id"] == "s1"
    assert opened["params"]["request_id"] == "bd48f2f8cafe4f0d9a1b"

    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    handoff = [line for line in lines if line.startswith("Server request approval srq-")]
    announce = [line for line in lines if line.startswith("Session prompt approval opened")]
    assert handoff and announce, f"missing join lines in {lines}"
    assert "correlation=bd48f2f8cafe4f0d9a1b" in handoff[0]
    assert "(request_id=bd48f2f8cafe4f0d9a1b)" in announce[0]

    pending("resolved")
    plugin.wait(SETTLED, prompt_id="bd48f2f8cafe4f0d9a1b")
    # The handle is claimed once: a second settle (queue and RPC both holding it) says nothing twice.
    pending("resolved")
    assert len(plugin.of(SETTLED)) == 1


def test_approval_announce_redacts_secrets_like_the_other_prompt_paths(wire, plugin):
    server_requests.send_async("approval", "s1",
                               {"request_id": "q-token", "command": f"curl -H 'Auth: {TOKEN}' x",
                                "description": ""},
                               lambda result: None)
    opened = plugin.wait(OPENED, prompt_id="q-token")[0]
    assert TOKEN not in repr(opened["params"])


def test_clarify_announces_under_its_frame_id_and_settles_when_answered(wire, plugin):
    out: list = []
    worker = threading.Thread(target=lambda: out.append(
        server_requests.send("clarify", "s2", {"questions": [{"qid": "q1", "question": "which?",
                                                              "choices": ["a"], "multi_select": False}]},
                             timeout=10)))
    worker.start()
    rid = wait_until(lambda: next((f["id"] for f in wire if f.get("method") == "clarify"), None),
                     timeout=10, what="clarify frame")

    opened = plugin.wait(OPENED, prompt_id=rid)[0]
    assert opened["kind"] == "clarify"
    assert opened["session_id"] == "s2"

    assert server_requests.resolve_response({"id": rid, "result": {"answers": {"q1": "a"}}})
    worker.join(timeout=10)
    assert out and out[0]["answers"] == {"q1": "a"}
    assert plugin.wait(SETTLED, prompt_id=rid)[0]["reason"] == "answered"


def test_window_reads_and_idless_approvals_announce_nothing(wire, plugin):
    # timeout=0 returns immediately: a window read must never start notifying anyone.
    assert server_requests.send("theme.pick", "s3", {}, timeout=0) is None
    # An approval frame without the queue id answers nothing; announcing it would push a dead prompt.
    server_requests.send_async("approval", "s4", {"command": "rm x", "description": ""}, lambda r: None)
    # FIFO worker barrier: announce the known id AFTER those two; when it lands, theirs would have too.
    server_requests.send_async("approval", "s5", {"request_id": "barrier-id", "command": "", "description": ""},
                               lambda r: None)
    plugin.wait(OPENED, prompt_id="barrier-id")
    assert not [kw for kw in plugin.of(OPENED) if kw["session_id"] in ("s3", "s4")]
    assert session_prompt_hooks.TUI_PERSON_METHODS >= session_prompt_hooks.PERSON_METHODS | {"approval"}
