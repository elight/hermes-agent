"""prompt.submit history-version handling, marker merges, the truncate ordinal/row-id cluster."""
import types
import pytest
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tui_gateway import server

from ._helpers import (
    _inline_spawn_context_thread,
    _route_store,
    _session,
    _threading_shim,
    _written,
)


def test_prompt_submit_history_version_mismatch_surfaces_warning(monkeypatch):
    """Fix for TUI silent-drop #2: the defensive backstop at prompt.submit
    must attach a 'warning' to message.complete when history was
    mutated externally during the turn (instead of silently dropping
    the agent's output)."""
    # Agent bumps history_version itself mid-run to simulate an external
    # mutation slipping past the guards.
    session_ref = {"s": None}

    class _RacyAgent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            # Simulate: something external bumped history_version
            # while we were running.
            with session_ref["s"]["history_lock"]:
                session_ref["s"]["history_version"] += 1
            return {
                "final_response": "agent reply",
                "messages": [{"role": "assistant", "content": "agent reply"}],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    server._sessions["sid"] = _session(agent=_RacyAgent())
    session_ref["s"] = server._sessions["sid"]
    emits: list[tuple] = []
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: emits.append(a))

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"

        # History should NOT contain the agent's output (version mismatch)
        assert server._sessions["sid"]["history"] == []

        # message.complete must carry a 'warning' so the UI / operator
        # knows the output was not persisted.
        complete_calls = [a for a in emits if a[0] == "message.complete"]
        assert len(complete_calls) == 1
        _, _, payload = complete_calls[0]
        assert "warning" in payload, (
            "message.complete must include a 'warning' field on "
            "history_version mismatch — otherwise the UI silently "
            "shows output that was never persisted"
        )
        assert (
            "not saved" in payload["warning"].lower()
            or "changed" in payload["warning"].lower()
        )
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_merges_on_model_switch_marker(monkeypatch):
    """#76870: when a model-switch marker is the only history mutation during
    a turn, the agent's output must be merged into the current history (which
    now contains the marker) instead of being discarded.

    This test covers BOTH cases:
    - No prior marker in turn-start history (first switch in a session)
    - Prior marker existed (every subsequent switch — the original PR #77274
      fix was dead code here because _append_model_switch_marker strips the
      old marker before appending the new one, producing a net-zero length
      delta that the positional slice missed).
    """
    from tui_gateway.server import _MODEL_SWITCH_MARKER_PREFIX

    session_ref = {"s": None}

    def _make_marker(model: str) -> dict:
        return {
            "role": "user",
            "content": f"{_MODEL_SWITCH_MARKER_PREFIX}{model}.]",
            "display_kind": "model_switch",
        }

    class _MarkerAgent:
        def __init__(self, new_history_state: list):
            self._new_history_state = new_history_state

        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            # Simulate _append_model_switch_marker: strip prior markers, append new one.
            with session_ref["s"]["history_lock"]:
                hist = session_ref["s"]["history"]
                hist[:] = [h for h in hist if not _is_marker(h)]
                hist.append(_make_marker("new-model"))
                session_ref["s"]["history_version"] += 1
            # result["messages"] = conversation_history + user msg + assistant reply
            return {
                "final_response": "agent reply",
                "messages": list(conversation_history) + [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "agent reply"},
                ],
            }

    def _is_marker(entry) -> bool:
        from tui_gateway.server import _is_model_switch_marker
        return _is_model_switch_marker(entry)

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    # Test both: no prior marker, and prior marker present
    for label, prior_history in [
        ("no prior marker", [{"role": "user", "content": "hello"}]),
        ("with prior marker", [
            {"role": "user", "content": "hello"},
            _make_marker("old-model"),
            {"role": "assistant", "content": "hi there"},
        ]),
    ]:
        server._sessions["sid"] = _session(
            agent=_MarkerAgent([]),
            history=list(prior_history),
        )
        session_ref["s"] = server._sessions["sid"]
        emits: list[tuple] = []
        try:
            monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
            import agent.memory_provider as _memory_provider  # t_b38f0229 seam
            monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
            monkeypatch.setattr(server, "_get_usage", lambda _a: {})
            monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
            monkeypatch.setattr(server, "_emit", lambda *a: emits.append(a))

            resp = server.handle_request(
                {
                    "id": "1",
                    "method": "prompt.submit",
                    "params": {"session_id": "sid", "text": "hi"},
                }
            )
            assert resp.get("result"), f"[{label}] got error: {resp.get('error')}"

            final_history = server._sessions["sid"]["history"]

            # The agent's new messages must be present in the persisted history.
            assistant_msgs = [
                e for e in final_history
                if isinstance(e, dict) and e.get("role") == "assistant"
                and e.get("content") == "agent reply"
            ]
            assert len(assistant_msgs) == 1, (
                f"[{label}] agent output was not merged into history "
                f"(got {len(assistant_msgs)} assistant 'agent reply' messages)"
            )

            # The model-switch marker must be present.
            markers = [e for e in final_history if _is_marker(e)]
            assert len(markers) == 1, (
                f"[{label}] expected exactly 1 model-switch marker, got {len(markers)}"
            )
            assert "new-model" in markers[0]["content"]

            # No warning should be surfaced — the merge succeeded.
            complete_calls = [a for a in emits if a[0] == "message.complete"]
            assert len(complete_calls) == 1
            _, _, payload = complete_calls[0]
            assert "warning" not in payload, (
                f"[{label}] merge path should not surface a warning"
            )
        finally:
            server._sessions.pop("sid", None)


