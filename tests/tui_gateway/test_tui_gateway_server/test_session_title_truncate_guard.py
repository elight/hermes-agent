"""session.title persistence, notification event routing, prompt.submit truncate/ordinal/row-id guards."""
import pytest
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tui_gateway import server

from ._helpers import (
    _HandleRepositories,
    _fakes_are_handles,
    _lineage_persistence_for,
    _mk_merge_fake_db,
    _route_store,
    _session,
    _stored,
    _written,
)


def test_session_title_creates_row_and_sets_immediately_when_not_ready(monkeypatch):
    """An explicit /title before the first message must persist NOW, not queue.

    Regression: the desktop deferred the DB row to the first prompt, so a
    /title typed before any message only stashed ``pending_title`` and relied
    on a post-turn apply block. When that turn never landed under the session
    key, the title was silently lost and the sidebar fell back to the message
    preview. The handler now creates the row up front (mirroring the messaging
    gateway) so an explicit /title takes effect immediately.
    """
    state = {"row": None, "title": None, "ensured": False}

    class _FakeDB(_HandleRepositories):
        def get_title(self, _key):
            return state["title"]

        def get(self, _key):
            return None if state["row"] is None else _stored(state["row"])

        def set_title(self, _key, title):
            # Mirrors the store: the UPDATE affects 0 rows until the row exists.
            if state["row"] is None:
                return False
            state["title"] = title
            return True

    fake_db = _FakeDB()
    _fakes_are_handles(monkeypatch, _FakeDB)

    def _fake_ensure_row(_session):
        # The real _ensure_session_db_row does an INSERT OR IGNORE.
        state["ensured"] = True
        state["row"] = {"id": "session-key", "title": None}

    import contextlib

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield fake_db

    server._sessions["sid"] = _session(pending_title=None)
    monkeypatch.setattr(server, "_get_db", lambda: fake_db)
    monkeypatch.setattr(server, "_ensure_session_db_row", _fake_ensure_row)
    monkeypatch.setattr(server, "_session_db", _fake_session_db)
    try:
        set_resp = server.handle_request(
            {
                "id": "1",
                "method": "session.title",
                "params": {"session_id": "sid", "title": "my-custom-name"},
            }
        )

        # No longer queued — the row is created and the title set immediately.
        assert set_resp["result"]["pending"] is False
        assert set_resp["result"]["title"] == "my-custom-name"
        assert state["ensured"] is True, "the row must be created up front"
        assert state["title"] == "my-custom-name"
        assert server._sessions["sid"]["pending_title"] is None

        # A subsequent read reflects the persisted title.
        get_resp = server.handle_request(
            {"id": "2", "method": "session.title", "params": {"session_id": "sid"}}
        )
        assert get_resp["result"]["title"] == "my-custom-name"
    finally:
        server._sessions.pop("sid", None)


def test_session_title_falls_back_to_queue_when_row_create_fails(monkeypatch):
    """If row creation can't take (DB down / racing writer), keep the queue.

    The post-turn apply block is still the recovery path, so a /title that
    can't persist up front must not be dropped — it falls back to
    ``pending_title`` exactly as before.
    """

    class _FakeDB(_HandleRepositories):
        def get_title(self, _key):
            return None

        def get(self, _key):
            return None

        def set_title(self, _key, _title):
            return False

    fake_db = _FakeDB()
    _fakes_are_handles(monkeypatch, _FakeDB)

    def _fake_ensure_row(_session):
        # Simulate a persist that didn't take — row still absent.
        pass

    import contextlib

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield fake_db

    server._sessions["sid"] = _session(pending_title=None)
    monkeypatch.setattr(server, "_get_db", lambda: fake_db)
    monkeypatch.setattr(server, "_ensure_session_db_row", _fake_ensure_row)
    monkeypatch.setattr(server, "_session_db", _fake_session_db)
    try:
        set_resp = server.handle_request(
            {
                "id": "1",
                "method": "session.title",
                "params": {"session_id": "sid", "title": "queued title"},
            }
        )

        assert set_resp["result"]["pending"] is True
        assert set_resp["result"]["title"] == "queued title"
        assert server._sessions["sid"]["pending_title"] == "queued title"

        get_resp = server.handle_request(
            {"id": "2", "method": "session.title", "params": {"session_id": "sid"}}
        )
        assert get_resp["result"]["title"] == "queued title"
    finally:
        server._sessions.pop("sid", None)


