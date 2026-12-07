"""Ops scripts: REQUESTS room setup and the FLAGS-ONLY orphan scan.

The orphan scan's contract is what makes rule 4 safe under death: it marks
and names, and never judges. These tests pin that boundary, plus the daily
flag idempotence and exit-code contract for cron.
"""
import importlib.util
import json
import time
from pathlib import Path

import pytest

from plugins.approvals.matrix_requests import registry, transport

REPO = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scan_mod = _load("requests_orphan_scan", "scripts/requests_orphan_scan.py")
setup_mod = _load("requests_room_setup", "scripts/requests_room_setup.py")
drift_mod = _load("requests_gate_drift", "scripts/requests_gate_drift.py")


def test_gate_drift_script_verdicts(tmp_path, monkeypatch):
    """Cron-facing drift audit: fixture twin aligned / mutated / absent."""
    fixture = drift_mod.FIXTURE
    assert fixture.is_file(), "pinned validator fixture missing"
    twin = tmp_path / "validate_request.py"
    twin.write_bytes(fixture.read_bytes())
    monkeypatch.setenv("REQUESTS_VALIDATOR_SCRIPT", str(twin))
    code, msg = drift_mod.check()
    assert code == 0 and "ALIGNED" in msg
    twin.write_bytes(fixture.read_bytes() + b"\n# reconciler changed me\n")
    code, msg = drift_mod.check()
    assert code == 2 and "DRIFT" in msg
    monkeypatch.setenv("REQUESTS_VALIDATOR_SCRIPT", str(tmp_path / "absent.py"))
    code, msg = drift_mod.check()
    assert code == 0 and "NOTE" in msg


class FakeMatrix:
    def __init__(self):
        self.sent = []
        self.whoami_id = "@bridge:test"
        self.members = []
        self.created = None
        self.encrypted = None

    def send_text(self, room_id, body, mentions=None, thread_root="", html=""):
        self.sent.append({"room": room_id, "body": body, "mentions": mentions,
                          "thread_root": thread_root})
        return "$note1"

    def whoami(self):
        return self.whoami_id

    def joined_members(self, room):
        return list(self.members)

    def create_room(self, name, invite=None, topic=""):
        self.created = (name, invite, topic)
        return "!fresh:test"

    def encryption_state(self, room):
        return self.encrypted


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_PROFILE", "tester")
    monkeypatch.delenv("REQUESTS_EVAN_MXID", raising=False)
    monkeypatch.setattr(transport, "_plugin_config",
                        lambda: {"room_id": "!room:test",
                                 "authority_user_id": "@evan:test",
                                 "orphan_after_seconds": 3600})
    return tmp_path


def _approval(now, **kw):
    root = kw.pop("root_event_id", None)
    base = dict(kind="approval", question="gate", owner_profile="tester",
                room_id="!room:test", expires_at=now - 1)
    base.update(kw)
    entry = registry.create(**base)
    if root:
        rid = entry["request_id"]
        entry = registry.update(rid, lambda e: e.update(root_event_id=root)) or entry
    return entry


def test_scan_quiet_when_nothing_stale():
    actions, ok = scan_mod.scan(now=time.time())
    assert actions == [] and ok is True


def test_expired_approval_flagged_once_per_day_in_thread(monkeypatch):
    fake = FakeMatrix()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    now = time.time()
    rid = _approval(now, root_event_id="$root1")["request_id"]
    actions, ok = scan_mod.scan(now=now)
    assert ok and any("flagged in-thread" in a for a in actions)
    assert registry.get(rid)["state"] == "expired"
    assert fake.sent and "APPROVAL EXPIRED" in fake.sent[0]["body"]
    assert fake.sent[0]["thread_root"] == "$root1"
    # Same-day second pass: `expired` is terminal, so the scan is silent and
    # nothing is reposted.
    sent_after = len(fake.sent)
    actions2, ok2 = scan_mod.scan(now=now + 60)
    assert ok2 and not any(rid in a for a in actions2)
    assert len(fake.sent) == sent_after
    assert len(fake.sent) == 1