def test_prompt_submit_merges_on_personality_pivot_marker(monkeypatch):
    """A personality pivot injected mid-turn must merge like a model switch.

    `/personality` applies immediately — there is no deferred queue for it the
    way `pending_model_switch` defers a mid-turn model change — so choosing a
    personality while a turn is running bumps `history_version` from the RPC
    thread. The mid-turn reconciliation only recognized the model-switch
    marker, so the pivot read as a genuine desync and the finished turn was
    dropped from session history: the user saw the reply and it was never
    stored (#82756).
    """
    session_ref: dict[str, dict | None] = {"s": None}

    class _PivotAgent:
        def run_conversation(
            self, prompt, conversation_history=None, stream_callback=None, **_kwargs
        ):
            # Real injection point, mid-turn, exactly as the personality RPC
            # would reach it from the other thread.
            server._apply_personality_to_session(
                "sid", session_ref["s"], "Answer tersely.", "terse"
            )
            return {
                "final_response": "agent reply",
                "messages": list(conversation_history)
                + [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "agent reply"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    server._sessions["sid"] = _session(
        agent=_PivotAgent(),
        history=[{"role": "user", "content": "hello"}],
    )
    session_ref["s"] = server._sessions["sid"]
    emits: list[tuple] = []
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
        monkeypatch.setattr(server, "_emit", lambda *a: emits.append(a))

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"

        final_history = server._sessions["sid"]["history"]

        assistant_msgs = [
            e
            for e in final_history
            if isinstance(e, dict)
            and e.get("role") == "assistant"
            and e.get("content") == "agent reply"
        ]
        assert len(assistant_msgs) == 1, (
            "the personality pivot discarded the finished turn instead of "
            f"merging it (got {len(assistant_msgs)} assistant replies)"
        )

        pivots = [
            e
            for e in final_history
            if isinstance(e, dict) and e.get("display_kind") == "personality_switch"
        ]
        assert len(pivots) == 1, f"expected exactly 1 pivot, got {len(pivots)}"

        complete_calls = [a for a in emits if a[0] == "message.complete"]
        assert len(complete_calls) == 1
        _, _, payload = complete_calls[0]
        assert "warning" not in payload, "merge path should not surface a warning"
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_sanitizes_bracketed_paste_before_agent(monkeypatch):
    """prompt.submit must sanitize corrupted user text before run_conversation."""
    captured: dict[str, str] = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            captured["prompt"] = prompt
            return {
                "final_response": "ok",
                "messages": [{"role": "assistant", "content": "ok"}],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **kw):
            self._target = target

        def start(self):
            self._target()

    corrupted = "hello[" + "~[[e" * 8
    server._sessions["sid"] = _session(agent=_Agent())
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
        monkeypatch.setattr(server, "_ensure_session_db_row", lambda *a, **k: None)
        monkeypatch.setattr(server, "_persist_branch_seed", lambda *a, **k: None)

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": corrupted},
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"
        assert captured["prompt"] == "hello"
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_history_version_match_persists_normally(monkeypatch):
    """Regression guard: the backstop does not affect the happy path."""

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            return {
                "final_response": "reply",
                "messages": [{"role": "assistant", "content": "reply"}],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    server._sessions["sid"] = _session(agent=_Agent())
    emits: list[tuple] = []
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: emits.append(a))

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
        assert resp.get("result")

        # History was written
        assert server._sessions["sid"]["history"] == [
            {"role": "assistant", "content": "reply"}
        ]
        assert server._sessions["sid"]["history_version"] == 1

        # No warning should be attached
        complete_calls = [a for a in emits if a[0] == "message.complete"]
        assert len(complete_calls) == 1
        _, _, payload = complete_calls[0]
        assert "warning" not in payload
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_snapshots_history_after_pending_model_switch(monkeypatch):
    marker = {"role": "user", "content": "[model switched]"}
    seen = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, **_kwargs):
            seen["history"] = conversation_history
            return {
                "final_response": "reply",
                "messages": [
                    *(conversation_history or []),
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "reply"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, **_kwargs):
            self._target = target

        def start(self):
            self._target()

    def _apply_pending(_sid, session):
        with session["history_lock"]:
            session["history"].append(marker)
            session["history_version"] += 1

    server._sessions["sid"] = _session(agent=_Agent())
    server._sessions["sid"]["pending_model_switch"] = {"raw": "new-model"}
    emits = []
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_apply_pending_model_switch", _apply_pending)
        monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda *_a: None)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda *_a: "")
        monkeypatch.setattr(server, "_emit", lambda *a: emits.append(a))

        server.handle_request(
            {"id": "1", "method": "prompt.submit", "params": {"session_id": "sid", "text": "hi"}}
        )

        assert seen["history"] == [marker]
        assert server._sessions["sid"]["history"][-1] == {
            "role": "assistant", "content": "reply"
        }
        complete = [a for a in emits if a[0] == "message.complete"]
        assert "warning" not in complete[0][2]
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_can_truncate_before_user_ordinal(monkeypatch):
    """Desktop user-message edits should restart the turn from the edited user."""

    seen = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            seen["prompt"] = prompt
            seen["history"] = conversation_history
            return {
                "final_response": "edited reply",
                "messages": [
                    *(conversation_history or []),
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "edited reply"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    original_history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "first reply"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "second reply"},
    ]
    server._sessions["sid"] = _session(agent=_Agent(), history=original_history)

    class _StubDb:
        def __init__(self):
            self.replaced = []

        def read_conversation(self, *_args, **_kwargs):
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            self.replaced.append((session_id, list(messages)))
            return ReplaceResult(rows=())

    stub_db = _StubDb()

    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        monkeypatch.setattr(server, "_get_db", lambda: stub_db)
        _route_store(monkeypatch, messages=stub_db)

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "sid",
                    "text": "edited second",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"

        assert seen["prompt"] == "edited second"
        assert seen["history"] == original_history[:2]
        assert server._sessions["sid"]["history"] == [
            *original_history[:2],
            {"role": "user", "content": "edited second"},
            {"role": "assistant", "content": "edited reply"},
        ]
        assert server._sessions["sid"]["history_version"] == 2
        assert stub_db.replaced == [("session-key", _written(original_history[:2]))]
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_truncation_signals_busy_instead_of_queueing(monkeypatch):
    """#113942: editing a message while the turn it belongs to is still running

    must not be silently absorbed as a steered correction or a plain follow-up
    queued to run AFTER the live turn — both would drop the truncation and
    leave the original (un-edited) turn's reply intact, which reads to the
    user as "my edit was rejected". It must surface as the same "session busy"
    (4009) the desktop client's edit path already retries through (interrupt,
    then poll) until the turn actually clears.
    """
    agent = types.SimpleNamespace()  # no redirect/steer support -> would fall to queue+interrupt
    server._sessions["sid"] = _session(agent=agent, running=True)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "sid",
                    "text": "edited while thinking",
                    "truncate_before_user_ordinal": 0,
                    "confirm_truncate": True,
                    "confirm_empty_truncate": True,
                },
            }
        )

        assert resp.get("error", {}).get("code") == 4009
        # The edit must not have been silently accepted as a queued follow-up.
        assert server._sessions["sid"].get("queued_prompt") is None
        assert server._sessions["sid"]["running"] is True
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_truncation_refuses_redirect_of_live_turn():
    """The redirect-capable agent (the Desktop's normal case) is the branch that silently
    absorbed the edit: `busy_input_mode=interrupt` turned the rewind into a mid-turn
    redirect and left the un-edited transcript in place."""
    redirected = []
    agent = types.SimpleNamespace(
        _supports_active_turn_redirect=True, redirect=lambda text: redirected.append(text) or True)
    server._sessions["sid"] = _session(agent=agent, running=True, history=[{"role": "user", "content": "original"}])

    try:
        resp = server.handle_request({
            "id": "1", "method": "prompt.submit",
            "params": {"session_id": "sid", "text": "edited while thinking", "truncate_before_user_ordinal": 0,
                       "confirm_truncate": True, "confirm_empty_truncate": True}})

        assert resp.get("error", {}).get("code") == 4009
        assert redirected == []
        assert server._sessions["sid"]["history"] == [{"role": "user", "content": "original"}]
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_refuses_turn_when_truncate_persist_fails(monkeypatch):
    """If replace_messages fails during edit/regenerate truncate, do not run the turn.

    Memory-first + fail-open left session['history'] short while state.db kept
    the old tail. The agent flush then appends the new exchange on top of the
    'undone' turns — durable zombie history. Write first; on failure leave
    memory and DB unchanged and return 5008.
    """
    original_history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "first reply"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "second reply"},
    ]
    sess = _session(history=list(original_history))
    server._sessions["trunc-fail-sid"] = sess

    class _FailDb:
        def read_conversation(self, *_args, **_kwargs):
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            raise OSError("disk full")

    monkeypatch.setattr(server, "_get_db", lambda: _FailDb())
    _route_store(monkeypatch, messages=_FailDb())
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "trunc-fail-sid",
                    "text": "edited second",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert "error" in resp
        assert resp["error"]["code"] == 5008
        # Memory left intact — same list contents as before the refused cut.
        assert sess["history"] == original_history
        assert sess["history_version"] == 0
        assert sess.get("running") is not True
    finally:
        server._sessions.pop("trunc-fail-sid", None)