def test_notification_event_routing_by_session_key(monkeypatch):
    """Background-process events surface only in the session that owns them."""
    mine = _session(session_key="mine")
    other = _session(session_key="other")
    monkeypatch.setattr(server, "_sessions", {"a": mine, "b": other})

    # My own event → handle it.
    assert server._notification_event_belongs_elsewhere("a", mine, {"session_key": "mine"}) is False
    # Global/system event with no owner → handle it.
    assert server._notification_event_belongs_elsewhere("a", mine, {"session_key": ""}) is False
    assert server._notification_event_belongs_elsewhere("a", mine, {}) is False
    # Owned by another *live* session → defer to that session's poller.
    assert server._notification_event_belongs_elsewhere("a", mine, {"session_key": "other"}) is True
    # Owner is gone (not in _sessions) → handle as fallback so it isn't lost.
    assert server._notification_event_belongs_elsewhere("a", mine, {"session_key": "ghost"}) is False


def test_async_delegation_event_prefers_origin_ui_session(monkeypatch):
    """Detached subagent completions return to the commissioning TUI tab.

    Regression: when the durable session key was stale/orphaned, whichever
    desktop poller woke first could consume the async result and inject it into
    an unrelated session.
    """
    mine = _session(session_key="current-key")
    other = _session(session_key="unrelated-key")
    monkeypatch.setattr(server, "_sessions", {"origin-sid": mine, "other-sid": other})
    monkeypatch.setattr(server, "_get_db", lambda: None)
    evt = {
        "type": "async_delegation",
        "session_key": "stale-or-rotated-key",
        "origin_ui_session_id": "origin-sid",
    }

    assert server._notification_event_belongs_elsewhere("other-sid", other, evt) is True
    assert server._notification_event_belongs_elsewhere("origin-sid", mine, evt) is False


def test_notification_event_follows_compression_continuation(monkeypatch):
    """Events keyed to a compressed parent route to the live continuation."""
    old_parent = _session(session_key="old-parent")
    live_tip = _session(session_key="new-tip")
    monkeypatch.setattr(server, "_sessions", {"old-sid": old_parent, "tip-sid": live_tip})

    class _DB:
        def resolve_resume_target(self, session_id):
            return "new-tip" if session_id == "old-parent" else session_id

    monkeypatch.setattr(server, "_get_db", lambda: _DB())
    monkeypatch.setattr(server, "_persistence_for", _lineage_persistence_for)
    evt = {"type": "async_delegation", "session_key": "old-parent"}

    assert server._notification_event_belongs_elsewhere("old-sid", old_parent, evt) is True
    assert server._notification_event_belongs_elsewhere("tip-sid", live_tip, evt) is False
    # A third session must leave it alone for the continuation's poller.
    third = _session(session_key="third")
    monkeypatch.setattr(
        server,
        "_sessions",
        {"old-sid": old_parent, "tip-sid": live_tip, "third-sid": third},
    )
    assert server._notification_event_belongs_elsewhere("third-sid", third, evt) is True


def test_finalized_origin_ui_session_falls_back_to_live_continuation(monkeypatch):
    """A closed origin tab must not steal its resumed continuation's result."""
    finalized_origin = _session(session_key="old-parent", _finalized=True)
    live_tip = _session(session_key="new-tip")
    monkeypatch.setattr(
        server,
        "_sessions",
        {"origin-sid": finalized_origin, "tip-sid": live_tip},
    )

    class _DB:
        def resolve_resume_target(self, session_id):
            return "new-tip" if session_id == "old-parent" else session_id

    monkeypatch.setattr(server, "_get_db", lambda: _DB())
    monkeypatch.setattr(server, "_persistence_for", _lineage_persistence_for)
    evt = {
        "type": "async_delegation",
        "session_key": "old-parent",
        "origin_ui_session_id": "origin-sid",
    }

    assert server._notification_event_belongs_elsewhere("origin-sid", finalized_origin, evt) is True
    assert server._notification_event_belongs_elsewhere("tip-sid", live_tip, evt) is False


