"""Pending approvals that outlive their process must die loudly (t_4cfd1800 fix ③).

The gate ``0a594ec74a294816ad86192d8411c72d`` was delivered 2026-12-03 16:00 UTC, the gateway
restarted ~19:37, and the wait vanished with ZERO markers — no timeout edit, no log line, nothing
telling the humans the gate was dead. The ledger closes that hole: every delivered-but-unsettled
approval is recorded at the delivery receipt, dropped by the settle observer, and — if the owning
process died — reconciled at next startup into an explicit cancellation notice in the chat plus a
WARNING naming the request. No re-arm: the waiting thread died with the process, so re-prompting
would promise an execution that can never happen (fail-closed stays fail-closed).
"""
import json
import os
import time

import pytest

from gateway import approval_pending_ledger as ledger


def _record(home, request_id="req-1", pid=None, born=12345, platform="matrix", **over):
    entry = {
        "request_id": request_id,
        "session_key": "agent:main:matrix:!room:server",
        "platform": platform,
        "chat_id": "!room:server",
        "thread_id": "$thread",
        "pid": os.getpid() if pid is None else pid,
        "born": born,
        "at": time.time(),
    }
    entry.update(over)
    path = ledger.ledger_path(home)
    path.write_text(json.dumps([entry]))
    return entry


# ── record / drop round trip ─────────────────────────────────────────────────────

def test_record_then_drop_round_trips(tmp_path):
    ok = ledger.record_pending("req-a", "agent:main:matrix:!r:s", "matrix", "!r:s", "$t1", home=tmp_path)
    assert ok and [r["request_id"] for r in ledger.load_pending(tmp_path)] == ["req-a"]
    rec = ledger.load_pending(tmp_path)[0]
    assert rec["pid"] == os.getpid() and rec["born"] is not None  # the ownership proof
    assert ledger.drop_pending("req-a", home=tmp_path)
    assert ledger.load_pending(tmp_path) == []
    assert not ledger.drop_pending("req-a", home=tmp_path)  # already gone: False, not a crash