# ---------------------------------------------------------------------------
# session.interrupt must only cancel pending prompts owned by the calling
# session — it must not blast-resolve clarify/sudo/secret prompts on
# unrelated sessions sharing the same tui_gateway process.  Without
# session scoping the other sessions' prompts silently resolve to empty
# strings, unblocking their agent threads as if the user cancelled.
# ---------------------------------------------------------------------------


def test_prompt_submit_truncate_ordinal_skips_display_kind_rows(monkeypatch):
    """truncate_before_user_ordinal must count only real user turns.

    display_kind timeline rows (model_switch, async_delegation_complete, …)
    are role=user but no client counts them as user turns. Without the
    filter, a trailing marker shifts the ordinal so the wrong message is
    targeted for truncation.
    """

    seen = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            seen["prompt"] = prompt
            seen["history"] = conversation_history
            return {
                "final_response": "reply",
                "messages": [
                    *(conversation_history or []),
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "reply"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    original_history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "first reply"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "second reply"},
        {
            "role": "user",
            "content": "background agent finished",
            "display_kind": "async_delegation_complete",
        },
    ]
    server._sessions["sid"] = _session(agent=_Agent(), history=original_history)

    class _StubDb:
        def __init__(self):
            self.replaced = []

        def read_conversation(self, *_args, **_kwargs):
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            self.replaced.append((session_id, list(messages)))
            return ReplaceResult(rows=())

    stub_db = _StubDb()

    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        monkeypatch.setattr(server, "_get_db", lambda: stub_db)
        _route_store(monkeypatch, messages=stub_db)

        # ordinal=1 means "truncate before the 2nd-from-last real user turn"
        # which is "first". The display_kind marker must NOT shift the ordinal.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "sid",
                    "text": "edited first",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"

        # With display_kind filter: user_indices = [0, 2] (indices of "first" and "second").
        # ordinal=1 → user_indices[1] = 2, truncated = history[:2] = [first, first reply].
        # Without the filter: user_indices = [0, 2, 4] (includes the marker),
        # ordinal=1 → user_indices[1] = 2, same result by luck — but ordinal=0
        # would truncate to history[:0] vs history[:0], and higher ordinals shift.
        assert seen["history"] == original_history[:2], (
            f"Expected truncation to first 2 messages, got {seen['history']}"
        )
        assert stub_db.replaced == [("session-key", _written(original_history[:2]))], (
            f"Expected DB replace with first 2 messages, got {stub_db.replaced}"
        )
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_truncate_translates_display_prefix_ordinal(monkeypatch):
    """Full-lineage Desktop ordinals must truncate the tip segment (#82462).

    After compression, session["history"] is the tip while display_history_prefix
    still holds ancestor user turns the UI shows. A client ordinal that includes
    those ancestors must map into the tip, not 4018.
    """

    seen = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            seen["prompt"] = prompt
            seen["history"] = conversation_history
            return {
                "final_response": "edited reply",
                "messages": [
                    *(conversation_history or []),
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "edited reply"},
                ],
            }

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, **_thread_options):
            self._target = target

        def start(self):
            self._target()

    tip_history = [
        {"role": "user", "content": "post-compress A"},
        {"role": "assistant", "content": "reply A"},
        {"role": "user", "content": "post-compress B"},
        {"role": "assistant", "content": "reply B"},
    ]
    display_prefix = [
        {"role": "user", "content": "pre-compress 1"},
        {"role": "assistant", "content": "pre reply 1"},
        {"role": "user", "content": "pre-compress 2"},
        {"role": "assistant", "content": "pre reply 2"},
    ]
    # Desktop lineage: pre1=0, pre2=1, postA=2, postB=3
    desktop_ordinal_for_post_b = 3

    server._sessions["sid"] = _session(
        agent=_Agent(),
        history=tip_history,
        display_history_prefix=display_prefix,
    )

    class _StubDb:
        def __init__(self):
            self.replaced = []

        def read_conversation(self, *_args, **_kwargs):
            # Empty durable transcript: proves this ephemeral-style session
            # may take the ordinal-only path past the durability gate.
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            assert reject_active_turn_lease is True
            self.replaced.append((session_id, list(messages)))
            return ReplaceResult(rows=())

    stub_db = _StubDb()

    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        monkeypatch.setattr(server, "_get_db", lambda: stub_db)
        _route_store(monkeypatch, messages=stub_db)

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "sid",
                    "text": "edited post B",
                    "truncate_before_user_ordinal": desktop_ordinal_for_post_b,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"
        assert seen["prompt"] == "edited post B"
        assert seen["history"] == tip_history[:2]
        assert stub_db.replaced == [("session-key", _written(tip_history[:2]))]
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_truncate_oor_includes_structured_user_turn_count(monkeypatch):
    """4018 after compaction must carry recovery fields for Desktop (#82462)."""

    tip_history = [
        {"role": "user", "content": "post-compress A"},
        {"role": "assistant", "content": "reply A"},
    ]
    display_prefix = [
        {"role": "user", "content": "pre-compress 1"},
        {"role": "assistant", "content": "pre reply 1"},
    ]
    # Ordinal 0 points at the ancestor prefix — not editable from the tip.
    server._sessions["sid"] = _session(
        history=tip_history,
        display_history_prefix=display_prefix,
    )

    try:
        monkeypatch.setattr(
            server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
        )
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "sid",
                    "text": "edit ancestor",
                    "truncate_before_user_ordinal": 0,
                    "confirm_truncate": True,
                },
            }
        )
        err = resp.get("error") or {}
        assert err.get("code") == 4018
        data = err.get("data") or {}
        assert data.get("user_turn_count") == 1
        assert data.get("ordinal") == 0
        assert data.get("segment_ordinal") == -1
        assert data.get("prefix_user_count") == 1
    finally:
        server._sessions.pop("sid", None)