def test_prompt_submit_rejects_negative_truncate_ordinal(monkeypatch):
    """A negative truncate_before_user_ordinal must be rejected, not honoured.

    The handler validates the upper bound (`ordinal >= len(user_indices)`) but a
    negative ordinal would otherwise slip through and hit Python negative
    indexing: `user_indices[-1]` selects the LAST user turn, truncating history
    to everything before it and persisting that loss via replace_messages — an
    unrecoverable overwrite of the session DB. Reject it on the safe 4018 path
    and leave the in-memory history and the DB untouched.
    """
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "done"},
    ]
    server._sessions["trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    # If the guard ever lets a negative ordinal through, these would run and the
    # session would be marked busy; failing here makes that regression loud.
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "trunc-sid",
                    "text": "next",
                    "truncate_before_user_ordinal": -1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp["error"]["code"] == 4018
        # History and the DB are left exactly as they were — no silent loss.
        assert server._sessions["trunc-sid"]["history"] == history
        assert server._sessions["trunc-sid"]["running"] is False
        assert replaced == []
    finally:
        server._sessions.pop("trunc-sid", None)


def test_prompt_submit_refuses_boolean_ordinal(monkeypatch):
    """A JSON `true` ordinal must return 4004, not coerce to turn 1.

    bool is an int subclass, so `int(True) == 1`: a client bug that sends
    `truncate_before_user_ordinal: true` with confirm_truncate would aim a
    confirmed rewind at the SECOND user turn and hard-truncate everything
    after the first — the same silent-loss class as #82756.
    """
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]
    server._sessions["bool-trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "bool-trunc-sid",
                    "text": "new turn",
                    "truncate_before_user_ordinal": True,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4004
        assert server._sessions["bool-trunc-sid"]["history"] == history
    finally:
        server._sessions.pop("bool-trunc-sid", None)


def test_prompt_submit_refuses_confirm_truncate_without_target(monkeypatch):
    """confirm_truncate with no ordinal is leaked rewind state — fail fast.

    The desktop auto-attaches confirm_truncate whenever it builds truncation
    params (#82756); a bare flag on an ordinary submit means the client's
    composer state is corrupted. Refusing loudly surfaces the client bug
    instead of quietly ignoring the flag.
    """
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
    ]
    server._sessions["bare-confirm-sid"] = _session(history=list(history))
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "bare-confirm-sid",
                    "text": "new turn",
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4004
        assert server._sessions["bare-confirm-sid"]["history"] == history
    finally:
        server._sessions.pop("bare-confirm-sid", None)


def test_prompt_submit_refuses_unconfirmed_nonempty_truncation(monkeypatch):
    """An ordinal without confirm_truncate must not drop the session tail.

    #80763: a desktop client carried a leftover truncate_before_user_ordinal
    into an ORDINARY submit. The request was indistinguishable from a real
    rewind — in-range ordinal, non-empty result — so the empty-truncation guard
    never fired and replace_messages() DELETEd 244 durable rows (296 -> 52).
    Intent has to be stated: refuse on 4029 and leave memory and DB untouched.
    """
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "third"},
        {"role": "assistant", "content": "sure"},
    ]
    server._sessions["unconfirmed-trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    def _submit(**extra):
        return server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "unconfirmed-trunc-sid",
                    "text": "an ordinary typed message",
                    "truncate_before_user_ordinal": 2,
                    **extra,
                },
            }
        )

    try:
        resp = _submit()
        assert resp["error"]["code"] == 4029
        assert "confirm_truncate" in resp["error"]["message"]
        # Explicit falsey values must not satisfy the opt-in either.
        for falsey in (False, 0, "", "false", "no"):
            assert _submit(confirm_truncate=falsey)["error"]["code"] == 4029, falsey
        # confirm_empty_truncate is a different gate — it must not stand in for
        # rewind intent on a cut that leaves the transcript non-empty.
        assert _submit(confirm_empty_truncate=True)["error"]["code"] == 4029
        session = server._sessions["unconfirmed-trunc-sid"]
        assert session["history"] == history
        assert session["history_version"] == 0
        assert session["running"] is False
        assert replaced == []
    finally:
        server._sessions.pop("unconfirmed-trunc-sid", None)


