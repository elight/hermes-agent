"""session.steer, session.redirect corrections, inflight snapshots, session.info, idle-gated verbs."""
import contextlib
import threading
import types
from unittest.mock import Mock, patch
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server

from ._helpers import (
    _RecordingSteerAgent,
    _session,
)


# ── session.steer ────────────────────────────────────────────────────


def test_rollback_restore_preserves_composite_carrier_scaffold(monkeypatch, tmp_path):
    """A checkpoint restore drops the live ask but keeps compacted context."""
    from agent.context_compressor import (
        HISTORICAL_TASK_HEADING,
        SUMMARY_PREFIX,
        _SUMMARY_END_MARKER,
    )

    class _Mgr:
        enabled = True
        unsupported_backend_reason = staticmethod(lambda task_id="default": None)

        def list_checkpoints(self, cwd):
            return [{"hash": "abc123"}]

        def restore(self, cwd, target, file_path=None, safe=False):
            return {"success": True, "message": "restored"}

    carrier = {
        "role": "user",
        "content": (
            f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n"
            f"{_SUMMARY_END_MARKER}\n\nREAL ASK"
        ),
    }
    db = storage_handle(tmp_path)
    seed_session(db, "rollback-carrier", "tui")
    seed_messages(db, "rollback-carrier", {"role": "user", "content": carrier["content"]},
                  {"role": "assistant", "content": "answer"})
    durable = conversation(db, "rollback-carrier")
    agent = types.SimpleNamespace(
        _checkpoint_mgr=_Mgr(),
        _session_messages=list(durable),
        _last_flushed_db_idx=len(durable),
        _db_flush_scan_prefix=list(durable),
    )
    server._sessions["sid"] = _session(
        agent=agent,
        history=list(durable),
        session_key="rollback-carrier",
    )
    monkeypatch.setattr(server, "_get_db", lambda: db)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "rollback.restore",
                "params": {"session_id": "sid", "hash": "abc123"},
            }
        )

        assert "result" in resp, resp
        assert resp["result"]["success"] is True
        assert resp["result"]["history_removed"] == 2
        remaining = server._sessions["sid"]["history"]
        assert len(remaining) == 1
        assert remaining[0]["display_kind"] == "hidden"
        assert SUMMARY_PREFIX in remaining[0]["content"]
        assert "REAL ASK" not in remaining[0]["content"]
        cold = conversation(
            db, "rollback-carrier", ConversationRequest(include_row_ids=True)
        )
        assert len(cold) == 1
        assert cold[0]["content"] == remaining[0]["content"]
        assert cold[0]["display_kind"] == "hidden"
        assert cold[0]["_row_id"] == remaining[0]["_row_id"]
        assert agent._session_messages == remaining
        assert agent._last_flushed_db_idx == 1
        assert agent._db_flush_scan_prefix == remaining
        inactive = conversation(
            db, "rollback-carrier", ConversationRequest(view=TranscriptView.ALL)
        )
        assert any("REAL ASK" in str(message.get("content")) for message in inactive)
        assert any(message.get("content") == "answer" for message in inactive)
    finally:
        server._sessions.pop("sid", None)
        db.close()


