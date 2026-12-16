"""row-id resolution against a real SessionDB, consecutive rewinds, rebind-map and confirm guards."""
import pytest
from persistence.conversation.messages import (
    ConversationMessage, ConversationRequest, ReplaceMode, ReplaceResult, ResumeConversations, TranscriptView,
)
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server

from ._helpers import (
    _insert_rows,
    _join_turn_thread,
    _route_store,
    _session,
)


def test_prompt_submit_row_id_real_sessiondb_resolve_without_memory_stamps(
    monkeypatch, tmp_path
):
    """#82959 production path: real store insert → live history without
    _row_id (turn rewrite) → truncate_before_row_id cuts durable + memory.

    No hand-seeded ids and no MagicMock state manager — the contract that
    #82766 review said unit fixtures must exercise.
    """
    db = storage_handle(tmp_path / "rowid-trunc")
    session_key = "real-db-row-trunc"
    seed_session(db, session_key, "cli")
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
        {"role": "user", "content": "third"},
        {"role": "assistant", "content": "reply 3"},
    ]
    _insert_rows(db, session_key, msgs)
    row_ids = [m["_row_id"] for m in msgs]
    assert all(isinstance(r, int) and r > 0 for r in row_ids)

    # After turn completion gateway rewrites history as provider-format dicts
    # without _row_id — production-shaped live memory.
    live_history = [{"role": m["role"], "content": m["content"]} for m in msgs]
    assert all("_row_id" not in m for m in live_history)

    sess = _session(history=list(live_history), session_key=session_key)
    sid = "real-db-row-trunc-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        # Cut before second user turn (row_ids[2]) — leave first exchange only.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "rewound second",
                    "truncate_before_row_id": row_ids[2],
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                    "confirm_deep_truncate": True,
                },
            }
        )
        assert resp.get("error") is None, resp
        assert len(sess["history"]) == 2
        assert sess["history"][0]["content"] == "first"
        assert sess["history"][1]["content"] == "reply 1"
        # Durable active transcript matches the cut plus the prompt just sent, which is durable at
        # submit (#111868) — before the turn runs (archive_dropped keeps inactive rows;
        # the conversation read returns active only).
        active = conversation(db, session_key)
        assert [m["content"] for m in active] == ["first", "reply 1", "rewound second"]
        # Heal stamps for subsequent rewinds when memory lined up with DB.
        assert sess["history"][0].get("_row_id") is not None
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_row_id_real_sessiondb_unknown_refuses_despite_ordinal(
    monkeypatch, tmp_path
):
    """#82959 fail-closed: unknown row_id + valid ordinal must not truncate
    the real store (the mass-delete class when durable id cannot resolve).
    """
    db = storage_handle(tmp_path / "rowid-refuse")
    session_key = "real-db-row-refuse"
    seed_session(db, session_key, "cli")
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]
    _insert_rows(db, session_key, msgs)

    live_history = [{"role": m["role"], "content": m["content"]} for m in msgs]
    sess = _session(history=list(live_history), session_key=session_key)
    sid = "real-db-row-refuse-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    n_before = len(conversation(db, session_key))
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "stale durable id",
                    "truncate_before_row_id": 999_999_999,
                    "truncate_before_user_ordinal": 0,
                    "confirm_truncate": True,
                    "confirm_empty_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
        assert len(sess["history"]) == 4
        assert len(conversation(db, session_key)) == n_before
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_row_id_misaligned_memory_refuses_content_swap(
    monkeypatch, tmp_path
):
    """#82959 heal-path guard: equal-length but content-misaligned live memory
    must refuse (4018), not zip-stamp durable ids positionally and cut the
    wrong turn. Probe 4a from the PR #83202 review.
    """
    db = storage_handle(tmp_path / "rowid-misalign-content")
    session_key = "real-db-row-misalign-content"
    seed_session(db, session_key, "cli")
    msgs = [
        {"role": "user", "content": "A"},
        {"role": "assistant", "content": "ra"},
        {"role": "user", "content": "B"},
        {"role": "assistant", "content": "rb"},
    ]
    _insert_rows(db, session_key, msgs)
    rid_b = msgs[2]["_row_id"]
    original_row_ids = [message["_row_id"] for message in msgs]

    # Same length + same role pattern, but content positions swapped: a
    # positional stamp would mark live "B" with durable A's row id and the
    # cut would keep the very turn the user rewound past.
    live_history = [
        {"role": "user", "content": "B"},
        {"role": "assistant", "content": "rb"},
        {"role": "user", "content": "A"},
        {"role": "assistant", "content": "ra"},
    ]
    sess = _session(history=list(live_history), session_key=session_key)
    sid = "misalign-content-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    n_before = len(conversation(db, session_key))
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "rewind B",
                    "truncate_before_row_id": rid_b,
                    "rebind_survivor_row_ids": [*original_row_ids, 999_999],
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
        # Fail-closed: nothing stamped onto the misaligned dicts, nothing cut.
        assert all("_row_id" not in m for m in sess["history"])
        assert len(sess["history"]) == 4
        assert len(conversation(db, session_key)) == n_before
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_row_id_misaligned_memory_role_shift_targets_real_turn(
    monkeypatch, tmp_path
):
    """#82959 heal-path guard: equal-length but role-misaligned live memory
    must not be positionally stamped. The content-verified DB fallback still
    resolves the REAL target turn in live order — the cut drops exactly the
    addressed user turn, never a positionally mis-aimed one. Probe 4b from
    the PR #83202 review.
    """
    db = storage_handle(tmp_path / "rowid-misalign-role")
    session_key = "real-db-row-misalign-role"
    seed_session(db, session_key, "cli")
    msgs = [
        {"role": "user", "content": "A"},
        {"role": "assistant", "content": "ra"},
        {"role": "user", "content": "B"},
        {"role": "assistant", "content": "rb"},
    ]
    _insert_rows(db, session_key, msgs)
    rid_b = msgs[2]["_row_id"]
    original_row_ids = [message["_row_id"] for message in msgs]

    live_history = [
        {"role": "user", "content": "A"},
        {"role": "assistant", "content": "ra"},
        {"role": "assistant", "content": "rb"},
        {"role": "user", "content": "B"},
    ]
    sess = _session(history=list(live_history), session_key=session_key)
    sid = "misalign-role-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "rewind B",
                    "truncate_before_row_id": rid_b,
                    "rebind_survivor_row_ids": [*original_row_ids, 999_999],
                    "confirm_truncate": True,
                },
            }
        )
        assert resp.get("error") is None, resp
        # The addressed turn ("B") is dropped exactly; earlier live turns
        # survive untouched. Before the guard, a positional zip-stamp put a
        # user-row id on an assistant dict and the pre-guard fallback cut at
        # a mis-aimed index. (Fresh _row_id stamps on survivors are expected —
        # replace_messages re-inserts and re-stamps the surviving dicts.)
        survivors = [(m["role"], m["content"]) for m in sess["history"]]
        assert survivors == [
            ("user", "A"),
            ("assistant", "ra"),
            ("assistant", "rb"),
        ]
        # The live list was too misaligned to bind old survivors to their new
        # physical rows safely. All requested IDs known to the pre-write active
        # transcript are therefore cleared; an unrelated archived/ancestor ID
        # remains absent from the bounded map and keeps its identity.
        assert resp["result"]["survivor_row_id_map"] == {
            str(row_id): None for row_id in original_row_ids
        }
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_row_id_db_fallback_ordinal_mapping_verifies_content(
    monkeypatch,
):
    """#82959 db-fallback guard: when live/durable lengths differ, mapping the
    durable user-ordinal onto live indices must verify the mapped turn shows
    the durable target's content — a repaired user;user merge shifts ordinals
    and would otherwise cut an extra turn silently.
    """
    replaced = []

    # Durable transcript (repaired): the merge collapsed two user turns, so
    # durable user-ordinal 1 ("second") maps onto a DIFFERENT live user turn.
    durable_history = [
        {"_row_id": 601, "role": "user", "content": "first\nfollow-up"},
        {"_row_id": 603, "role": "assistant", "content": "reply 1"},
        {"_row_id": 604, "role": "user", "content": "second"},
        {"_row_id": 605, "role": "assistant", "content": "reply 2"},
    ]
    # Live memory (unrepaired, longer): user ordinal 1 here is "follow-up",
    # NOT "second".
    live_history = [
        {"role": "user", "content": "first"},
        {"role": "user", "content": "follow-up"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
    ]

    class _FakeDB:
        def replace_transcript(self, key, messages, mode, reject_active_turn_lease=False):
            replaced.append((key, list(messages)))
            return ReplaceResult(rows=())

        def read_conversation(self, key, request):
            return tuple(ConversationMessage.from_openai_message(dict(m)) for m in durable_history)

    sess = _session(history=list(live_history), session_key="db-fallback-verify-key")
    sid = "db-fallback-verify-sid"
    server._sessions[sid] = sess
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
                    "session_id": sid,
                    "text": "rewind to second",
                    "truncate_before_row_id": 604,
                    "confirm_truncate": True,
                },
            }
        )
        # Mapped live turn ("follow-up") does not match durable target
        # ("second") — refuse instead of cutting the wrong turn.
        assert resp.get("error") is not None
        assert resp["error"]["code"] == 4018
        assert replaced == []
        assert len(sess["history"]) == 5
    finally:
        server._sessions.pop(sid, None)