def test_prompt_submit_truncates_by_message_id(monkeypatch):
    """#82756: truncate_before_message_id resolves target message and cuts history accurately."""
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"id": "msg-1", "role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"id": "msg-2", "role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]
    server._sessions["msg-id-trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: None
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: None
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "msg-id-trunc-sid",
                    "text": "new turn",
                    "truncate_before_message_id": "msg-2",
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result") is not None
        assert len(replaced) == 1
        assert replaced[0][1] == _written(history[:2])
    finally:
        server._sessions.pop("msg-id-trunc-sid", None)


def test_prompt_submit_truncation_falls_back_to_sid_when_session_key_null(monkeypatch):
    """#81904: a NULL session_key must not FK-fail the truncation persist.

    CLI-origin sessions resumed in the Desktop have no session_key; the
    truncation path used to call replace_messages(None, ...), whose reinsert
    violated the messages.session_id FK ("FOREIGN KEY constraint failed" →
    "Restore failed"). The persist must key off the session id instead —
    for CLI-origin rows the durable sessions.id IS the requested sid.
    """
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
    server._sessions["null-key-trunc-sid"] = _session(
        history=list(history), session_key=None
    )
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)
    # This invariant ends at durable truncation; no model turn is requested by
    # the fixture. Keep its asynchronous continuation inside this test's scope.
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "null-key-trunc-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 103,
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("result") is not None
        assert len(replaced) == 1
        # Keyed by the session id, never None (the FK-violating value).
        assert replaced[0][0] == "null-key-trunc-sid"
        assert replaced[0][1] == _written(history[:2])
    finally:
        # The prompt worker resolves server bindings when it runs. Reap it before
        # monkeypatch teardown or it can consume the next test's notification.
        session = server._sessions.get("null-key-trunc-sid")
        worker = session.get("_run_thread") if session else None
        if worker is not None:
            worker.join(timeout=5)
            assert not worker.is_alive()
        server._sessions.pop("null-key-trunc-sid", None)


def test_prompt_submit_refuses_ordinal_and_message_id_mismatch(monkeypatch):
    """#82756: A mismatch between truncate_before_user_ordinal and truncate_before_message_id must return 4030."""
    history = [
        {"id": "msg-1", "role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"id": "msg-2", "role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]
    server._sessions["mismatch-trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "mismatch-trunc-sid",
                    "text": "new turn",
                    "truncate_before_message_id": "msg-2",  # ordinal index 1
                    "truncate_before_user_ordinal": 0,      # mismatch (stale 0)
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4030
    finally:
        server._sessions.pop("mismatch-trunc-sid", None)


def test_prompt_submit_refuses_ordinal_only_when_history_has_row_ids(monkeypatch):
    """A durable session must not trust an ordinal without a row-id target."""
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
    server._sessions["ordinal-only-durable-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "ordinal-only-durable-sid",
                    "text": "retry",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )

        assert resp["error"]["code"] == 4004
        assert "truncate_before_row_id" in resp["error"]["message"]
        assert server._sessions["ordinal-only-durable-sid"]["history"] == history
        assert server._sessions["ordinal-only-durable-sid"]["running"] is False
        assert replaced == []
    finally:
        server._sessions.pop("ordinal-only-durable-sid", None)


def test_prompt_submit_refuses_ordinal_only_when_durable_history_is_unstamped(monkeypatch):
    """Durability comes from state.db, not optional stamps on the live copy."""
    replaced = []
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]

    class _FakeDB:
        def read_conversation(self, key, request):
            assert key == "session-key"
            assert request.include_row_ids is True
            return tuple(ConversationMessage.from_openai_message(dict(message, _row_id=100 + index))
                         for index, message in enumerate(history))

        def replace_transcript(self, key, messages, mode, **_kwargs):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    server._sessions["unstamped-durable-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "unstamped-durable-sid",
                    "text": "retry",
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )

        assert resp["error"]["code"] == 4004
        assert "truncate_before_row_id" in resp["error"]["message"]
        assert server._sessions["unstamped-durable-sid"]["history"] == history
        assert replaced == []
    finally:
        server._sessions.pop("unstamped-durable-sid", None)


def test_prompt_submit_truncates_by_row_id(monkeypatch):
    """#82959: prompt.submit with truncate_before_row_id must cut at the target row id."""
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
    server._sessions["row-id-trunc-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    started = []
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: started.append(k)
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "row-id-trunc-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 103,
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None
        assert len(sess["history"]) == 2
        assert sess["history"][-1]["content"] == "reply 1"
        assert len(replaced) == 1
        assert replaced[0][1] == _written(history[:2])
    finally:
        server._sessions.pop("row-id-trunc-sid", None)


def test_prompt_submit_truncates_by_string_row_id(monkeypatch):
    """#82959: String row IDs in history match correctly against integer truncate_before_row_id."""
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"_row_id": "101", "role": "user", "content": "first"},
        {"_row_id": "102", "role": "assistant", "content": "reply 1"},
        {"_row_id": "103", "role": "user", "content": "second"},
        {"_row_id": "104", "role": "assistant", "content": "reply 2"},
    ]
    sess = _session(history=list(history))
    server._sessions["str-row-id-trunc-sid"] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "str-row-id-trunc-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 103,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None
        assert len(sess["history"]) == 2
    finally:
        server._sessions.pop("str-row-id-trunc-sid", None)


