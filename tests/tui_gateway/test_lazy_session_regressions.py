"""Reproduction tests for #18370 fallout: lazy session creation regressions.

Tests cover:
1. Bug #20001 — _finalize_session() uses stale session_key after compression rotation
2. Bug #20001 — _sync_session_key_after_compress called post-run_conversation
3. Bug #19029 — pending_title ValueError leaves title wedged
4. Bug #18765 — gateway surfaces null response when agent did work
5. Prune — finalize_orphaned_compression_sessions catches ghost continuations
"""

import contextlib
import threading
import time
import types
from unittest.mock import MagicMock, patch

import pytest

from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _threading_shim(thread_factory):
    """The ``threading`` namespace with ONLY ``Thread`` swapped for ``thread_factory``;
    every other attribute stays the real thing.

    Install this on the ``tui_gateway.server`` module — never on the SHARED
    ``threading`` module (t_b38f0229 recipe, carried to the siblings by
    t_1975c114): the first ``perf_telemetry.emit`` inside a global hijack
    window boots ``QueueListener.start()``, and an inline fake Thread runs the
    listener's forever dequeue loop on the test's main thread (the knob-on
    rc=124 hangs pinned in the t_1975c114 base census). Gateway-owned raw
    spawns resolve ``threading`` through ``server``'s globals
    (``method_ctx.bind_module`` rebinds the RPC bodies), so the
    server-namespace shim inlines exactly the spawns the old global hijack did.
    """
    return types.SimpleNamespace(**{**vars(threading), "Thread": thread_factory})


@pytest.fixture(autouse=True)
def _telemetry_off(monkeypatch):
    """Hermetic telemetry knob: the deployed gateway env exports
    HERMES_PERF_TELEMETRY=1 and every kanban worker shell inherits it, so
    "offline" must be a fixture guarantee, not runner luck (t_b38f0229 pin).
    """
    import perf_telemetry

    monkeypatch.setattr(perf_telemetry, "ENABLED", False)


def _inline_spawn_context_thread(target, *, name, daemon=True, args=(), kwargs=None):
    """Stand-in for ``agent.memory_provider.spawn_context_thread`` returning a
    thread that runs the body inline on the calling thread.

    ``session_lifecycle._start_session_work`` late-imports the real function, so
    patching the MODULE ATTRIBUTE takes effect (never the dotted-string form —
    the compat Finder makes it a silent no-op in a fresh process). The shared
    ``threading`` hijack this replaces inlined that spawn too; leaving it real
    makes a second ``prompt.submit`` observe ``running=True`` and answer
    ``queued`` (measured on t_1975c114). The inline body runs on the calling
    thread, so the real ``ctx_bound`` contextvars transfer is a no-op we skip.
    """
    return types.SimpleNamespace(
        name=name,
        daemon=daemon,
        start=lambda: target(*args, **(kwargs or {})),
        is_alive=lambda: False,
        join=lambda timeout=None: None,
    )


@pytest.fixture(autouse=True)
def _inline_turn_seam(monkeypatch):
    """Route gateway turn bodies (spawn_context_thread) inline — the seam half
    of the t_b38f0229 recipe, matching what the old global hijack inlined."""
    import agent.memory_provider as _memory_provider

    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)


# ===========================================================================
# Helpers
# ===========================================================================

def _make_session_db(tmp_path):
    """A storage interface handle on ``tmp_path``'s state.db for integration-style tests."""
    return storage_handle(tmp_path)


def _tui_session(agent=None, session_key="session-key-old", **extra):
    """Minimal TUI gateway session dict matching server._sessions values."""
    return {
        "agent": agent if agent is not None else types.SimpleNamespace(session_id=session_key),
        "session_key": session_key,
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "slash_worker": None,
        "show_reasoning": False,
        "tool_progress_mode": "all",
        "pending_title": None,
        **extra,
    }


# ===========================================================================
# Bug #20001: _finalize_session uses stale session_key
# ===========================================================================

class TestFinalizeSessionUsesAgentSessionId:
    """After compression rotates agent.session_id, _finalize_session()
    must call end_session() on the NEW (current) session_id, not the stale
    session_key stored in the session dict."""

    def test_finalize_targets_agent_session_id_not_stale_key(self, tmp_path):
        """Reproduction: agent.session_id rotated by compression, but
        session['session_key'] still holds old value. _finalize_session()
        should end the agent's current session."""
        from tui_gateway import server

        db = _make_session_db(tmp_path)

        # Create two sessions: parent (already ended by compression) and continuation
        seed_session(db, "parent-session", "tui", model="test", end_reason="compression")

        seed_session(
            db,
            "continuation-session",
            "tui",
            model="test",
            parent_session_id="parent-session",
        )
        # Continuation is NOT ended — this is the bug state

        # Agent has rotated to continuation session
        agent = types.SimpleNamespace(
            session_id="continuation-session",
            commit_memory_session=lambda h: None,
        )

        # Session dict still holds stale key (the bug condition)
        session = _tui_session(
            agent=agent,
            session_key="parent-session",
            history=[{"role": "user", "content": "hello"}],
        )

        # Monkeypatch _get_db to return our test DB
        with patch.object(server, "_get_db", return_value=db):
            with patch.object(server, "_notify_session_boundary", lambda *a: None):
                server._finalize_session(session, end_reason="tui_close")

        # The continuation session should be ended
        continuation = session_row(db, "continuation-session")
        assert continuation["ended_at"] is not None, (
            "_finalize_session should end the agent's current session (continuation), "
            "not the already-ended parent"
        )
        assert continuation["end_reason"] == "tui_close"



