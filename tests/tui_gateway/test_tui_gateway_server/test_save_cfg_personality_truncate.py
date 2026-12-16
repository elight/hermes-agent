"""_save_cfg comment preservation, personality-marker truncate offsets, truncation archive resolves."""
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


# ── _save_cfg comment-preservation regression tests ────────────────────────
#
# Until ~mid-2026 _save_cfg used yaml.safe_dump on a deep-loaded config dict.
# Every /personality (or /reasoning, /details_mode, /prompt, ...) write
# silently rewrote ~/.hermes/config.yaml top-to-bottom — top-level keys
# reordered alphabetically, comments stripped, kaomoji/Chinese in stored
# personality prompts mangled to \uXXXX escapes. These tests pin the
# user-visible behavior of the comment-preserving replacement so we don't
# regress.


def test_save_cfg_preserves_user_comments(tmp_path, monkeypatch):
    """The TUI gateway must not strip user-edited comments on setting writes."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "# top of file note\n"
        "model:\n"
        "  # provider rationale\n"
        "  default: claude-opus-4-7\n"
        "display:\n"
        "  skin: default  # trailing skin note\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "_hermes_home", tmp_path)

    server._save_cfg(
        {
            "model": {"default": "claude-opus-4-7"},
            "display": {"skin": "mono"},
        }
    )

    text = cfg_path.read_text(encoding="utf-8-sig")
    assert "# top of file note" in text
    assert "# provider rationale" in text
    assert "# trailing skin note" in text

    import hermes_yaml as _yaml

    parsed = _yaml.safe_load(text)
    assert parsed["display"]["skin"] == "mono"


def test_save_cfg_preserves_top_level_key_order(tmp_path, monkeypatch):
    """Top-level keys must keep the file's hand-edited ordering instead of
    being rewritten alphabetically by the underlying YAML dumper."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "model:\n"
        "  default: claude-opus-4-7\n"
        "toolsets:\n"
        "  - hermes-cli\n"
        "agent:\n"
        "  max_turns: 90\n"
        "display:\n"
        "  skin: default\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "_hermes_home", tmp_path)

    # Caller's dict iteration order is intentionally alphabetical to confirm
    # the helper consults disk order, not caller order.
    server._save_cfg(
        {
            "agent": {"max_turns": 90},
            "display": {"skin": "mono"},
            "model": {"default": "claude-opus-4-7"},
            "toolsets": ["hermes-cli"],
        }
    )

    text = cfg_path.read_text(encoding="utf-8-sig")
    top_keys = [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line and not line.startswith(" ") and not line.startswith("-")
        and not line.startswith("#")
    ]
    assert top_keys == ["model", "toolsets", "agent", "display"]