def test_prompt_submit_refuses_ordinal_and_row_id_mismatch(monkeypatch):
    """#82959: A mismatch between truncate_before_user_ordinal and truncate_before_row_id must return 4030."""
    history = [
        {"_row_id": 201, "role": "user", "content": "first"},
        {"_row_id": 202, "role": "assistant", "content": "reply 1"},
        {"_row_id": 203, "role": "user", "content": "second"},
        {"_row_id": 204, "role": "assistant", "content": "reply 2"},
    ]
    server._sessions["row-mismatch-sid"] = _session(history=list(history))
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "row-mismatch-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 203,  # user turn ordinal 1
                    "truncate_before_user_ordinal": 0,  # mismatch (stale 0)
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4030
    finally:
        server._sessions.pop("row-mismatch-sid", None)


def test_prompt_submit_refuses_boolean_row_id(monkeypatch):
    """Boolean truncate_before_row_id must return 4004."""
    history = [
        {"_row_id": 301, "role": "user", "content": "first"},
        {"_row_id": 302, "role": "assistant", "content": "reply 1"},
    ]
    server._sessions["bool-row-sid"] = _session(history=list(history))
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "bool-row-sid",
                    "text": "new turn",
                    "truncate_before_row_id": True,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4004
    finally:
        server._sessions.pop("bool-row-sid", None)


def test_prompt_submit_row_id_not_found(monkeypatch):
    """Unknown truncate_before_row_id must return 4018."""
    history = [
        {"_row_id": 401, "role": "user", "content": "first"},
    ]
    server._sessions["missing-row-sid"] = _session(history=list(history))
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "missing-row-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 999,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
    finally:
        server._sessions.pop("missing-row-sid", None)


def test_prompt_submit_resolves_row_id_absorbed_into_marker_merge(monkeypatch):
    """#94486: after a mid-session model switch, the marker is persisted as
    role=user (#48338) and the next real user row merges into it under
    repair. The merged row must stay addressable (plain row's _row_id kept,
    display classification dropped) so prompt.submit with
    truncate_before_row_id resolves instead of failing closed with the
    user's input silently dropped.
    """
    import copy

    from session_rules.turns import repair_message_sequence

    verbatim = [
        {"_row_id": 12131, "role": "user", "content": "first"},
        {"_row_id": 12133, "role": "assistant", "content": "reply 1"},
        {
            "_row_id": 12134,
            "role": "user",
            "display_kind": "model_switch",
            "content": "[System: The active model for this chat has changed to ds4.]",
        },
        {"_row_id": 12135, "role": "user", "content": "the dropped prompt"},
    ]
    repaired = copy.deepcopy(verbatim)
    assert repair_message_sequence(None, repaired) == 1
    # The merged pair survives as ONE addressable user row carrying the
    # plain row's durable id — this is the property the gateway relies on.
    assert len(repaired) == 3
    assert repaired[2]["_row_id"] == 12135
    assert not repaired[2].get("display_kind")

    replaced = []

    class _FakeDB:
        def read_conversation(self, key, request):
            assert key == "session-key"
            assert request.include_row_ids is True
            return tuple(ConversationMessage.from_openai_message(m)
                         for m in copy.deepcopy(repaired if request.repair_alternation else verbatim))

        def replace_transcript(self, key, messages, mode, **_kwargs):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    import contextlib

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield _FakeDB()

    # Live history as a RUNNING session holds it after a turn rewrite: the
    # repaired, merged shape with row-id stamps still attached (the live
    # dicts carry them), so the in-memory lookup resolves directly.
    live = copy.deepcopy(repaired)
    assert live[2]["_row_id"] == 12135
    server._sessions["merged-marker-sid"] = _session(history=list(live))
    monkeypatch.setattr(server, "_session_db", _fake_session_db)
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "merged-marker-sid",
                    "text": "new turn",
                    "truncate_before_row_id": 12135,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None, resp.get("error")
        # The cut lands before the merged marker+prompt pair: everything the
        # pair would have buried is kept, the pair itself is replaced by the
        # freshly submitted turn. (Rows carry _row_id stamps because the
        # durable fallback healed the live list's missing stamps first.)
        assert len(replaced) == 1
        assert replaced[0][0] == "session-key"
        assert replaced[0][1] == _written([
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "reply 1"},
        ])
        assert [m.get("_row_id") for m in server._sessions["merged-marker-sid"]["history"]] == [12131, 12133]
    finally:
        server._sessions.pop("merged-marker-sid", None)


