"""Approval transport: REQUESTS-room bridge -> correlated ApprovalDecision.

The invariants proven here are the card's core promises: explicit verdict only
(questions keep waiting), authority-only senders, delivery is not receipt,
expiry says so in-thread and never honors late answers, and the decision the
host receives is always correlation-valid.
"""
import pytest

from hermes_cli.approval_transport import (
    ApprovalDecision,
    ApprovalRequest,
    invoke_approval_transport,
)
from plugins.approvals.matrix_requests import registry, transport

AUTH = "@evan:test"
ROOM = "!room:test"


class FakeMatrix:
    """Records everything sent; serves queued /messages pages.

    ``pages`` (when set) replaces the one-shot ``queue`` for forward polls:
    each ``messages(direction="f")`` call pops the next page, so a test can
    make a reply appear on a LATER poll than the first.
    """

    def __init__(self, readbacks=True, pages=None):
        self.sent = []
        self.reactions = []
        self.redactions = []
        self.readbacks = readbacks
        self.queue = []
        self.pages = pages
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
        if self.pages is not None:
            page = self.pages.pop(0) if self.pages else []
            return page, f"t{self._n + len(page)}"
        page, self.queue = self.queue, []
        return page, "t1"

    def thread_reply(self, sender, body, root="$sent1", event_id="$rep1", msgtype="m.text"):
        self.queue.append(self.reply_event(sender, body, root, event_id, msgtype))

    @staticmethod
    def reply_event(sender, body, root="$sent1", event_id="$rep1", msgtype="m.text"):
        return {
            "event_id": event_id, "sender": sender, "type": "m.room.message",
            "content": {"msgtype": msgtype, "body": body,
                        "m.relates_to": {"rel_type": "m.thread", "event_id": root}},
        }


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_PROFILE", "tester")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_card")
    monkeypatch.delenv("REQUESTS_EVAN_MXID", raising=False)
    # poll_interval 1000: no test ever sleeps for real; wait-out paths use
    # the fake clock in _wait_out_clock below.
    monkeypatch.setattr(transport, "_plugin_config",
                        lambda: {"room_id": ROOM, "authority_user_id": AUTH,
                                 "poll_interval_seconds": 1000})


def _wait_out_clock(monkeypatch):
    """Every transport sleep jumps the fake monotonic clock forward."""
    clock = [0.0]
    monkeypatch.setattr(transport, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(transport, "_sleep",
                        lambda s: clock.__setitem__(0, clock[0] + s))


def _request(allow_permanent=False, allow_session=True, timeout=300.0):
    return ApprovalRequest.create(
        command="rm -rf build/", description="clean the build dir",
        pattern_key="rm:build", pattern_keys=("rm:build",),
        session_key="sess-1", surface="kanban-worker",
        allow_session=allow_session, allow_permanent=allow_permanent,
        timeout_seconds=timeout)


def _entry():
    entries = registry.find(lambda e: True)
    assert entries, "transport must register the request"
    return entries[-1]


def _present(fake, request, monkeypatch):
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    return transport.present(request)


def test_explicit_approve_returns_once_and_flips_emoji(monkeypatch):
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "approve")
    request = _request()
    decision = _present(fake, request, monkeypatch)
    assert decision.request_id == request.request_id
    assert decision.request_digest == request.digest
    assert decision.choice == "once"
    root = fake.sent[0]
    assert root["mentions"] == [AUTH]
    assert not root["thread_root"], "requests are thread ROOTS"
    assert "approve" in root["body"] and "deny" in root["body"]
    assert "t_card" in root["body"], "card id is on the request"
    assert fake.reactions[0]["key"] == "❓"
    entry = _entry()
    assert entry["state"] == "answered"
    assert entry["verdict"]["kind"] == "approve"
    assert fake.redactions == [fake.reactions[0]["event_id"]], "❓ redacted on verdict"
    assert fake.reactions[-1]["key"] == "👍"
    assert any("verdict approve" in r for r in entry["receipts"])