def test_record_never_raises_and_skips_identity_less(tmp_path, monkeypatch):
    assert not ledger.record_pending("", "s", "matrix", "!r:s", None, home=tmp_path)
    assert not ledger.record_pending("req-x", "s", "matrix", "", None, home=tmp_path)
    monkeypatch.setattr(ledger, "_store", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
    assert ledger.record_pending("req-y", "s", "matrix", "!r:s", None, home=tmp_path) is False


def test_duplicate_request_id_records_once(tmp_path):
    ledger.record_pending("req-d", "s", "matrix", "!r:s", None, home=tmp_path)
    ledger.record_pending("req-d", "s", "matrix", "!r:s", None, home=tmp_path)
    assert len(ledger.load_pending(tmp_path)) == 1


def test_corrupt_ledger_is_quarantined_not_silently_eaten(tmp_path, caplog):
    path = ledger.ledger_path(tmp_path)
    path.write_text("{not json")
    with caplog.at_level("WARNING"):
        assert ledger.load_pending(tmp_path) == []
    assert "unreadable" in caplog.text
    assert any(p.name.startswith("approval_pending.json.corrupt") for p in tmp_path.iterdir())


# ── settle observer drops on EVERY reason ────────────────────────────────────────

@pytest.mark.parametrize("reason", ["resolved", "timeout", "session_closed", "notify_failed"])
def test_track_pending_attaches_an_observer_that_drops(tmp_path, monkeypatch, reason):
    captured = {}

    def fake_observe(session_key, request_id, observer):
        captured["cb"] = observer
        return True

    import approval.gate as tools_approval  # moved name (t_2e675bba)
    monkeypatch.setattr(tools_approval, "observe_gateway_settle", fake_observe)
    monkeypatch.setattr(ledger, "_home", lambda: tmp_path)
    ledger.track_pending("req-o", "s", "matrix", "!r:s", None)
    assert ledger.load_pending(tmp_path)  # recorded
    captured["cb"](reason)               # what _await_gateway_decision fires on the way out
    assert ledger.load_pending(tmp_path) == []


# ── owner liveness ───────────────────────────────────────────────────────────────

def test_owner_gone_pid_and_birth_rules(monkeypatch):
    monkeypatch.setattr(ledger, "get_process_start_time", lambda pid: 777)
    assert ledger._owner_gone({"pid": 999_999_999, "born": 777})               # pid dead
    assert not ledger._owner_gone({"pid": os.getpid(), "born": 777})           # own live process
    assert ledger._owner_gone({"pid": 1, "born": 111})                         # live pid REUSED (birth differs)
    assert not ledger._owner_gone({"pid": 1, "born": None})                    # cannot prove death: keep
    assert not ledger._owner_gone({"pid": 1, "born": 777})                     # live pid, birth matches
    assert ledger._owner_gone({"pid": "junk", "born": 777})                    # malformed → drop


# ── startup reconcile ────────────────────────────────────────────────────────────

class _Transport:
    def __init__(self, sink, ok=True):
        self.sink, self.ok = sink, ok

    async def send(self, platform, chat_id, content, metadata):
        if not self.ok:
            raise RuntimeError("room gone")
        self.sink.append((platform.value, chat_id, content, metadata))


class _Gateway:
    def __init__(self, ok=True):
        self.config = type("C", (), {"multiplex_profiles": False})()
        self.sent, self.ok = [], ok

    def _adapters_for_profile(self, profile):
        return {}

    def transport(self):
        return _Transport(self.sent, self.ok)


@pytest.fixture
def single_home(monkeypatch, tmp_path):
    monkeypatch.setattr(ledger, "_home", lambda: tmp_path)
    monkeypatch.setattr(ledger, "profiles_to_serve", lambda multiplex: [("default", tmp_path)])
    return tmp_path


@pytest.mark.asyncio
async def test_dead_owner_gets_warning_notice_and_is_dropped(single_home, monkeypatch, caplog):
    _record(single_home, pid=999_999_999)
    gw = _Gateway()
    monkeypatch.setattr(ledger, "resolve_delivery_transport", lambda p, c, a: gw.transport())
    with caplog.at_level("WARNING"):
        assert await ledger.reconcile_orphans(gw) == 1
    assert "orphaned by gateway restart" in caplog.text and "req-1" in caplog.text
    assert len(gw.sent) == 1
    platform, chat_id, content, metadata = gw.sent[0]
    assert platform == "matrix" and chat_id == "!room:server" and "req-1" in content
    assert metadata == {"thread_id": "$thread"}          # lands back in the gate's thread
    assert ledger.load_pending(single_home) == []        # marker satisfied: dropped, no re-arm


@pytest.mark.asyncio
async def test_live_owner_is_left_alone(single_home, monkeypatch, caplog):
    _record(single_home, pid=os.getpid(), born=777)
    monkeypatch.setattr(ledger, "get_process_start_time", lambda pid: 777)
    gw = _Gateway()
    with caplog.at_level("WARNING"):
        assert await ledger.reconcile_orphans(gw) == 0
    assert gw.sent == [] and len(ledger.load_pending(single_home)) == 1


@pytest.mark.asyncio
async def test_undeliverable_notice_retries_then_gives_up(single_home, monkeypatch, caplog):
    _record(single_home, pid=999_999_999)
    monkeypatch.setattr(ledger, "resolve_delivery_transport", lambda p, c, a: None)
    for attempt in range(ledger._MAX_NOTICE_ATTEMPTS):
        gw = _Gateway()
        with caplog.at_level("WARNING"):
            await ledger.reconcile_orphans(gw)
        pending = ledger.load_pending(single_home)
        if attempt + 1 < ledger._MAX_NOTICE_ATTEMPTS:
            assert len(pending) == 1 and pending[0]["notice_attempts"] == attempt + 1
        else:
            assert pending == []  # budget spent: the WARNING markers remain the record
    assert "no live transport" in caplog.text


@pytest.mark.asyncio
async def test_send_exception_counts_as_undelivered(single_home, monkeypatch):
    _record(single_home, pid=999_999_999)
    gw = _Gateway(ok=False)
    monkeypatch.setattr(ledger, "resolve_delivery_transport", lambda p, c, a: gw.transport())
    assert await ledger.reconcile_orphans(gw) == 1
    assert len(ledger.load_pending(single_home)) == 1  # retried next boot, not swallowed


@pytest.mark.asyncio
async def test_unknown_platform_value_drops_after_warning(single_home, caplog):
    _record(single_home, pid=999_999_999, platform="carrier-pigeon")
    with caplog.at_level("WARNING"):
        assert await ledger.reconcile_orphans(_Gateway()) == 1
    assert "orphaned" in caplog.text and ledger.load_pending(single_home) == []