def test_prompt_submit_resolves_row_id_swallowed_by_marker_merge(monkeypatch):
    """#94486 (live-session shape): model-switch markers persist as role=user
    (#48338), so the just-sent prompt forms a user;user run that
    repair_message_sequence merges into the FIRST row — the target's _row_id
    vanishes from the repaired view and truncate_before_row_id fails closed
    (4018) even though the row is physically present. Identity resolution must
    read the un-repaired durable transcript, the same discipline the rebind
    path already applies ('repair can merge a physical user;user pair while
    preserving only the first row id').
    """
    import contextlib
    import copy

    from session_rules.turns import repair_message_sequence

    verbatim = [
        {"_row_id": 201, "role": "user", "content": "first"},
        {"_row_id": 202, "role": "assistant", "content": "reply 1"},
        {
            "_row_id": 203,
            "role": "user",
            "display_kind": "model_switch",
            "content": "[System: The active model for this chat has changed to ds4.]",
        },
        {
            "_row_id": 204,
            "role": "user",
            "display_kind": "model_switch",
            "content": "[System: The active model for this chat has changed to kk3.]",
        },
        {"_row_id": 205, "role": "user", "content": "the interrupted prompt"},
    ]
    repaired = copy.deepcopy(verbatim)
    assert repair_message_sequence(None, repaired) == 2  # 3-row run, two merges
    # On main the merge buries the plain row's id inside the marker.
    assert len(repaired) == 3

    replaced = []
    fake_db = _mk_merge_fake_db(verbatim, repaired, replaced)

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield fake_db

    # Live history as a running session holds it after a turn rewrite: every
    # physical row present, row-id stamps lost (provider-format rewrite), so
    # resolution must go through the durable fallback.
    live = [
        {k: v for k, v in message.items() if k != "_row_id"} for message in verbatim
    ]
    server._sessions["marker-merge-sid"] = _session(history=list(live))
    monkeypatch.setattr(server, "_session_db", _fake_session_db)
    monkeypatch.setattr(server, "_get_db", lambda: fake_db)
    _route_store(monkeypatch, messages=fake_db)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "marker-merge-sid",
                    "text": "edited prompt",
                    "truncate_before_row_id": 205,
                    "confirm_truncate": True,
                },
            }
        )
        assert isinstance(resp, dict)
        err = resp.get("error")
        assert err is None, err
        # The cut lands before row 205: the markers and everything earlier
        # survive (durable rows healed their stamps onto the live list).
        assert len(replaced) == 1
        assert replaced[0][0] == "session-key"
        assert [m.content for m in replaced[0][1]] == [
            "first",
            "reply 1",
            verbatim[2]["content"],
            verbatim[3]["content"],
        ]
        assert len(server._sessions["marker-merge-sid"]["history"]) == 4
    finally:
        server._sessions.pop("marker-merge-sid", None)