def test_prompt_submit_row_id_accepts_full_lineage_ordinal(monkeypatch):
    """Desktop sends rowId + a full-lineage ordinal; both must agree (#82462).

    After compression the client's visible-user ordinal counts the ancestor
    prefix turns while the gateway resolves the row id tip-relative. The
    reconcile cross-check must treat `tip_ordinal + prefix_user_count` as
    agreement, not #82756 drift — and the cut stays aimed by the row id.
    """
    from agent.context_compressor import (
        HISTORICAL_TASK_HEADING,
        SUMMARY_PREFIX,
        _SUMMARY_END_MARKER,
    )

    tip_history = [
        {"_row_id": 501, "role": "user", "content": "post-compress A"},
        {"_row_id": 502, "role": "assistant", "content": "reply A"},
        {"_row_id": 503, "role": "user", "content": "post-compress B"},
        {"_row_id": 504, "role": "assistant", "content": "reply B"},
    ]
    display_prefix = [
        {"role": "user", "content": "pre-compress 1"},
        {"role": "assistant", "content": "pre reply 1"},
        {
            # Legacy pure handoffs did not always carry display_kind=hidden.
            # They are physically user rows but not visible/user-originated
            # turns, so they must not shift the Desktop lineage ordinal.
            "role": "user",
            "content": (
                f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n"
                f"{_SUMMARY_END_MARKER}"
            ),
        },
        {"role": "user", "content": "pre-compress 2"},
        {"role": "assistant", "content": "pre reply 2"},
    ]

    replaced = []

    class _FakeDB:
        def replace_messages(
            self,
            key,
            messages,
            active_only=False,
            archive_dropped=False,
            reject_active_turn_lease=False,
        ):
            assert reject_active_turn_lease is True
            replaced.append((key, list(messages)))

    sess = _session(history=list(tip_history), display_history_prefix=display_prefix)
    server._sessions["lineage-row-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "lineage-row-sid",
                    "text": "edited post B",
                    # Row id resolves to tip ordinal 1; the client counted the
                    # 2 ancestor user turns, so its lineage ordinal is 3.
                    "truncate_before_row_id": 503,
                    "truncate_before_user_ordinal": 3,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None, f"got error: {resp.get('error')}"
        assert sess["history"] == tip_history[:2]
    finally:
        # Release the slot the first turn claimed, as _finalize_session does in
        # production. Popping alone leaks the lease, and the second session below
        # uses the same session_key -- so without this the test fences itself out
        # of its own key and never reaches the mismatch it is checking.
        server._release_active_session_slot(sess)
        server._sessions.pop("lineage-row-sid", None)

    # A genuinely stale ordinal (matches neither the tip space nor the
    # lineage space) must still refuse with the #82756 mismatch.
    sess2 = _session(history=list(tip_history), display_history_prefix=display_prefix)
    server._sessions["lineage-row-sid-2"] = sess2
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    try:
        resp = server.handle_request(
            {
                "id": "2",
                "method": "prompt.submit",
                "params": {
                    "session_id": "lineage-row-sid-2",
                    "text": "edited post B",
                    "truncate_before_row_id": 503,
                    "truncate_before_user_ordinal": 2,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4030
    finally:
        server._release_active_session_slot(sess2)
        server._sessions.pop("lineage-row-sid-2", None)