def test_stale_ask_marked_orphaned_not_judged(monkeypatch):
    fake = FakeMatrix()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    now = time.time()
    rid = registry.create(kind="clarify", question="which host?",
                          owner_profile="tester", room_id="!room:test")["request_id"]
    registry.update(rid, lambda e: e.update(root_event_id="$root2"))
    _actions, ok = scan_mod.scan(now=now + 4000)
    assert ok and registry.get(rid)["state"] == "orphaned"
    assert "ORPHANED REQUEST" in fake.sent[0]["body"]
    # Judgment was NEVER made: no verdict, no flip, no receipts beyond the flag.
    entry = registry.get(rid)
    assert "verdict" not in entry or not entry.get("verdict")
    assert all(r.startswith("orphan-flagged:") for r in entry["receipts"])
    # Same-day rerun: `orphaned` is NOT terminal, so the entry stays visible,
    # but the daily receipt marker blocks any repost/re-flag.
    actions2, ok2 = scan_mod.scan(now=now + 4060)  # +60s: same UTC day guaranteed for the test
    assert ok2 and any("already flagged" in a for a in actions2)
    assert len(fake.sent) == 1


def test_scan_registry_only_without_transport(monkeypatch):
    now = time.time()
    rid = _approval(now, root_event_id="$root3")["request_id"]

    def boom(*a, **k):
        raise transport.TransportConfigError("no room")
    monkeypatch.setattr(transport, "build_client", boom)
    actions, ok = scan_mod.scan(now=now)
    assert not ok and any("registry only" in a for a in actions)
    assert registry.get(rid)["state"] == "expired"


def test_main_exit_codes(capsys, monkeypatch):
    assert scan_mod.main() == 0
    assert "[SILENT]" in capsys.readouterr().out

    def boom(*a, **k):
        raise transport.TransportConfigError("down")
    _approval(time.time(), root_event_id="$root4")
    monkeypatch.setattr(transport, "build_client", boom)
    assert scan_mod.main() == 2


def test_existing_room_reads_file_then_meta(tmp_path):
    assert setup_mod._existing_room() == ""
    registry.meta_set("room_id", "!meta:test")
    assert setup_mod._existing_room() == "!meta:test"
    p = registry.room_file_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"room_id": "!file:test"}), encoding="utf-8")
    assert setup_mod._existing_room() == "!file:test"  # file wins over meta


def test_setup_creates_records_and_warns(capsys, monkeypatch):
    fake = FakeMatrix()
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    rc = setup_mod.setup("@evan:test", force=True)
    assert rc == 0
    assert fake.created[0] == "REQUESTS" and fake.created[1] == ["@evan:test"]
    out = capsys.readouterr().out
    assert "created room: !fresh:test" in out
    assert registry.meta_get("room_id") == "!fresh:test"
    doc = json.loads(registry.room_file_path().read_text(encoding="utf-8"))
    assert doc["room_id"] == "!fresh:test" and doc["authority"] == "@evan:test"
    assert "WARN" in out  # Evan not joined yet
    assert "NEXT STEPS" in out


def test_setup_reuses_live_room(capsys, monkeypatch):
    registry.room_file_path().parent.mkdir(parents=True, exist_ok=True)
    registry.room_file_path().write_text(
        json.dumps({"room_id": "!old:test"}), encoding="utf-8")
    fake = FakeMatrix()
    fake.members = ["@evan:test", "@bridge:test"]
    monkeypatch.setattr(transport, "build_client", lambda cfg=None: fake)
    rc = setup_mod.setup("@evan:test", force=False)
    assert rc == 0 and fake.created is None  # no new room
    assert "existing REQUESTS room is alive" in capsys.readouterr().out


def test_setup_without_credentials_exits_1(capsys, monkeypatch):
    def boom(*a, **k):
        raise transport.TransportConfigError("no token")
    monkeypatch.setattr(transport, "build_client", boom)
    rc = setup_mod.setup("@evan:test", force=True)
    assert rc == 1
    assert "NO_CREDENTIALS" in capsys.readouterr().out
