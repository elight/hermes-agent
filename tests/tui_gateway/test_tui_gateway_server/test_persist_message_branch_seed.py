"""build/persist user-message shaping, native-vision image refs, branch seed transcript shape."""
import types
from persistence.conversation.sessions import TitleSource
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server

from ._helpers import (
    BRANCH_CODEX_MESSAGE_ITEMS,
    BRANCH_CODEX_REASONING_ITEMS,
    BRANCH_REASONING,
    BRANCH_REASONING_CONTENT,
    BRANCH_REASONING_DETAILS,
    _branch_history,
    _branched_assistant,
    _branched_marker,
    _inline_spawn_context_thread,
    _session,
    _threading_shim,
)


def test_build_persist_message_with_image_refs_without_images_returns_text(monkeypatch):
    """#70720: when no images are attached the persisted message is the raw
    prompt — no @image directive prefix is introduced."""
    assert server._build_persist_message_with_image_refs("what is this?", []) == "what is this?"
    assert server._build_persist_message_with_image_refs("", []) == ""


def test_build_persist_message_with_image_refs_appends_existing_paths(monkeypatch, tmp_path):
    """Attached images that still exist on disk are persisted as trailing
    ``@image:<path>`` directive lines so the desktop renders them after a
    restart (instead of the vision-only enrichment that silently breaks)."""
    img = tmp_path / "cat.png"
    img.write_bytes(b"\x89PNG")

    result = server._build_persist_message_with_image_refs("what is in this photo?", [str(img)])

    assert result == f"what is in this photo?\n@image:{img}"


def test_build_persist_message_with_image_refs_skips_missing_paths(monkeypatch, tmp_path):
    """Only paths that still exist are persisted; a missing file must not
    inject a dangling @image ref into the transcript."""
    existing = tmp_path / "a.png"
    existing.write_bytes(b"png")
    missing = str(tmp_path / "gone.png")

    result = server._build_persist_message_with_image_refs("compare them", [str(existing), missing])

    assert result == f"compare them\n@image:{existing}"


def test_build_persist_message_with_image_refs_without_text_is_refs_only(monkeypatch, tmp_path):
    """A stand-alone attachment (no caption) persists as just the directive
    line, so a bare image survives in history and is not dropped as empty."""
    img = tmp_path / "only.png"
    img.write_bytes(b"png")

    assert server._build_persist_message_with_image_refs("", [str(img)]) == f"@image:{img}"


def test_build_persist_message_quotes_paths_containing_spaces(tmp_path):
    """The unquoted alternative in the directive pattern is ``\\S+``, so a path
    with a space parses as a truncated ref with the tail left as loose text.
    Desktop composer images live in the app's userData dir, which on macOS is
    ``~/Library/Application Support/...`` — a space every time."""
    img_dir = tmp_path / "Application Support" / "Hermes" / "composer-images"
    img_dir.mkdir(parents=True)
    img = img_dir / "cat.png"
    img.write_bytes(b"png")

    result = server._build_persist_message_with_image_refs("what is this?", [str(img)])

    assert result == f"what is this?\n@image:`{img}`"


def test_persist_user_message_mirrors_the_shape_sent_to_the_model(tmp_path):
    """A native-vision turn sends ``content`` as a parts list, and the session
    store ignores a plain-string override for a list payload. The override must
    mirror the list shape (ref text + the original image parts) or it is
    silently dropped and the attachment never reaches history."""
    img = tmp_path / "cat.png"
    img.write_bytes(b"png")
    image_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    native_parts = [{"type": "text", "text": "api-only text"}, image_part]

    override = server._build_persist_user_message("what is this?", [str(img)], native_parts)

    assert override == [{"type": "text", "text": f"what is this?\n@image:{img}"}, image_part]


def test_persist_user_message_stays_a_string_for_text_mode(tmp_path):
    """Text-mode (vision-preprocessed) turns send a string, so the override
    stays a string — the shape the session store rewrites directly."""
    img = tmp_path / "cat.png"
    img.write_bytes(b"png")

    override = server._build_persist_user_message("what is this?", [str(img)], "enriched api-only text")

    assert override == f"what is this?\n@image:{img}"


def test_native_vision_turn_persists_a_renderable_image_ref(tmp_path):
    """End to end through the real session-store flush: whichever image input
    mode the turn used, the durable row carries an ``@image:`` ref the desktop
    can render after a restart."""
    from unittest.mock import MagicMock

    from agent.image_routing import build_native_content_parts
    from run_agent import AIAgent

    img_dir = tmp_path / "Application Support" / "composer-images"
    img_dir.mkdir(parents=True)
    img = img_dir / "cat.png"
    img.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d494844520000000100000001080600000"
            "01f15c4890000000a49444154789c6360000002000100ffff0300000600"
            "0557bfabd40000000049454e44ae426082"
        )
    )
    native_parts, skipped = build_native_content_parts("what is in this photo?", [str(img)])
    assert not skipped

    agent = AIAgent.__new__(AIAgent)
    agent._session_db = MagicMock()
    agent._session_db_created = True
    agent.session_id = "s-1"
    agent._last_flushed_db_idx = 0
    agent._persist_disabled = False
    agent._flushed_db_message_ids = set()
    agent._flushed_db_message_session_id = None
    agent._pending_cli_user_message = None
    agent._persist_user_message_timestamp = None
    agent._persist_user_message_idx = 0
    agent._persist_user_message_override = server._build_persist_user_message(
        "what is in this photo?", [str(img)], native_parts
    )

    agent._flush_messages_to_session_db([{"role": "user", "content": native_parts}], [])

    written = agent._session_db.append_messages_batch.call_args.kwargs["messages"][0]["content"]
    assert f"@image:`{img}`" in written
    assert "what is in this photo?" in written
    # The model keeps the pixels for the rest of the session.
    assert any(part.get("type") == "image_url" for part in agent._persist_user_message_override)


