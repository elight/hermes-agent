"""Registry: shared flock-guarded JSON store for REQUESTS-channel requests."""
import json

import pytest

from plugins.approvals.matrix_requests import registry


@pytest.fixture(autouse=True)
def hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("REQUESTS_EVAN_MXID", raising=False)
    return tmp_path


def _make(**kw):
    base = dict(kind="clarify", question="which host?", owner_profile="tester")
    base.update(kw)
    return registry.create(**base)


def test_create_defaults():
    entry = _make(card_id="t_x", pattern_keys=("git.push",))
    assert entry["request_id"].startswith("req-")
    assert entry["state"] == "open"
    assert entry["owner_profile"] == "tester"
    assert entry["replies"] == [] and entry["receipts"] == []
    assert list(entry["pattern_keys"]) == ["git.push"]
    assert registry.get(entry["request_id"])["question"] == "which host?"


def test_get_unknown_is_none_and_update_returns_none():
    assert registry.get("req-nope") is None
    assert registry.update("req-nope", lambda e: e.update(state="done")) is None


def test_record_event_handled_first_claim_only():
    entry = _make()
    rid = entry["request_id"]
    assert registry.record_event_handled(rid, "$ev1") is True
    assert registry.record_event_handled(rid, "$ev1") is False
    assert registry.record_event_handled(rid, "$ev2") is True
    # Empty event ids are never a claim.
    assert registry.record_event_handled(rid, "") is False


def test_add_reply_and_receipt_dedupe():
    rid = _make()["request_id"]
    reply = {"event_id": "$r1", "text": "use postgres", "kind": "question"}
    assert registry.add_reply(rid, reply) is True
    assert registry.add_reply(rid, reply) is False
    assert registry.add_receipt(rid, "verdict approve -> once") is True
    assert registry.add_receipt(rid, "verdict approve -> once") is False
    entry = registry.get(rid)
    assert len(entry["replies"]) == 1 and len(entry["receipts"]) == 1


def test_find_by_root_event_live_only():
    rid = _make()["request_id"]
    registry.update(rid, lambda e: e.update(root_event_id="$root1"))
    assert registry.find_by_root_event("$root1")["request_id"] == rid
    assert registry.find_by_root_event("") is None
    assert registry.find_by_root_event("$missing") is None
    registry.update(rid, lambda e: e.update(state="done"))
    assert registry.find_by_root_event("$root1") is None


def test_find_sorts_by_creation_and_filters_states():
    a = _make()["request_id"]
    b = _make()["request_id"]
    registry.update(b, lambda e: e.update(state="answered"))
    live = registry.find(lambda e: True, states=("open",))
    assert [e["request_id"] for e in live] == [a]
    both = registry.find(lambda e: True)
    assert [e["request_id"] for e in both] == [a, b]


def test_corrupt_registry_fails_closed_to_empty_and_recovers(tmp_path):
    _make()
    path = registry.registry_path()
    path.write_text("{not json at all", encoding="utf-8")
    doc = registry.load()
    assert doc["entries"] == {} and doc["schema_version"] == registry.SCHEMA_VERSION
    rid = _make()["request_id"]  # write path rebuilds a valid document
    assert registry.get(rid) is not None
    json.loads(path.read_text(encoding="utf-8"))  # must be valid JSON again


def test_load_tolerates_utf8_bom(tmp_path):
    """Windows tooling BOMs files it touches; utf-8 reads would lose the registry."""
    rid = _make()["request_id"]
    path = registry.registry_path()
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    doc = registry.load()
    assert rid in doc["entries"], "BOM-prefixed registry must still load"
    new_rid = _make()["request_id"]
    assert registry.get(new_rid) is not None  # mutate path reads under the lock too


def test_find_survives_malformed_entry():
    """One malformed entry must not abort the whole scan (cron/bridge read path)."""
    _make(question="good")
    with registry._locked_mutate() as data:
        data["entries"]["req-bad"] = {"state": "broken"}  # no 'question' key
    hits = registry.find(lambda e: "missing" in e["question"])
    assert hits == []
    assert len(registry.find(lambda e: e.get("state") == "open")) == 1


def test_registry_is_shared_across_process_views(tmp_path):
    """The registry is one shared document; a fresh read sees foreign writes."""
    rid = _make(owner_profile="other-bot")["request_id"]
    doc = json.loads((tmp_path / "state" / "requests.json").read_text(encoding="utf-8"))
    doc["entries"][rid]["state"] = "answered"
    (tmp_path / "state" / "requests.json").write_text(json.dumps(doc), encoding="utf-8")
    assert registry.get(rid)["state"] == "answered"


def test_room_file_and_meta_paths(hermes_home):
    assert registry.room_file_path() == hermes_home / "state" / "requests-room.json"
    registry.meta_set("room_id", "!abc:test")
    assert registry.meta_get("room_id") == "!abc:test"
    assert registry.meta_get("absent", "fallback") == "fallback"