def test_session_steer_calls_agent_steer_when_agent_supports_it():
    """The TUI RPC method must call agent.steer(text) and return a
    queued status without touching interrupt state.
    """
    calls = {}

    class _Agent:
        def steer(self, text):
            calls["steer_text"] = text
            return True

        def interrupt(self, *args, **kwargs):
            calls["interrupt_called"] = True

    server._sessions["sid"] = _session(agent=_Agent(), running=True)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.steer",
                "params": {"session_id": "sid", "text": "also check auth.log"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert "result" in resp, resp
    assert resp["result"]["status"] == "queued"
    assert resp["result"]["text"] == "also check auth.log"
    assert calls["steer_text"] == "also check auth.log"
    assert "interrupt_called" not in calls  # must NOT interrupt


def test_session_steer_on_idle_session_is_rejected_not_parked():
    """#64578: with no live turn a steer has no tool call to ride. Accepting it parked the text in
    the agent's pending-steer slot, where the next turn's pre-API drain spliced it after an OLD tool
    row. It must come back 'rejected' (clients then send it as a normal prompt) and never reach
    agent.steer()."""
    agent = _RecordingSteerAgent()
    server._sessions["sid"] = _session(agent=agent, running=False)
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.steer", "params": {"session_id": "sid", "text": "check the logs"}}
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["result"]["status"] == "rejected", resp
    assert agent.steered == []


def test_steer_slash_on_idle_session_sends_as_next_turn():
    """#64578: idle `/steer <text>` via command.dispatch must go out as a normal next-turn message
    with a notice saying so, not claim "Steer queued" while stashing the text on the agent."""
    agent = _RecordingSteerAgent()
    server._sessions["sid"] = _session(agent=agent, running=False)
    try:
        res = server._methods["command.dispatch"](
            "1", {"name": "steer", "arg": "check the logs", "session_id": "sid"})
    finally:
        server._sessions.pop("sid", None)

    result = res["result"]
    assert result["type"] == "send"
    assert result["message"] == "check the logs"
    assert result.get("notice")
    assert agent.steered == []


def test_steer_slash_during_live_turn_still_steers():
    agent = _RecordingSteerAgent()
    server._sessions["sid"] = _session(agent=agent, running=True)
    try:
        res = server._methods["command.dispatch"](
            "1", {"name": "steer", "arg": "check the logs", "session_id": "sid"})
    finally:
        server._sessions.pop("sid", None)

    assert res["result"]["type"] == "exec"
    assert agent.steered == ["check the logs"]


def test_session_steer_rejects_empty_text():
    server._sessions["sid"] = _session(
        agent=types.SimpleNamespace(steer=lambda t: True)
    )
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.steer",
                "params": {"session_id": "sid", "text": "   "},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert "error" in resp, resp
    assert resp["error"]["code"] == 4002


def test_session_steer_errors_when_agent_has_no_steer_method():
    server._sessions["sid"] = _session(agent=types.SimpleNamespace())  # no steer()
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.steer",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert "error" in resp, resp
    assert resp["error"]["code"] == 4010


def test_session_redirect_calls_capable_core_agent(monkeypatch):
    calls = []
    agent = types.SimpleNamespace(
        _supports_active_turn_redirect=True,
        redirect=lambda text: calls.append(text) or True,
    )
    session = _session(agent=agent)
    session["inflight_turn"] = {"user": "original request", "assistant": "partial reply"}
    server._sessions["sid"] = session
    try:
        before = session.get("last_active")
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.redirect",
                "params": {"session_id": "sid", "text": "use Postgres"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["result"] == {
        "status": "redirected",
        "text": "use Postgres",
    }
    assert calls == ["use Postgres"]
    # The correction is recorded alongside the prompt that started the turn,
    # never over it — resume must be able to rebuild both bubbles.
    assert session["inflight_turn"]["user"] == "original request"
    assert session["inflight_turn"]["corrections"] == ["use Postgres"]
    assert session.get("last_active") is not None
    assert before is None or session["last_active"] >= before


def test_session_redirect_rpc_drops_queued_duplicate_of_inflight_user():
    """#84417: Desktop ``session.redirect`` must purge stale self-duplicates.

    Production path: renderer steers via ``session.redirect`` (not
    ``prompt.submit``). A self-copy of the live original user text already in
    the server queue must not survive a successful redirect — otherwise
    post-turn ``_drain_queued_prompt`` restarts prompt P after Q is handled.
    Unrelated next-turn envelopes stay.
    """
    original = "deepseek released a new flash model — I changed all settings to flash"
    agent = types.SimpleNamespace(
        _supports_active_turn_redirect=True,
        redirect=lambda text: True,
    )
    session = _session(agent=agent, running=True)
    session["inflight_turn"] = {
        "user": original,
        "assistant": "partial",
        "streaming": True,
        "error": "",
    }
    session["queued_prompt"] = {"text": original, "transport": "ws-1"}
    session["queued_prompts"] = [
        {"text": original, "transport": "ws-1"},
        {"text": "unrelated later task", "transport": "ws-1"},
    ]
    server._sessions["sid"] = session
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.redirect",
                "params": {
                    "session_id": "sid",
                    "text": "what about the pricing instead?",
                },
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["result"]["status"] == "redirected"
    assert session["inflight_turn"]["user"] == original
    assert session["inflight_turn"]["corrections"] == [
        "what about the pricing instead?"
    ]
    # Self-duplicates of the live original are gone; legitimate follow-up kept.
    assert session.get("queued_prompt") == {
        "text": "unrelated later task",
        "transport": "ws-1",
    }
    assert not session.get("queued_prompts")


def test_session_redirect_build_window_scrubs_stale_p_when_queuing_q():
    """#84417: build-window queue of Q must not leave P ahead of Q."""
    original = "live original P"
    session = _session(running=True)
    session["agent"] = None  # async agent build window
    session["inflight_turn"] = {
        "user": original,
        "assistant": "",
        "streaming": True,
        "error": "",
    }
    session["queued_prompt"] = {"text": original, "transport": "ws-1"}
    server._sessions["sid"] = session
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.redirect",
                "params": {"session_id": "sid", "text": "correction Q"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["result"] == {"status": "queued", "text": "correction Q"}
    assert session["queued_prompt"]["text"] == "correction Q"
    assert not session.get("queued_prompts")


def test_session_redirect_records_correction_without_erasing_prompt():
    """A redirect must not overwrite the turn's original user text.

    The inflight snapshot is the only thing session.resume can replay, so
    overwriting ``user`` erased the prompt that started the turn and the
    client repainted the thread with the user's message missing.
    """
    session = {}
    server._start_inflight_turn(session, "remove the session counts")
    server._append_inflight_delta(session, "Moving.")
    server._record_inflight_correction(session, "hurry up")
    server._record_inflight_correction(session, "and the worktree ones")

    snapshot = server._inflight_snapshot(session)
    assert snapshot is not None

    assert snapshot["user"] == "remove the session counts"
    assert snapshot["corrections"] == ["hurry up", "and the worktree ones"]


def test_inflight_snapshot_carries_arrival_order_offsets():
    """Each correction records how much assistant text had already streamed.

    Resuming clients rebuild ARRIVAL order from these boundaries: the
    correction bubble lands after the output the user had already seen and
    before the output it redirected (#73793), instead of above the whole
    reply.
    """
    session = {}
    server._start_inflight_turn(session, "remove the session counts")
    server._append_inflight_delta(session, "Moving.")
    server._record_inflight_correction(session, "hurry up")
    server._append_inflight_delta(session, "Still.")
    server._record_inflight_correction(session, "and the worktree ones")
    server._append_inflight_delta(session, "Done soon.")

    snapshot = server._inflight_snapshot(session)
    assert snapshot is not None

    assert snapshot["corrections"] == ["hurry up", "and the worktree ones"]
    assert snapshot["correction_offsets"] == [len("Moving."), len("Moving.Still.")]


def test_turn_admission_carries_synthetic_display_metadata_into_inflight_snapshot(monkeypatch):
    """A reconnect must retain the typed synthetic user bubble (#112144)."""
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_args: None)
    agent = Mock()
    session = {"agent": agent, "attached_images": [], "history_lock": threading.RLock()}
    display_metadata = {"display_text": "Finished syncing the workspace"}

    assert server._admit_prompt_turn(
        "sid", session, "process completed", None, None, "process_complete", display_metadata,
    ) == ([], agent)

    snapshot = server._inflight_snapshot(session)

    assert snapshot is not None
    assert snapshot["display_kind"] == "process_complete"
    assert snapshot["display_metadata"] == {"display_text": "Finished syncing the workspace"}


def test_inflight_snapshot_omits_offsets_when_not_fully_recorded():
    """A pre-upgrade in-memory turn may carry corrections without offsets.

    The parallel list is only sent when every correction has one, so clients
    can trust the pairing and older snapshots degrade to the no-offset path.
    """
    session = {}
    server._start_inflight_turn(session, "prompt")
    turn = session["inflight_turn"]
    turn["corrections"] = ["legacy correction"]

    snapshot = server._inflight_snapshot(session)
    assert snapshot is not None

    assert snapshot["corrections"] == ["legacy correction"]
    assert "correction_offsets" not in snapshot


def test_inflight_snapshot_omits_corrections_when_none_recorded():
    session = {}
    server._start_inflight_turn(session, "just the prompt")

    snapshot = server._inflight_snapshot(session)
    assert snapshot is not None
    assert "corrections" not in snapshot


def test_new_turn_does_not_inherit_prior_turn_corrections():
    session = {}
    server._start_inflight_turn(session, "first prompt")
    server._record_inflight_correction(session, "first correction")
    server._start_inflight_turn(session, "second prompt")

    snapshot = server._inflight_snapshot(session)
    assert snapshot is not None

    assert snapshot["user"] == "second prompt"
    assert "corrections" not in snapshot


def test_session_redirect_queues_during_agent_build_window(monkeypatch):
    # A fresh turn flips running=True and builds the agent asynchronously, so
    # session["agent"] is briefly None. A correction landing here must queue
    # (lossless, reaches the model next turn), not hard-reject as unsupported.
    session = _session(running=True)
    session["agent"] = None
    server._sessions["sid"] = session
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.redirect",
                "params": {"session_id": "sid", "text": "wait, use SQLite"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["result"] == {"status": "queued", "text": "wait, use SQLite"}
    assert session["queued_prompt"]["text"] == "wait, use SQLite"


def test_session_redirect_rejects_when_idle_without_agent(monkeypatch):
    # No live turn and no agent: nothing to redirect, and we must not queue a
    # phantom turn — keep the explicit unsupported rejection.
    session = _session(running=False)
    session["agent"] = None
    server._sessions["sid"] = session
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "session.redirect",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert resp["error"]["code"] == 4010
    assert session.get("queued_prompt") is None


def test_session_info_includes_session_title(monkeypatch):
    class _FakeDB:
        pass

    class _FakeSessions:
        def get_title(self, key):
            assert key == "session-key"
            return "Dashboard title"

    persistence = types.SimpleNamespace(sessions=_FakeSessions())
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, _FakeDB) else None))

    info = server._session_info(
        types.SimpleNamespace(tools=[], model="test/model", provider="openai-codex"),
        {"session_key": "session-key", "history": []},
    )

    assert info["title"] == "Dashboard title"