def test_deny_flips_thumbs_down(monkeypatch):
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "no, back it out first")
    decision = _present(fake, _request(), monkeypatch)
    assert decision.choice == "deny"
    assert fake.reactions[-1]["key"] == "👎"
    assert _entry()["verdict"]["kind"] == "deny"


def test_question_keeps_waiting_then_approve_acts(monkeypatch):
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "what does this delete?", event_id="$q1")
    fake.thread_reply(AUTH, "go ahead", event_id="$a1")
    decision = _present(fake, _request(), monkeypatch)
    assert decision.choice == "once"
    texts = [r["text"] for r in _entry()["replies"]]
    assert texts == ["what does this delete?", "go ahead"]
    assert fake.redactions == [fake.reactions[0]["event_id"]], "only ONE flip"


def test_non_authority_senders_are_never_verdicts(monkeypatch):
    _wait_out_clock(monkeypatch)
    fake = FakeMatrix()
    fake.thread_reply("@mallory:test", "approve")
    decision = _present(fake, _request(), monkeypatch)
    assert decision.choice == "deny"
    assert _entry()["state"] == "expired"


def test_always_scope_honored_only_when_host_offered_it(monkeypatch):
    _wait_out_clock(monkeypatch)
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "yes, always")
    decision = _present(fake, _request(allow_permanent=True), monkeypatch)
    assert decision.choice == "always"

    # Same words, scope not offered: honored as the widest scope the host
    # actually put on the table, never a silent escalation.
    fake2 = FakeMatrix()
    fake2.thread_reply(AUTH, "yes, always")
    decision2 = _present(fake2, _request(allow_permanent=False), monkeypatch)
    assert decision2.choice == "once", "broader scope narrows to what was offered"


def test_expiry_is_announced_and_late_verdicts_rejected(monkeypatch):
    _wait_out_clock(monkeypatch)
    fake = FakeMatrix()
    decision = _present(fake, _request(timeout=300.0), monkeypatch)
    assert decision.choice == "deny"
    assert _entry()["state"] == "expired"
    expiry = [m for m in fake.sent if "expired" in m["body"].lower()]
    assert expiry and expiry[0]["thread_root"], "expiry note lives on the thread"
    assert "rejected" in expiry[0]["body"] or "Late" in expiry[0]["body"]


def test_verdict_arriving_after_the_deadline_is_rejected_in_thread(monkeypatch):
    """Evan's 'approve' can land after the host window closed (the plugin
    polls a little longer only to announce expiry). It must NOT flip the
    emoji — a 👍 nobody can honor is a false receipt. Reject it in-thread,
    say so, and leave the ❓ off but no 👍 on (card risk: reject post-expiry
    verdicts and say so in the thread)."""
    _wait_out_clock(monkeypatch)
    late = FakeMatrix.reply_event(AUTH, "approve", event_id="$late")
    # Poll 1 (t=0): nothing. Poll 2 lands at t=110, past the 100s deadline.
    fake = FakeMatrix(pages=[[], [late]])
    decision = _present(fake, _request(timeout=100.0), monkeypatch)
    assert decision.choice == "deny"
    assert _entry()["state"] == "expired"
    assert [r["key"] for r in fake.reactions] == ["❓"], "no flip for an un-honored verdict"
    assert not fake.redactions, "❓ stays redacted-off only via expiry note; never a 👍"
    notes = [m for m in fake.sent if m["thread_root"] and "approve" in m["body"]]
    assert notes, "the rejection speaks about the late verdict in-thread"
    assert "not honored" in notes[0]["body"].lower()
    assert any("late" in r for r in _entry()["receipts"])
    replies = _entry()["replies"]
    assert replies and replies[-1]["text"] == "approve", "Evan's words stay recorded"
    assert replies[-1].get("rejected") is True


