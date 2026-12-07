"""ASK tools: clarify + card_decision requests — the originating agent judges.

Rule 4 of Evan's design lives here: the bridge records the authority's words
and NEVER decides satisfaction for the asker. requests_await hands back the
reply plus a deterministic *hint*; only requests_resolve (by the owning
profile) flips the emoji.
"""
import json

import pytest

from plugins.approvals.matrix_requests import asks, registry, transport

AUTH = "@evan:test"
ROOM = "!room:test"


class FakeMatrix:
    def __init__(self, readbacks=True):
        self.sent = []
        self.reactions = []
        self.redactions = []
        self.readbacks = readbacks
        self.queue = []
        self._n = 0

    def _eid(self, prefix):
        self._n += 1
        return f"${prefix}{self._n}"

    def send_text(self, room_id, body, mentions=None, thread_root="", html=""):
        eid = self._eid("sent")
        self.sent.append({"room": room_id, "body": body, "mentions": mentions,
                          "thread_root": thread_root, "event_id": eid})
        return eid

    def send_reaction(self, room_id, target_event_id, key):
        eid = self._eid("rx")
        self.reactions.append({"target": target_event_id, "key": key, "event_id": eid})
        return eid

    def redact(self, room_id, event_id, reason=""):
        self.redactions.append(event_id)

    def read_event(self, room_id, event_id):
        if not self.readbacks:
            return None
        return {"event_id": event_id, "content": {"body": "echo"}}

    def messages(self, room_id, from_token="", direction="b", limit=50):
        if direction == "b":
            return [], "t0"
        page, self.queue = self.queue, []
        return page, "t1"

    def thread_reply(self, sender, body, root="$sent1", event_id="$rep1"):
        self.queue.append({
            "event_id": event_id, "sender": sender, "type": "m.room.message",
            "content": {"msgtype": "m.text", "body": body,
                        "m.relates_to": {"rel_type": "m.thread", "event_id": root}},
        })


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_PROFILE", "tester")
    monkeypatch.delenv("REQUESTS_EVAN_MXID", raising=False)
    monkeypatch.setattr(transport, "_plugin_config",
                        lambda: {"room_id": ROOM, "authority_user_id": AUTH})
    f = FakeMatrix()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: f)
    return f


def _post(question=None, kind="clarify", **kw):
    if question is None:
        question = GOOD_Q
    return json.loads(asks.tool_requests_post(kind, question, **kw))


# Anatomy-conformant ask: what/why/cost present, zero lint violations.
GOOD_Q = """Which store for the reranker tenant table?

What: reuse catsdb or stand up postgres 17 for the reranker tenant table.
Why: the builder blocks on the target and cannot ship the schema step without it.
Cost: nothing else waits; one builder hour lost per day of delay.
"""


def test_post_refuses_format_failing_body(fake):
    """Evan's 2026-12-06 ruling: the format is a gate. A body that fails the
    validator is refused BEFORE the Matrix PUT; violations echo for resubmit."""
    out = _post(question="which DB?")
    assert not out["ok"]
    assert "format" in out["error"]
    assert out["violations"] and any("'What:'" in v for v in out["violations"])
    assert fake.sent == [] and fake.reactions == []  # nothing touched the room
    entry = registry.get(out["request_id"])
    assert entry is not None
    assert entry["state"] == "expired"
    assert entry["verdict"]["kind"] == "format-rejected"