def test_prompt_submit_passes_persist_user_message_to_agent(monkeypatch):
    """#70720: _run_prompt_submit must forward the (image-ref-aware) persisted
    user message to run_conversation via persist_user_message, so the gateway
    stores the UI-recognizable form instead of the vision enrichment."""
    captured = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            captured["persist_user_message"] = _kwargs.get("persist_user_message")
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
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hi"},
            }
        )
        assert resp.get("result")

        # Without attachments the persist form equals the raw prompt.
        assert captured.get("persist_user_message") == "hi"
    finally:
        server._sessions.pop("sid", None)


def test_fallback_session_info_reports_session_cwd_not_launch_dir(monkeypatch):
    """A lazily-resumed session must report ITS workspace, not the gateway's.

    ``_fallback_session_info`` used ``_default_session_cwd()`` — the directory the
    gateway process happened to start in — so the desktop Files pane painted the
    wrong project for any session resumed without a built agent (#71254).
    """
    monkeypatch.setattr(server, "_default_session_cwd", lambda: "/gateway/launch/dir")
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: "bb/feature")
    monkeypatch.setattr(server, "_project_info_for_cwd", lambda cwd: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")

    info = server._fallback_session_info({"cwd": "/projects/session-own-repo"})

    assert info["cwd"] == "/projects/session-own-repo"
    assert info["branch"] == "bb/feature"


def test_fallback_session_info_always_emits_branch(monkeypatch):
    """``branch`` is always present so a client can CLEAR a stale label.

    Omitting the key left the desktop showing the previous conversation's branch
    after switching into a non-git session.
    """
    monkeypatch.setattr(server, "_default_session_cwd", lambda: "/gateway/launch/dir")
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: "")
    monkeypatch.setattr(server, "_project_info_for_cwd", lambda cwd: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")

    info = server._fallback_session_info({"cwd": "/plain/folder"})

    assert "branch" in info
    assert info["branch"] == ""


def test_persist_branch_seed_keeps_reasoning_fields(monkeypatch, tmp_path):
    """The seed write must carry the parent's reasoning fields.

    A branch is a draft until its first submit, so this is the only write that
    ever persists the copied transcript. Persisting role/content alone left the
    branch resuming without the parent's reasoning, preserved thinking blocks or
    Codex encrypted-reasoning/message-item continuation state.
    """
    db = storage_handle(tmp_path)
    session = _session(
        session_key="branch-key",
        parent_session_id="parent-key",
        history=_branch_history(),
        seeded=True,  # stamped by session.create: this history exists only in memory
    )
    try:
        seed_session(db, "branch-key", "tui")
        monkeypatch.setattr(server, "_get_db", lambda: db)

        server._persist_branch_seed(session)

        assistant = _branched_assistant(db, "branch-key")
        assert assistant["reasoning"] == BRANCH_REASONING
        assert assistant["reasoning_content"] == BRANCH_REASONING_CONTENT
        assert assistant["reasoning_details"] == BRANCH_REASONING_DETAILS
        assert assistant["codex_reasoning_items"] == BRANCH_CODEX_REASONING_ITEMS
        assert assistant["codex_message_items"] == BRANCH_CODEX_MESSAGE_ITEMS
        marker = _branched_marker(db, "branch-key")
        assert marker is not None, (
            "the branch seed dropped display_kind: the marker re-entered the "
            "truncate ordinal address space as a phantom user turn (#82756)"
        )
        assert session["_branch_seed_persisted"] is True
    finally:
        db.close()


def test_session_branch_keeps_reasoning_fields(monkeypatch, tmp_path):
    """session.branch copies the live transcript with its reasoning fields.

    Same drop as the seed path: the copy loop wrote only role/content, so the
    new session row replayed without the reasoning context the parent had.
    """
    db = storage_handle(tmp_path)
    server._sessions["sid"] = _session(history=_branch_history())
    try:
        seed_session(db, "session-key", "tui")
        monkeypatch.setattr(server, "_get_db", lambda: db)
        monkeypatch.setattr(server, "_new_session_key", lambda: "branch-key")
        monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
        monkeypatch.setattr(server, "_wait_agent", lambda session, rid: None)
        monkeypatch.setattr(
            server, "_claim_active_session_slot", lambda *args, **kwargs: (None, None)
        )
        monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
        monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
        monkeypatch.setattr(
            server, "_make_agent", lambda *args, **kwargs: types.SimpleNamespace()
        )
        monkeypatch.setattr(server, "_init_session", lambda *args, **kwargs: None)

        resp = server.handle_request(
            {"id": "1", "method": "session.branch", "params": {"session_id": "sid"}}
        )

        assert resp.get("result"), f"got error: {resp.get('error')}"
        assert db.sessions.get_title_source("branch-key") == TitleSource.DERIVED
        assistant = _branched_assistant(db, "branch-key")
        assert assistant["reasoning"] == BRANCH_REASONING
        assert assistant["reasoning_content"] == BRANCH_REASONING_CONTENT
        assert assistant["reasoning_details"] == BRANCH_REASONING_DETAILS
        assert assistant["codex_reasoning_items"] == BRANCH_CODEX_REASONING_ITEMS
        assert assistant["codex_message_items"] == BRANCH_CODEX_MESSAGE_ITEMS
        marker = _branched_marker(db, "branch-key")
        assert marker is not None, (
            "session.branch dropped display_kind: the marker re-entered the "
            "truncate ordinal address space as a phantom user turn (#82756)"
        )
    finally:
        server._sessions.pop("sid", None)
        db.close()