@pytest.mark.parametrize("turn_isolation", [False, True])
def test_prompt_submit_consecutive_rewinds_with_returned_survivor_row_ids(
    monkeypatch, tmp_path, turn_isolation
):
    """#83202 review (consecutive-rewind staleness): replace_messages re-inserts
    the surviving prefix as NEW rows, so the pre-rewind client row ids die on
    the first rewind. The submit response must return the fresh survivor ids,
    and a second rewind using them must succeed where the stale id fail-closes.
    """
    db = storage_handle(tmp_path / "rowid-consec")
    session_key = "real-db-consec-rewind"
    seed_session(db, session_key, "cli")
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply 2"},
        {"role": "user", "content": "third"},
        {"role": "assistant", "content": "reply 3"},
    ]
    _insert_rows(db, session_key, msgs)
    original_row_ids = [m["_row_id"] for m in msgs]

    sess = _session(history=[dict(m) for m in msgs], session_key=session_key)
    sid = "real-db-consec-rewind-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(
        server,
        "_load_cfg",
        lambda: {"dashboard": {"turn_isolation": turn_isolation}},
    )
    monkeypatch.setattr(
        server,
        "_submit_prompt_to_compute_host",
        lambda *_args, **_kwargs: server._ok("host", {"status": "streaming"}),
    )
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        # Rewind 1: cut before "third" (last user turn). Survivors: turns
        # "first" + "second" (+ assistant replies) keep their rows (#82956).
        resp1 = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "rewound third",
                    "truncate_before_row_id": original_row_ids[4],
                    "truncate_before_user_ordinal": 2,
                    "rebind_survivor_row_ids": [*original_row_ids, 999_999],
                    "confirm_truncate": True,
                },
            }
        )
        assert resp1.get("error") is None, resp1
        assert "survivor_user_row_ids" not in resp1["result"]
        row_id_map = resp1["result"].get("survivor_row_id_map")
        assert isinstance(row_id_map, dict)
        survivors = [
            row_id_map[str(original_row_ids[0])],
            row_id_map[str(original_row_ids[2])],
        ]
        # Only the dropped suffix is archived: the kept rows keep their ids and
        # the map says so; the two cut turns map to None.
        assert survivors == [original_row_ids[0], original_row_ids[2]]
        assert row_id_map == {
            **{str(rid): rid for rid in original_row_ids[:4]},
            str(original_row_ids[4]): None,
            str(original_row_ids[5]): None,
        }
        assert "999999" not in row_id_map
        # Wait for rewind 1's real turn thread to end (it clears ``running`` itself)
        # instead of forcing the flag: a still-live turn 1 overlapping rewind 2 is a
        # state production's ``running`` gate never allows, and its
        # _adopt_out_of_band_turns then read rewind 2's user row as a foreign turn.
        _join_turn_thread(sess)
        assert sess["running"] is False

        # Rewind 2: the id the client cached BEFORE rewind 1 is still the live row
        # (no 4018 refusal, no rebind dance) — the user-facing point of #82956.
        resp2 = server.handle_request(
            {
                "id": "2",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "rewound second (same id)",
                    "truncate_before_row_id": original_row_ids[2],
                    "truncate_before_user_ordinal": 1,
                    "confirm_truncate": True,
                },
            }
        )
        assert resp2.get("error") is None, resp2
        _join_turn_thread(sess)
        assert len(sess["history"]) == 2
        assert sess["history"][0]["content"] == "first"
        active = conversation(db, session_key)
        # The cut, plus the prompt just sent (durable at submit, #111868).
        assert [m["content"] for m in active] == ["first", "reply 1", "rewound second (same id)"]
        # And the second response rebinds again: one surviving user turn.
        survivors2 = resp2["result"].get("survivor_user_row_ids")
        assert isinstance(survivors2, list) and len(survivors2) == 1
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_rebind_map_clears_active_row_hidden_by_sequence_repair(
    monkeypatch, tmp_path
):
    """The bounded map classifies physical active IDs before user;user repair."""
    db = storage_handle(tmp_path / "rowid-repaired-wedge")
    session_key = "real-db-rowid-repaired-wedge"
    seed_session(db, session_key, "cli")
    physical = [
        {"role": "user", "content": "first fragment"},
        {"role": "user", "content": "second fragment"},
        {"role": "assistant", "content": "combined reply"},
        {"role": "user", "content": "target"},
        {"role": "assistant", "content": "target reply"},
    ]
    _insert_rows(db, session_key, physical)
    physical_ids = [message["_row_id"] for message in physical]
    repaired = conversation(
        db, session_key, ConversationRequest(repair_alternation=True, include_row_ids=True)
    )
    # Provider repair merges the wedge and necessarily drops the second
    # physical user's row identity from the replay view.
    assert physical_ids[1] not in {
        server._message_row_id(message) for message in repaired
    }

    sess = _session(
        history=[dict(message) for message in repaired], session_key=session_key
    )
    sid = "rowid-repaired-wedge-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(server, "_start_inflight_turn", lambda *a, **k: None)

    try:
        response = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "retry target",
                    "truncate_before_row_id": physical_ids[3],
                    "rebind_survivor_row_ids": [*physical_ids, 999_999],
                    "confirm_truncate": True,
                },
            }
        )
        assert response.get("error") is None, response
        row_id_map = response["result"]["survivor_row_id_map"]
        assert row_id_map[str(physical_ids[1])] is None
        assert "999999" not in row_id_map
    finally:
        server._sessions.pop(sid, None)