def test_prompt_submit_resolves_row_id_swallowed_by_plain_user_merge(monkeypatch):
    """Same swallowed-id class with NO display marker: an interrupted turn
    persists no assistant row, the user's resend lands as a second consecutive
    plain user row, and repair merges it into the earlier one — the resend's
    row id is unresolvable on every later rewind/edit. Repair-side address
    preservation keyed on display_kind cannot reach this shape; reading the
    un-repaired transcript for identity can.
    """
    import contextlib
    import copy

    from session_rules.turns import repair_message_sequence

    verbatim = [
        {"_row_id": 301, "role": "user", "content": "first"},
        {"_row_id": 302, "role": "assistant", "content": "reply 1"},
        {"_row_id": 303, "role": "user", "content": "prompt whose turn was cut off"},
        {"_row_id": 304, "role": "user", "content": "the resent prompt"},
    ]
    repaired = copy.deepcopy(verbatim)
    assert repair_message_sequence(None, repaired) == 1
    assert len(repaired) == 3
    assert repaired[2]["_row_id"] == 303  # merge keeps only the FIRST row id

    replaced = []
    fake_db = _mk_merge_fake_db(verbatim, repaired, replaced)

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield fake_db

    # Production cold resume materializes the live history from the DB with
    # repair_alternation=True (server._load_resume_transcript), stamps kept:
    # rows 303/304 collapse into ONE live carrier at 303, so 304 has no live
    # user ordinal. The un-repaired DB read finds 304 as physical ordinal 2,
    # but the live list only has user ordinals 0/1 — resolution must map the
    # DB row onto the repaired live carrier instead of trusting the same
    # ordinal against a list that cannot have it.
    live = copy.deepcopy(repaired)
    assert live[2]["_row_id"] == 303
    server._sessions["plain-merge-sid"] = _session(history=list(live))
    monkeypatch.setattr(server, "_session_db", _fake_session_db)
    monkeypatch.setattr(server, "_get_db", lambda: fake_db)
    _route_store(monkeypatch, messages=fake_db)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "plain-merge-sid",
                    "text": "edited resend",
                    "truncate_before_row_id": 304,
                    "confirm_truncate": True,
                },
            }
        )
        assert isinstance(resp, dict)
        err = resp.get("error")
        assert err is None, err
        assert len(replaced) == 1
        # The cut retains 303: deriving it from the physical durable prefix
        # keeps the inner row boundary instead of collapsing the pair.
        assert [m.content for m in replaced[0][1]] == [
            "first",
            "reply 1",
            "prompt whose turn was cut off",
        ]
        assert len(server._sessions["plain-merge-sid"]["history"]) == 3
    finally:
        server._sessions.pop("plain-merge-sid", None)


def test_prompt_submit_row_id_ignores_platform_id_fallback(monkeypatch):
    """truncate_before_row_id must not match string platform IDs."""
    history = [
        {"id": "999", "role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
    ]
    server._sessions["string-id-sid"] = _session(history=list(history))
    try:
        resp = server.handle_request({
            "id": "1",
            "method": "prompt.submit",
            "params": {
                "session_id": "string-id-sid",
                "text": "new turn",
                "truncate_before_row_id": 999,
                "confirm_truncate": True,
            }
        })
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
    finally:
        server._sessions.pop("string-id-sid", None)


def test_prompt_submit_refuses_empty_truncation_without_confirm(monkeypatch):
    """A confirmed rewind still must not wipe a non-empty transcript by accident.

    Ordinal 0 cuts at the first user message (history[:0] == []) and
    replace_messages() would DELETE every durable row. Even a submit that
    declares rewind intent needs the second opt-in for that edge.
    """
    replaced = []

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

    history = [
        {"_row_id": 101, "role": "user", "content": "first"},
        {"_row_id": 102, "role": "assistant", "content": "ok"},
        {"_row_id": 103, "role": "user", "content": "second"},
        {"_row_id": 104, "role": "assistant", "content": "done"},
    ]
    server._sessions["empty-trunc-sid"] = _session(history=list(history))
    monkeypatch.setattr(server, "_get_db", lambda: _FakeDB())
    _route_store(monkeypatch, messages=_FakeDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        # Missing confirm → refuse.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": "empty-trunc-sid",
                    "text": "fresh typed message",
                    "truncate_before_row_id": 101,
                    "truncate_before_user_ordinal": 0,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp["error"]["code"] == 4028
        assert "confirm_empty_truncate" in resp["error"]["message"]
        # Explicit falsey values must not satisfy the opt-in either.
        for falsey in (False, 0, "", "false", "no"):
            resp = server.handle_request(
                {
                    "id": "1",
                    "method": "prompt.submit",
                    "params": {
                        "session_id": "empty-trunc-sid",
                        "text": "fresh typed message",
                        "truncate_before_row_id": 101,
                        "truncate_before_user_ordinal": 0,
                        "confirm_truncate": True,
                        "confirm_empty_truncate": falsey,
                    },
                }
            )
            assert resp["error"]["code"] == 4028, falsey
        assert server._sessions["empty-trunc-sid"]["history"] == history
        assert server._sessions["empty-trunc-sid"]["running"] is False
        assert server._sessions["empty-trunc-sid"]["history_version"] == 0
        assert replaced == []
    finally:
        server._sessions.pop("empty-trunc-sid", None)
