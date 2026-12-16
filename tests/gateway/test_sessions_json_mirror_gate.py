"""The sessions.json mirror is only re-written when its bytes would actually change.

The production routing index is ~12k rows / ~15.6 MB of JSON. Before t_e3f92064
(upstream #167938 rec 2) EVERY whole-index save rebuilt and fsynced the legacy
sessions.json mirror — even a save that changed nothing at all. These tests pin
the card's acceptance legs:

* a no-op whole-index save leaves the mirror file's mtime and bytes untouched;
* a save that changes one entry leaves the mirror byte-correct (content, not
  "was written");
* when the state.db write fails, the mirror IS rewritten in full (fallback leg
  unchanged) and carries the change — and if the mirror write then fails too,
  the save still raises.
"""
import json

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_persistence import _SESSIONS_JSON_README


def _source(tag):
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id=f"mirror-gate-{tag}",
        chat_name="Mirror Gate",
        chat_type="dm",
        user_id=f"user-{tag}",
    )


def _mirror_doc(tmp_path):
    return json.loads((tmp_path / "sessions.json").read_text(encoding="utf-8-sig"))


def _expected_doc(store):
    """The exact document a whole-index save must leave in the mirror right now."""
    with store._lock:
        return {"_README": _SESSIONS_JSON_README,
                **{key: entry.to_dict() for key, entry in store._entries.items()}}


def _count_mirror_writes(monkeypatch):
    """Wrap the module's atomic_json_write; returns the counter to read afterwards."""
    import gateway.session_persistence as sp

    calls = {"n": 0}
    real = sp.atomic_json_write

    def _counting(path, data, **kwargs):
        calls["n"] += 1
        return real(path, data, **kwargs)

    monkeypatch.setattr(sp, "atomic_json_write", _counting)
    return calls


def _break_state_db(monkeypatch, store):
    """Make the state.db whole-index write fail, as a locked/corrupt store would."""
    def _boom(*args, **kwargs):
        raise RuntimeError("state.db routing write failed (test)")

    monkeypatch.setattr(store._routing_persistence.routing, "replace_routing_entries", _boom)


def _open_store(tmp_path):
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    # Premise: the store really resolves a state.db handle — the skip leg only
    # applies when the primary write succeeded, and a None handle here would make
    # every leg below vacuously the fallback leg.
    assert store._routing_persistence is not None
    return store


def test_noop_whole_index_save_leaves_mirror_untouched(tmp_path, monkeypatch):
    """A save that changes nothing must not rebuild+fsync the multi-MB mirror."""
    writes = _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        store.get_or_create_session(_source("a"))
        store.get_or_create_session(_source("b"))
        store._save_entries()  # non-vacuity arm: this whole-index save DID write the mirror
        assert writes["n"] >= 1
        mirror = tmp_path / "sessions.json"
        before = (mirror.stat().st_mtime_ns, mirror.read_bytes())
        writes["n"] = 0

        store._save_entries()  # identical content: the mirror must not be touched again
        assert writes["n"] == 0, "no-op whole-index save re-wrote the mirror"
        after = (mirror.stat().st_mtime_ns, mirror.read_bytes())
        assert after == before
    finally:
        store.close_all_db_handles()


def test_single_entry_change_lands_byte_correct_in_mirror(tmp_path, monkeypatch):
    """After a one-entry change the mirror's WHOLE document equals the live index."""
    _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        entry = store.get_or_create_session(_source("c"))
        store._save_entries()
        assert _mirror_doc(tmp_path) == _expected_doc(store)

        entry.suspended = True  # the one changed entry
        store._save_entries()
        assert _mirror_doc(tmp_path) == _expected_doc(store)
        assert _mirror_doc(tmp_path)[entry.session_key]["suspended"] is True
    finally:
        store.close_all_db_handles()