def test_post_refusal_is_visible_to_list_and_drain(fake, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    out = _post(question="which DB?")
    # Expired entries do not haunt requests_list.
    listing = json.loads(asks.tool_requests_list())
    assert out["request_id"] not in [r["request_id"] for r in listing["requests"]]


def test_await_on_rejected_entry_returns_violations_immediately(fake):
    out = _post(question="which DB?")
    res = json.loads(asks.tool_requests_await(out["request_id"], timeout=5))
    assert not res["ok"] and "format gate" in res["error"]
    assert res["violations"] and any("'What:'" in v for v in res["violations"])


def test_post_passes_warnings_through_without_blocking(fake, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    out = _post(question=GOOD_Q + "\nThe migration landscape is shifting.\n", card_id="")
    assert out["ok"] and len(fake.sent) == 1
    assert any("landscape" in w for w in out["warnings"])
    assert any("card id" in w for w in out["warnings"])


def test_post_clean_body_reports_no_warnings(fake):
    out = _post(card_id="t_c0ffee")
    assert out["ok"] and out["warnings"] == []


def test_post_validates_kind_and_question():
    assert "kind" in _post(kind="")["error"]
    assert "kind" in _post(kind="fyi")["error"]
    assert "question" in json.loads(asks.tool_requests_post("clarify", ""))["error"]


def test_post_creates_root_with_mention_and_question_mark(fake):
    out = _post(card_id="t_card", mention_user_ids=["@peer:test"])
    assert out["ok"] and out["request_id"].startswith("req-")
    root = fake.sent[0]
    assert root["mentions"] == [AUTH, "@peer:test"]
    assert not root["thread_root"]
    assert "reranker tenant table" in root["body"] and "t_card" in root["body"]
    assert fake.reactions[0]["key"] == "❓"
    entry = registry.get(out["request_id"])
    assert entry["state"] == "open"
    assert entry["root_event_id"] == out["root_event_id"]
    assert entry["owner_profile"] == "tester"


def test_post_delivery_failure_marks_expired(fake):
    fake.readbacks = False
    out = _post()
    assert not out["ok"] and "delivery failed" in out["error"]
    entry = registry.get(out["request_id"])
    assert entry["state"] == "expired"
    assert entry["verdict"]["kind"] == "delivery-failed"


def test_poll_records_authority_replies_only(fake):
    rid = _post()["request_id"]
    fake.thread_reply("@mallory:test", "ignore me")
    fake.thread_reply(AUTH, "postgres 17")
    out = json.loads(asks.tool_requests_poll(rid))
    assert out["ok"]
    assert [r["text"] for r in out["new_replies"]] == ["postgres 17"]
    entry = registry.get(rid)
    assert entry["state"] == "answered"
    # Re-poll is idempotent: token advanced, nothing new.
    out2 = json.loads(asks.tool_requests_poll(rid))
    assert out2["new_replies"] == []
    assert len(registry.get(rid)["replies"]) == 1


def test_poll_unknown_request():
    out = json.loads(asks.tool_requests_poll("req-missing"))
    assert not out["ok"]


def test_await_returns_answered_with_hint_not_a_judgment(fake):
    rid = _post()["request_id"]
    fake.thread_reply(AUTH, "use postgres")
    out = json.loads(asks.tool_requests_await(rid, timeout=5))
    assert out["ok"] and out["answered"]
    assert out["reply"]["text"] == "use postgres"
    assert out["verdict_hint"]["kind"] == "question"
    assert "YOU judge" in out["note"] or "judge" in out["note"]


def test_await_timeout_keeps_question_open(monkeypatch, fake):
    rid = _post()["request_id"]
    clock = [0.0]
    monkeypatch.setattr(asks, "_now", lambda: clock[0])
    monkeypatch.setattr(asks, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    out = json.loads(asks.tool_requests_await(rid, timeout=2))
    assert out["ok"] and not out["answered"]
    assert "❓ stays up" in out["note"] or "do not re-post" in out["note"]


def test_await_and_resolve_refuse_approval_requests(fake):
    entry = registry.create(kind="approval", question="gate", owner_profile="tester")
    assert "transport" in json.loads(
        asks.tool_requests_await(entry["request_id"]))["error"]
    assert "transport" in json.loads(
        asks.tool_requests_resolve(entry["request_id"]))["error"]


def test_resolve_flips_emoji_once_and_receipts(fake):
    rid = _post()["request_id"]
    out = json.loads(asks.tool_requests_resolve(rid, note="answered on card"))
    assert out["ok"]
    entry = registry.get(rid)
    assert entry["state"] == "done" and entry["close_note"] == "answered on card"
    assert fake.redactions == [fake.reactions[0]["event_id"]]
    assert fake.reactions[-1]["key"] == "👍"
    assert any("satisfied" in r for r in entry["receipts"])
    # Second resolve: no-op, no second flip.
    before = len(fake.reactions)
    out2 = json.loads(asks.tool_requests_resolve(rid))
    assert out2["ok"] and "already closed" in out2["note"]
    assert len(fake.reactions) == before


def test_resolve_declined_flips_thumbs_down(fake):
    rid = _post()["request_id"]
    json.loads(asks.tool_requests_resolve(rid, note="Evan declined", declined=True))
    assert fake.reactions[-1]["key"] == "👎"
    assert registry.get(rid)["declined"] is True


def test_resolve_only_by_owning_profile(fake):
    rid = _post()["request_id"]
    registry.update(rid, lambda e: e.update(owner_profile="someone-else"))
    out = json.loads(asks.tool_requests_resolve(rid))
    assert not out["ok"] and "originating profile" in out["error"]
    assert registry.get(rid)["state"] == "open"


def test_list_defaults_to_mine_open(fake):
    rid = _post()["request_id"]
    registry.create(kind="clarify", question="foreign", owner_profile="other-bot")
    out = json.loads(asks.tool_requests_list())
    assert out["ok"] and out["count"] == 1
    assert out["requests"][0]["request_id"] == rid
    everyone = json.loads(asks.tool_requests_list(mine=False))
    assert everyone["count"] == 2