def test_session_info_reports_pending_model_switch(monkeypatch):
    """A model queued mid-turn shows as the session's model in session.info, so
    the end-of-turn settle doesn't blip the UI back to the still-live old model
    before the switch applies at the next turn start."""
    agent = types.SimpleNamespace(tools=[], model="old/model", provider="openai")
    session = {
        "session_key": "",
        "history": [],
        "pending_model_switch": {
            "raw": "new/model --provider anthropic",
            "display_model": "new/model",
            "display_provider": "anthropic",
        },
    }

    info = server._session_info(agent, session)
    assert info["model"] == "new/model"
    assert info["provider"] == "anthropic"

    # With nothing queued the live agent model wins, as before.
    session.pop("pending_model_switch")
    assert server._session_info(agent, session)["model"] == "old/model"


def test_session_info_includes_turn_started_at():
    agent = types.SimpleNamespace(tools=[], model="", provider="")
    session = {
        "history": [],
        "inflight_turn": {"started_at": 1_700_000_123.5},
        "running": True,
    }

    assert server._session_info(agent, session)["turn_started_at"] == 1_700_000_123.5

    session["inflight_turn"] = None
    session["running"] = False
    assert server._session_info(agent, session)["turn_started_at"] is None


# ---------------------------------------------------------------------------
# History-mutating commands must reject while session.running is True.
# Without these guards, prompt.submit's post-run history write either
# clobbers the mutation (version matches) or silently drops the agent's
# output (version mismatch) — both produce UI<->backend state desync.
# ---------------------------------------------------------------------------