def test_verdict_inside_the_accept_margin_is_deterministically_rejected(monkeypatch):
    """A verdict landing in the final seconds of the window may or may not
    be in by the host's own clock — a millisecond coin-flip. Reject it
    deterministically (and say so) instead of a silent host-side discard."""
    clock = [0.0]
    monkeypatch.setattr(transport, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(transport, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(transport, "_plugin_config",
                        lambda: {"room_id": ROOM, "authority_user_id": AUTH,
                                 "poll_interval_seconds": 96})
    edge = FakeMatrix.reply_event(AUTH, "approve", event_id="$edge")
    # Poll 1 (t=0): nothing. Poll 2 lands at t=96, inside the 5s accept margin
    # before the 100s deadline.
    fake = FakeMatrix(pages=[[], [edge]])
    decision = _present(fake, _request(timeout=100.0), monkeypatch)
    assert decision.choice == "deny"
    assert [r["key"] for r in fake.reactions] == ["❓"]
    assert _entry()["state"] == "expired"


def test_delivery_is_not_receipt_readback_failure_raises(monkeypatch):
    fake = FakeMatrix(readbacks=False)
    with pytest.raises(transport.TransportConfigError):
        _present(fake, _request(), monkeypatch)


def test_notice_offthread_and_redacted_replies_ignored(monkeypatch):
    _wait_out_clock(monkeypatch)
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "approve", msgtype="m.notice")
    fake.thread_reply(AUTH, "approve", root="$other")
    fake.queue.append({
        "event_id": "$rd", "sender": AUTH, "type": "m.room.message",
        "content": {"msgtype": "m.text", "body": "approve",
                    "m.relates_to": {"rel_type": "m.thread", "event_id": "$sent1"}},
        "unsigned": {"redacted_because": {"reason": "gone"}},
    })
    decision = _present(fake, _request(), monkeypatch)
    assert decision.choice == "deny"  # nothing counted -> expiry deny


def test_edit_of_own_reply_uses_new_content(monkeypatch):
    fake = FakeMatrix()
    fake.queue.append({
        "event_id": "$edit1", "sender": AUTH, "type": "m.room.message",
        "content": {"msgtype": "m.text", "body": "* approve",
                    "m.new_content": {"msgtype": "m.text", "body": "approve"},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$rep0",
                                     "m.in_reply_to": {"event_id": "$sent1"}}},
    })
    decision = _present(fake, _request(), monkeypatch)
    assert decision.choice == "once"


# ---- host seam integration: everything above is plugin-side; this proves
# ---- the plugin's output survives (and obeys) the host validator. ----

def test_host_gate_accepts_correlated_decision(monkeypatch):
    fake = FakeMatrix()
    fake.thread_reply(AUTH, "approve")
    request = _request()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    result = invoke_approval_transport(transport.present, request,
                                       timeout_seconds=60, poll_interval=0.05)
    assert result.choice == "once" and result.failure is None


def test_host_gate_denies_transport_errors_fail_closed():
    def boom(req):
        raise transport.TransportConfigError("no room configured")
    result = invoke_approval_transport(boom, _request(), timeout_seconds=5,
                                       poll_interval=0.02)
    assert result.choice == "deny" and result.failure == "error"


def test_host_gate_discards_stale_and_disallowed():
    request = _request(allow_permanent=False)
    stale = ApprovalDecision("other-request-id", request.digest, "once")
    result = invoke_approval_transport(lambda req: stale, request,
                                       timeout_seconds=5, poll_interval=0.02)
    assert result.choice == "deny" and result.failure == "stale"
    disallowed = request.respond("always")
    result = invoke_approval_transport(lambda req: disallowed, request,
                                       timeout_seconds=5, poll_interval=0.02)
    assert result.choice == "deny" and result.failure == "invalid"


def test_host_timeout_wins_over_expiry_announcement_margin(monkeypatch):
    """The plugin may poll past the host deadline to announce expiry; the host
    must NOT wait for it — late announcements never extend consent."""
    fake = FakeMatrix()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    request = _request(timeout=600.0)
    result = invoke_approval_transport(transport.present, request,
                                       timeout_seconds=0.2, poll_interval=0.05)
    assert result.choice == "deny" and result.failure == "timeout"