def test_save_cfg_keeps_unicode_personalities_readable(tmp_path, monkeypatch):
    """The catgirl/kawaii personality prompts must stay readable on disk
    instead of being \\uXXXX-escaped on every unrelated setting write."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "agent:\n"
        "  personalities:\n"
        "    catgirl: \"nya (=^･ω･^=) 你好\"\n"
        "display:\n"
        "  skin: default\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "_hermes_home", tmp_path)

    # Simulate an unrelated /skin write — must not corrupt the catgirl
    # personality string sitting in agent.personalities.
    server._save_cfg(
        {
            "agent": {"personalities": {"catgirl": "nya (=^･ω･^=) 你好"}},
            "display": {"skin": "mono"},
        }
    )

    text = cfg_path.read_text(encoding="utf-8-sig")
    assert "你好" in text
    assert "(=^･ω･^=)" in text
    assert "\\u4f60" not in text


def test_personality_marker_does_not_shift_truncate_ordinal(monkeypatch):
    """A personality pivot must not occupy a slot in the ordinal address space.

    ``_apply_personality_to_session`` injects its pivot as ``role=user`` so
    strict OpenAI-compatible providers accept it mid-conversation. Untagged, the
    ordinal filter (``role == "user" and not display_kind``) counted it as a
    real user turn while no client renders it as one, so every rewind issued
    after a personality change resolved one turn too early and
    ``replace_messages()`` hard-deleted the extra span (#82756, third occurrence
    after #70516 / #80763).

    The sibling ``test_prompt_submit_truncate_ordinal_skips_display_kind_rows``
    pins the filter itself; this one pins the producer, which is where the
    invariant was actually broken.
    """

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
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

    class _StubDb:
        def __init__(self):
            self.replaced = []

        def read_conversation(self, *_args, **_kwargs):
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            self.replaced.append((session_id, list(messages)))
            return ReplaceResult(rows=())

    session = _session(
        agent=_Agent(),
        history=[
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first reply"},
        ],
    )
    server._sessions["personality-ordinal-sid"] = session
    stub_db = _StubDb()

    try:
        monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
        monkeypatch.setattr(server, "_emit", lambda *a: None)

        # Real production injection point — not a hand-written marker dict.
        server._apply_personality_to_session(
            "personality-ordinal-sid", session, "talk like a pirate", "pirate"
        )

        marker = session["history"][-1]
        assert marker["role"] == "user", "provider compatibility: pivot rides as a user turn"

        # Two more real turns land after the personality change.
        session["history"].extend(
            [
                {"role": "user", "content": "second"},
                {"role": "assistant", "content": "second reply"},
                {"role": "user", "content": "third"},
                {"role": "assistant", "content": "third reply"},
            ]
        )
        history_before = list(session["history"])
        third_index = history_before.index({"role": "user", "content": "third"})

        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_get_db", lambda: stub_db)
        _route_store(monkeypatch, messages=stub_db)

        # The client counts three user bubbles (first=0, second=1, third=2) —
        # it never sees the pivot. Rewinding to "third" must cut exactly there.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "personality-ordinal-sid",
                    "text": "third, reworded",
                    "truncate_before_user_ordinal": 2,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result"), f"got error: {resp.get('error')}"

        expected = history_before[:third_index]
        assert stub_db.replaced == [("session-key", _written(expected))], (
            "the pivot shifted the ordinal: the cut landed at "
            f"{len(stub_db.replaced[0][1]) if stub_db.replaced else None} instead of {third_index}"
        )
        # The turn before the target must survive — that is the span the three
        # reported incidents lost.
        assert {"role": "user", "content": "second"} in expected
        # And the mechanism that keeps it out of the address space, so a future
        # producer cannot regress this by dropping the tag.
        assert marker.get("display_kind"), (
            "an untagged role=user pivot silently consumes a truncate ordinal slot"
        )
    finally:
        server._sessions.pop("personality-ordinal-sid", None)


def test_prompt_submit_truncation_archives_instead_of_deleting(monkeypatch):
    """The rewind write must be recoverable, not a hard DELETE.

    #70516 / #80763 / #82756 all ended at this one call, and all three were
    unrecoverable for the same reason: `replace_messages` DELETEs the rows and
    the FTS entry goes with them. Guarding the *aim* of a rewind still leaves
    every other way of aiming it wrong terminal, so the write itself has to
    stop destroying. The storage-layer contract this relies on is pinned in
    tests/contracts/test_replace_transcript_contract.py.
    """

    captured = {}

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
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

    class _StubDb:
        def read_conversation(self, *_args, **_kwargs):
            return ()

        def replace_transcript(self, session_id, messages, mode, reject_active_turn_lease=False):
            captured["mode"] = mode
            captured["reject_active_turn_lease"] = reject_active_turn_lease
            return ReplaceResult(rows=())

    server._sessions["archive-trunc-sid"] = _session(
        agent=_Agent(),
        history=[
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first reply"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "second reply"},
        ],
    )

    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_get_db", lambda: _StubDb())
        _route_store(monkeypatch, messages=_StubDb())

        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "archive-trunc-sid",
                    "text": "second, reworded",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )

        assert resp.get("result"), f"got error: {resp.get('error')}"
        assert captured.get("mode") is ReplaceMode.ARCHIVE_DROPPED, (
            "a rewind must soft-archive the turns it drops, not DELETE them"
        )
        # #80216: still must not touch rows archived by an earlier compaction.
        assert captured.get("mode") is not ReplaceMode.DESTRUCTIVE
        assert captured.get("reject_active_turn_lease") is True
    finally:
        server._sessions.pop("archive-trunc-sid", None)


def test_prompt_submit_unmatched_row_id_refuses_even_with_ordinal(monkeypatch):
    """#82959: Unknown row_id must refuse (4018), not fall back to a client ordinal."""
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"_row_id": 101, "role": "user", "content": "first"},
        {"_row_id": 102, "role": "assistant", "content": "reply 1"},
        {"_row_id": 103, "role": "user", "content": "second"},
        {"_row_id": 104, "role": "assistant", "content": "reply 2"},
    ]
    sess = _session(history=list(history))
    server._sessions["fallback-row-id-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        # Stale row_id 999 not in history — even with a valid ordinal, refuse.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "fallback-row-id-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 999,
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
        assert replaced == []
        assert len(sess["history"]) == 4
    finally:
        server._sessions.pop("fallback-row-id-sid", None)


def test_prompt_submit_unmatched_message_id_refuses_even_with_ordinal(monkeypatch):
    """#82959: Unknown message_id must refuse; no silent ordinal degradation."""
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    # Production-shaped history: no renderer "id" keys on user dicts.
    history = [
        {"_row_id": 201, "role": "user", "content": "first"},
        {"_row_id": 202, "role": "assistant", "content": "reply 1"},
        {"_row_id": 203, "role": "user", "content": "second"},
        {"_row_id": 204, "role": "assistant", "content": "reply 2"},
    ]
    sess = _session(history=list(history))
    server._sessions["synthetic-msg-id-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "synthetic-msg-id-sid",
                    "text": "fresh start",
                    "truncate_before_message_id": "user-1723456789-0",
                    "truncate_before_user_ordinal": 0,
                    "confirm_truncate": True,
                    "confirm_empty_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
        assert replaced == []
        assert len(sess["history"]) == 4
    finally:
        server._sessions.pop("synthetic-msg-id-sid", None)


def test_prompt_submit_row_id_resolves_via_db_when_memory_lacks_stamps(monkeypatch):
    """#82959: After turn rewrite strips _row_id, resolve against durable DB history."""
    replaced = []
    # Live memory after turn completion: provider-format, no _row_id stamps.
    live_history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]
    durable_history = [
        {"_row_id": 501, "role": "user", "content": "first"},
        {"_row_id": 502, "role": "assistant", "content": "reply 1"},
        {"_row_id": 503, "role": "user", "content": "second"},
        {"_row_id": 504, "role": "assistant", "content": "reply 2"},
    ]

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

        def read_conversation(self, key, request):
            assert request.include_row_ids is True
            return tuple(ConversationMessage.from_openai_message(m) for m in durable_history)

    sess = _session(history=list(live_history), session_key="db-row-key")
    server._sessions["db-row-resolve-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "db-row-resolve-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 503,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None, resp
        assert len(sess["history"]) == 2
        assert sess["history"][-1]["content"] == "reply 1"
        assert len(replaced) == 1
        # Healing: live list should now carry stamps for subsequent rewinds.
        assert sess["history"][0].get("_row_id") == 501
    finally:
        server._sessions.pop("db-row-resolve-sid", None)