def test_fast_path_value_converges_into_mirror_on_next_full_save(tmp_path, monkeypatch):
    """The per-entry fast path leaves the mirror behind; the next whole-index save
    (whose state.db diff is empty for that row) must STILL converge the mirror —
    the skip decision is mirror-content-based, never DB-diff-based."""
    _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        entry = store.get_or_create_session(_source("d"))
        store._save_entries()
        pin = {"version": 1, "context_key": "ctx", "context_prompt": "exact bytes",
               "redact_pii": False, "channel_prompt": None, "parent_chat_id": None}
        assert store.set_prompt_pin(entry.session_key, pin, expected_session_id=entry.session_id)
        store._save_entries()  # DB already has the pin (fast upsert); the mirror did not
        assert _mirror_doc(tmp_path) == _expected_doc(store)
        assert _mirror_doc(tmp_path)[entry.session_key]["prompt_pin"] == pin
    finally:
        store.close_all_db_handles()


def test_mirror_deleted_externally_is_recreated_by_next_save(tmp_path, monkeypatch):
    """Digest match without the file must NOT skip: an external delete is undone."""
    _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        store.get_or_create_session(_source("e"))
        store._save_entries()
        (tmp_path / "sessions.json").unlink()
        store._save_entries()  # identical content, file gone -> full rewrite
        assert _mirror_doc(tmp_path) == _expected_doc(store)
    finally:
        store.close_all_db_handles()


def test_state_db_failure_still_writes_mirror_in_full(tmp_path, monkeypatch):
    """Fallback leg unchanged: with state.db failing, EVERY whole-index save rewrites
    the mirror in full — a matching digest must not skip it (the mirror is the only
    durable copy then) — and the rewrite carries the change."""
    writes = _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        entry = store.get_or_create_session(_source("f"))
        store._save_entries()
        assert _mirror_doc(tmp_path) == _expected_doc(store)

        _break_state_db(monkeypatch, store)
        entry.suspended = True
        store._save_entries()  # state.db write failed; mirror write must NOT raise
        doc = _mirror_doc(tmp_path)
        assert doc[entry.session_key]["suspended"] is True

        # And a no-op save on a broken state.db still rewrites: db_saved False forces
        # the full mirror write no matter what the digest says.
        writes["n"] = 0
        store._save_entries()
        assert writes["n"] == 1
    finally:
        store.close_all_db_handles()


def test_state_db_and_mirror_failure_still_raises(tmp_path, monkeypatch):
    """When BOTH durable copies fail the save must raise — the mirror is the last
    copy then and its failure may never be swallowed (the existing contract)."""
    import gateway.session_persistence as sp

    store = _open_store(tmp_path)
    try:
        store.get_or_create_session(_source("g"))
        store._save_entries()

        _break_state_db(monkeypatch, store)

        def _fail_write(*args, **kwargs):
            raise OSError("disk gone (test)")

        monkeypatch.setattr(sp, "atomic_json_write", _fail_write)
        with pytest.raises(OSError, match="disk gone"):
            store._save_entries()
    finally:
        store.close_all_db_handles()


def test_mirror_writes_resume_after_a_changed_skip_cycle(tmp_path, monkeypatch):
    """Convergence across alternating no-op / changed saves over many generations:
    the mirror always ends byte-correct and no-op generations add no writes."""
    writes = _count_mirror_writes(monkeypatch)
    store = _open_store(tmp_path)
    try:
        entry = store.get_or_create_session(_source("h"))
        store._save_entries()
        base_writes = writes["n"]
        for i in range(5):
            store._save_entries()  # no-op generations
            store._save_entries()  # no-op generations
            entry.total_tokens = i + 1  # one changed persisted field per round
            store._save_entries()
            assert _mirror_doc(tmp_path) == _expected_doc(store)
        # Exactly one write per round (the changed one); the no-ops cost nothing.
        assert writes["n"] - base_writes == 5
    finally:
        store.close_all_db_handles()