# ===========================================================================
# Bug #20001: _sync_session_key_after_compress post-run_conversation
# ===========================================================================



# ===========================================================================
# Bug #19029: pending_title ValueError wedge
# ===========================================================================

class TestPendingTitleValueError:
    """When set_session_title raises ValueError (duplicate/invalid title),
    pending_title must be cleared — not left wedged forever."""

    def test_valueerror_clears_pending_title(self, monkeypatch):
        """ValueError from set_session_title should drop pending_title."""
        from persistence.conversation.sessions import TitleConflict
        from tui_gateway import server

        mock_db = MagicMock()
        mock_db.set_session_title.side_effect = ValueError("duplicate title")

        class _Agent:
            session_id = "test-session"
            _cached_system_prompt = ""
            def run_conversation(self, prompt, **kw):
                return {
                    "final_response": "ok",
                    "messages": [{"role": "assistant", "content": "ok"}],
                }

        session = _tui_session(
            agent=_Agent(),
            session_key="test-session",
            pending_title="My Title",
        )

        monkeypatch.setattr(server, "_get_db", lambda: mock_db)
        persistence = MagicMock()
        persistence.runtime.pending_ledger_status.return_value = None  # no ledger holds work
        persistence.sessions.set_title.side_effect = TitleConflict("My Title", "other-session")
        monkeypatch.setattr(server, "_persistence_for", lambda _db: contextlib.nullcontext(persistence))
        monkeypatch.setattr(server, "_emit", lambda *a, **kw: None)
        monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
        monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
        monkeypatch.setattr(
            server, "_sync_session_key_after_compress", lambda *a, **kw: None
        )

        class _ImmediateThread:
            def __init__(self, target=None, daemon=None, **kw):
                self._target = target
            def start(self):
                self._target()

        server._sessions["sid"] = session
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))

        try:
            server.handle_request({
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hello"},
            })

            # pending_title should be cleared on ValueError, not left wedged
            assert session.get("pending_title") is None, (
                "ValueError from set_session_title must clear pending_title "
                "so auto-title can take over"
            )
        finally:
            server._sessions.pop("sid", None)



# ===========================================================================
# Bug #18765: Gateway surfaces null response
# ===========================================================================

class TestGatewaySurfacesNullResponse:
    """When the agent does work (api_calls > 0) but returns no final_response,
    the gateway must surface an error to the user instead of silently sending
    nothing. Tests exercise the production _normalize_empty_agent_response helper."""

    def test_partial_response_surfaces_error(self):
        """Agent returns partial=True with no response → user sees error."""
        from gateway.run import _normalize_empty_agent_response

        agent_result = {
            "final_response": None,
            "api_calls": 5,
            "partial": True,
            "interrupted": False,
            "error": "Model generated invalid tool call: nonexistent_tool",
        }

        response = agent_result.get("final_response") or ""
        response = _normalize_empty_agent_response(
            agent_result, response, history_len=10,
        )

        assert response != "", "Null response with api_calls>0 must be surfaced"
        assert "nonexistent_tool" in response



    def test_failed_generic_error(self):
        """Agent failed with non-context error → generic error message."""
        from gateway.run import _normalize_empty_agent_response

        agent_result = {
            "final_response": None,
            "api_calls": 0,
            "failed": True,
            "error": "500 Internal Server Error",
        }

        response = agent_result.get("final_response") or ""
        response = _normalize_empty_agent_response(
            agent_result, response, history_len=5,
        )

        # Plain outcome plus the way forward; the raw provider text stays in the log.
        assert "500 Internal Server Error" not in response
        assert response


    def test_silent_drop_after_stop_surfaces_hint(self):
        """Regression for #31884: after /stop, the next user message hits a
        stale generation token in _run_agent and returns with api_calls=0,
        no failure, no interruption. Without normalization the gateway
        silently drops the turn (response=0 chars). Surface a retry hint
        so the user knows the message was lost."""
        from gateway.run import _normalize_empty_agent_response

        agent_result = {
            "final_response": "",
            "api_calls": 0,
            "failed": False,
            "interrupted": False,
            "partial": False,
        }

        response = agent_result.get("final_response") or ""
        result = _normalize_empty_agent_response(
            agent_result, response, history_len=10,
        )

        assert result, "Silent-drop turn must surface a user-facing hint"


# ===========================================================================
# Prune: finalize_orphaned_compression_sessions
# ===========================================================================

class TestFinalizeOrphanedCompressionSessions:
    """The prune migration marks ghost compression continuations as ended."""

    def test_marks_ghost_continuation_with_compression_parent(self, tmp_path):
        """Ghost session with compression-ended parent + messages → finalized."""
        db = _make_session_db(tmp_path)

        # Parent session (ended by compression — this is the key condition)
        seed_session(db, "parent", "tui", model="test", end_reason="compression")

        # Ghost continuation (has messages, never finalized)
        seed_session(
            db,
            "ghost-cont",
            "tui",
            model="test",
            parent_session_id="parent",
        )
        seed_messages(db, "ghost-cont", {"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"})

        # Make it old enough (fake started_at)
        raw_holder(db)._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET started_at = ? WHERE id = ?",
                (time.time() - 800000, "ghost-cont"),  # ~9 days old
            )
        )

        count = db.lineage.finalize_orphaned_compression_children()
        assert count == 1

        session = session_row(db, "ghost-cont")
        assert session["ended_at"] is not None
        assert session["end_reason"] == "orphaned_compression"