def test_session_undo_rejects_while_running():
    """Fix for TUI silent-drop #1: /undo must not mutate history
    while the agent is mid-turn — would either clobber the undo or
    cause prompt.submit to silently drop the agent's response."""
    server._sessions["sid"] = _session(
        running=True,
        history=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ],
    )
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.undo", "params": {"session_id": "sid"}}
        )
        assert resp.get("error"), "session.undo should reject while running"
        assert resp["error"]["code"] == 4009
        # History must be unchanged
        assert len(server._sessions["sid"]["history"]) == 2
    finally:
        server._sessions.pop("sid", None)


def test_session_undo_allowed_when_idle():
    """Regression guard: when not running, /undo still works."""
    server._sessions["sid"] = _session(
        running=False,
        session_key="",
        history=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ],
    )
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.undo", "params": {"session_id": "sid"}}
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"
        assert resp["result"]["removed"] == 2
        assert server._sessions["sid"]["history"] == []
    finally:
        server._sessions.pop("sid", None)


def test_session_compress_rejects_while_running(monkeypatch):
    server._sessions["sid"] = _session(running=True)
    try:
        resp = server.handle_request(
            {"id": "1", "method": "session.compress", "params": {"session_id": "sid"}}
        )
        assert resp.get("error")
        assert resp["error"]["code"] == 4009
    finally:
        server._sessions.pop("sid", None)


def test_rollback_restore_rejects_full_history_while_running(monkeypatch):
    """Full-history rollback must reject; file-scoped rollback still allowed."""
    server._sessions["sid"] = _session(running=True)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "rollback.restore",
                "params": {"session_id": "sid", "hash": "abc"},
            }
        )
        assert resp.get("error"), "full-history rollback should reject while running"
        assert resp["error"]["code"] == 4009
    finally:
        server._sessions.pop("sid", None)