def test_prompt_submit_unconfirmed_truncation_refuses_before_target_resolution(
    monkeypatch,
):
    """Consent (4029) is checked BEFORE target resolution: an unconfirmed
    submit carrying truncation params must not pay the durable-transcript
    read or heal-stamp live history (simplify review on #83785), and an
    out-of-range unconfirmed ordinal refuses 4029, not 4018 — the baseline
    precedence before the row-id feature.
    """
    db_reads = []

    class _SpyDB:
        def get_messages_as_conversation(self, *a, **k):
            db_reads.append(1)
            return []

        def replace_messages(self, *a, **k):
            pytest.fail("must not write")

    hist = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "r1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "r2"},
    ]
    sess = _session(history=list(hist), session_key="consent-precedence-key")
    sid = "consent-precedence-sid"
    server._sessions[sid] = sess
    monkeypatch.setattr(server, "_get_db", lambda: _SpyDB())
    monkeypatch.setattr(
        server, "_start_agent_build", lambda *a, **k: pytest.fail("must not start a turn")
    )
    monkeypatch.setattr(
        server, "_start_inflight_turn", lambda *a, **k: pytest.fail("must not start a turn")
    )

    try:
        # Unconfirmed row_id: 4029, no DB read, no heal stamps on history.
        resp = server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": sid, "text": "x", "truncate_before_row_id": 3},
            }
        )
        assert (resp.get("error") or {}).get("code") == 4029, resp
        assert db_reads == []
        assert all("_row_id" not in m for m in sess["history"])

        # Malformed param still beats consent: bool row_id is 4004.
        resp = server.handle_request(
            {
                "id": "2",
                "method": "prompt.submit",
                "params": {"session_id": sid, "text": "x", "truncate_before_row_id": True},
            }
        )
        assert (resp.get("error") or {}).get("code") == 4004, resp

        # Unconfirmed out-of-range ordinal: 4029 (consent), not 4018 (range).
        resp = server.handle_request(
            {
                "id": "3",
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "text": "x",
                    "truncate_before_user_ordinal": 99,
                },
            }
        )
        assert (resp.get("error") or {}).get("code") == 4029, resp
        assert len(sess["history"]) == 4
    finally:
        server._sessions.pop(sid, None)
