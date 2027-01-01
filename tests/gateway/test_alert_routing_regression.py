"""Regression coverage for pm-first routing edge cases."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig

EVAN = "@evan:llmbox.tail291e4.ts.net"
PM = "@pm:llmbox.tail291e4.ts.net"
OPS = "@ops:llmbox.tail291e4.ts.net"
ALERTS = "!gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o"
PM_OPS_DM = "!RfSTxcbE5FApUOBGjfEpIvoH-LC5kGw96eVymgmFuvY"
ROOM = "!room:llmbox.tail291e4.ts.net"


def _policy(mode="on"):
    return {
        "version": 1,
        "mode": mode,
        "protected": [EVAN],
        "deputy": PM,
        "room": ALERTS,
        "exempt_seats": ["pm", "libby"],
        "redact_body_seats": ["bones"],
        "allowed_jobs": [],
    }


def _write_policy(path, mode="on"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_policy(mode)), encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch):
    for name in (
        "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_USER_ID", "HERMES_SESSION_ACTOR_ID",
        "HERMES_SESSION_PROFILE", "HERMES_CRON_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    from gateway.session_context import reset_session_vars

    reset_session_vars()
    yield
    reset_session_vars()


def _pconfig():
    return PlatformConfig(
        enabled=True, token="token", extra={"homeserver": "https://matrix.example.org"},
    )


def _bind_cron_profile(monkeypatch, seat):
    """Bind the public cron identity while the legacy home fallback says default."""
    from cron.execution_identity import CronExecution

    execution = CronExecution(
        job_id="job-bones", job_name="Bones job", execution_id="exec-bones",
        source="builtin", scheduled_instant=None, started_at=None, profile=seat,
    )
    monkeypatch.setattr("cron.execution_identity.current_cron_execution", lambda: execution)
    monkeypatch.setattr("hermes_constants.profile_name_for_home", lambda _path: "default")


@pytest.mark.asyncio
async def test_standalone_bones_cron_never_posts_original_body_to_alerts(tmp_path, monkeypatch):
    from cron.alert_routing import cron_alert_metadata
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    _bind_cron_profile(monkeypatch, "bones")
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$pm-event"

    metadata = cron_alert_metadata({"id": "job-bones", "name": "Bones job"}, "matrix")
    result = await route_standalone_payload(
        _pconfig(), ROOM,
        {"body": f"private bones body {EVAN}", "m.mentions": {"user_ids": [EVAN]}},
        post=post, metadata=metadata,
    )

    assert result == ("$pm-event", None)
    assert sent[0][0] == ALERTS
    assert "private bones body" not in sent[0][1]["body"]
    assert "bones Bones job needs attention" in sent[0][1]["body"]
    assert sent[0][1]["m.mentions"] == {"user_ids": [PM]}


@pytest.mark.asyncio
@pytest.mark.parametrize("seat", ["pm", "libby"])
async def test_standalone_cron_execution_profile_keeps_exempt_seats_unchanged(
    tmp_path, monkeypatch, seat,
):
    from cron.alert_routing import cron_alert_metadata
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    _bind_cron_profile(monkeypatch, seat)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$unexpected-redirect"

    metadata = cron_alert_metadata({"id": "job-bones", "name": "Bones job"}, "matrix")
    result = await route_standalone_payload(
        _pconfig(), ROOM,
        {"body": f"ordinary report {EVAN}", "m.mentions": {"user_ids": [EVAN]}},
        post=post, metadata=metadata,
    )

    assert result is None
    assert sent == []


@pytest.mark.asyncio
async def test_log_mode_sends_original_and_logs_only_redirect(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path, "log")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$event"

    result = await route_standalone_payload(
        _pconfig(), ROOM,
        {"body": f"hello {EVAN}", "m.mentions": {"user_ids": [EVAN]}}, post=post,
    )
    assert result is None
    assert sent == []
    lines = path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["rule"] == "protected_mention"
    assert "hello" not in lines[0]

    result = await route_standalone_payload(
        _pconfig(), ROOM, {"body": "ordinary report", "m.mentions": {}}, post=post,
        room_context={
            "member_ids": ["@ops:example.org", "@alice:example.org", "@third:example.org"],
            "member_count": 3,
        },
    )
    assert result is None
    assert len(path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.asyncio
async def test_standalone_log_mode_membership_failure_keeps_original_and_logs(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path, "log")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$unexpected-redirect"

    async def unreadable_room():
        raise RuntimeError("membership unavailable")

    result = await route_standalone_payload(
        _pconfig(), ROOM, {"body": "ordinary report", "m.mentions": {}},
        post=post, room_context=unreadable_room,
    )

    assert result is None
    assert sent == []
    lines = path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["rule"] == "check_error"
    assert "ordinary report" not in lines[0]


def test_policy_loads_utf8_bom(tmp_path):
    from gateway.alert_routing import load_policy

    path = tmp_path / "state" / "alert-routing.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(_policy()).encode("utf-8"))
    assert load_policy(path)["mode"] == "on"


@pytest.mark.asyncio
async def test_check_failure_fallback_does_not_copy_private_body(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)

    def broken(*args):
        raise RuntimeError("decision broke")

    monkeypatch.setattr(alert_routing, "evaluate_alert_route", broken)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$event"

    result = await route_standalone_payload(
        _pconfig(), ROOM,
        {"body": f"private medication details for {EVAN}", "m.mentions": {"user_ids": [EVAN]}},
        post=post,
    )
    assert result == ("$event", None)
    assert sent[0][0] == ALERTS
    assert "private medication details" not in sent[0][1]["body"]
    assert "needs attention" in sent[0][1]["body"]
    assert sent[0][1]["m.mentions"] == {"user_ids": [PM]}


def test_standalone_full_pm_id_is_a_real_mention():
    from plugins.platforms.matrix.adapter import _standalone_payloads

    payloads = _standalone_payloads(f"hello {PM}")
    assert payloads[0]["m.mentions"] == {"user_ids": [PM]}


def test_kanban_worker_environment_does_not_create_cron_identity(monkeypatch):
    from plugins.platforms.matrix.alert_routing import _origin, _standalone_origin

    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "!origin:example.org")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", EVAN)
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", EVAN)
    monkeypatch.setenv("HERMES_SESSION_PROFILE", "pm")
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    adapter = SimpleNamespace(platform=SimpleNamespace(value="matrix"), _requests_room_id="")

    for origin in (
        _origin(adapter, ROOM, {}),
        _standalone_origin(_pconfig(), ROOM)[1],
    ):
        assert origin["kind"] == "standalone"
        assert origin["cron"] is False
        assert origin["actor_id"] == ""
        assert origin["chat_id"] == ""


def test_live_cron_metadata_carries_job_and_target():
    from cron.scheduler_delivery import _live_route_metadata

    target = SimpleNamespace(
        job={"id": "job-1", "name": "Disk watch"}, thread_id=None,
        platform=SimpleNamespace(value="push"), platform_name="push",
        runtime_adapter=None, chat_id="device", origin={}, origin_target=False,
        origin_user_id=None, is_relay=False, notify_delivery=True,
    )
    _thread, metadata, _media = _live_route_metadata(target)
    assert metadata["job_id"] == "job-1"
    assert metadata["job_name"] == "Disk watch"
    assert metadata["cron"] is True
    assert metadata["delivery_platform"] == "push"


def test_direct_matrix_target_is_treated_as_two_person_room():
    from gateway.alert_routing import decide_alert_route

    policy = _policy()
    origin = {"kind": "agent_turn", "actor_id": "@ops:example.org", "chat_id": "!elsewhere"}
    room = {"id": EVAN, "member_ids": [], "member_count": 2}
    assert decide_alert_route(policy, "ops", origin, room, "ordinary report") == "redirect"


def test_pm_ops_dm_shape_is_not_an_evan_two_person_room():
    from gateway.alert_routing import decide_alert_route

    room = {
        "id": PM_OPS_DM, "chat_type": "dm", "is_direct": True,
        "member_ids": [PM, OPS], "member_count": 2,
    }
    origin = {"kind": "agent_turn", "actor_id": OPS, "chat_id": PM_OPS_DM}
    assert decide_alert_route(_policy(), "ops", origin, room, "ordinary report") == "send"


@pytest.mark.parametrize("failure", ["seat", "policy"])
def test_cron_setup_errors_use_redacted_pm_fallback(tmp_path, monkeypatch, failure):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    def broken(*args):
        raise RuntimeError(f"{failure} setup failed")

    if failure == "seat":
        # The policy was loaded successfully; a seat failure must retain it even
        # when the loader was replaced by a test double with no cache behind it.
        monkeypatch.setattr(alert_routing, "load_policy", lambda: _policy())
        monkeypatch.setattr(cron_routing, "current_seat", broken)
    else:
        # Seed the real loader's last-good cache before injecting a policy error.
        assert alert_routing.load_policy(path)["mode"] == "on"
        monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
        monkeypatch.setattr(alert_routing, "load_policy", broken)

    target = {"platform": "push", "chat_id": "device", "thread_id": None}
    routed = cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Disk watch"}, [target], "private body",
    )

    assert len(routed) == 1
    redirected = routed[0]
    assert redirected["platform"] == "matrix"
    assert redirected["chat_id"] == ALERTS
    assert redirected["_alert_job"]["_alert_redirect"] is True
    assert redirected["_alert_job"]["_alert_media"] == []
    assert redirected["_alert_job"]["_alert_content"].startswith(PM)
    assert "private body" not in redirected["_alert_job"]["_alert_content"]
    assert "needs attention" in redirected["_alert_job"]["_alert_content"]


def test_cron_policy_load_error_reuses_last_successful_policy(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    policy = _policy()
    monkeypatch.setattr(alert_routing, "load_policy", lambda: policy)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    job = {"id": "job-1", "name": "Disk watch"}
    # A non-redirect target still completes a successful policy load and must
    # leave a last-good in-memory copy for the next call.
    assert cron_routing.route_cron_targets(
        job, [{"platform": "slack", "chat_id": "chat", "thread_id": None}], "private body",
    )[0]["platform"] == "slack"

    def broken_load():
        raise RuntimeError("policy read failed")

    monkeypatch.setattr(alert_routing, "load_policy", broken_load)
    routed = cron_routing.route_cron_targets(
        job, [{"platform": "push", "chat_id": "device", "thread_id": None}], "private body",
    )

    assert len(routed) == 1
    assert routed[0]["chat_id"] == ALERTS
    assert routed[0]["_alert_job"]["_alert_content"].startswith(PM)
    assert "private body" not in routed[0]["_alert_job"]["_alert_content"]


@pytest.mark.parametrize("signature", [(123, 456, 789), (0, 0, 0)])
def test_remember_policy_never_overwrites_newer_file_cache(tmp_path, monkeypatch, signature):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    off_policy = _policy(mode="off")
    alert_routing._POLICY_CACHE[alert_routing._policy_key(path)] = (signature, off_policy)
    monkeypatch.setattr(alert_routing, "load_policy", lambda: _policy(mode="on"))
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")

    cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Disk watch"},
        [{"platform": "slack", "chat_id": "chat", "thread_id": None}], "body",
    )

    assert alert_routing.last_good_policy()["mode"] == "off"


def test_cron_phone_target_is_replaced_by_alerts_target(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    job = {"id": "job-1", "name": "Disk watch"}
    target = {"platform": "push", "chat_id": "device", "thread_id": None}

    routed = cron_routing.route_cron_targets(job, [target], "disk full")

    assert len(routed) == 1
    redirected = routed[0]
    assert redirected["platform"] == "matrix"
    assert redirected["chat_id"] == ALERTS
    assert redirected["_alert_job"]["_alert_redirect"] is True
    assert redirected["_alert_job"]["_alert_media"] == []
    assert redirected["_alert_job"]["_alert_content"].startswith(PM)
    assert redirected["_alert_job"]["_alert_content"].endswith("Redirected from ops, Disk watch")
    metadata = cron_routing.cron_alert_metadata(redirected["_alert_job"], "matrix")
    assert metadata["alert_redirect"] is True
    assert metadata["alert_route_checked"] is True


def test_cron_pm_ops_dm_redirect_dedupes_without_alerts_copy(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    policy = _policy()
    policy["room"] = PM_OPS_DM
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    targets = [
        {"platform": "push", "chat_id": "device-a", "thread_id": None},
        {"platform": "homeassistant", "chat_id": "device-b", "thread_id": None},
    ]

    routed = cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Disk watch"}, targets, "ordinary report",
    )

    assert len(routed) == 1
    assert routed[0]["platform"] == "matrix"
    assert routed[0]["chat_id"] == PM_OPS_DM
    assert all(target["chat_id"] != ALERTS for target in routed)


def test_cron_allowed_job_phone_target_stays_unchanged(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    policy = _policy()
    policy["allowed_jobs"] = ["job-1"]
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    target = {"platform": "homeassistant", "chat_id": "phone", "thread_id": None}

    assert cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Reminder"}, [target], "ordinary report",
    ) == [target]


def test_cron_log_mode_phone_target_stays_and_logs(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path, "log")
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    target = {"platform": "push", "chat_id": "device", "thread_id": None}

    assert cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Disk watch"}, [target], "private body",
    ) == [target]
    lines = path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["rule"] == "cron_push_target"
    assert "private body" not in lines[0]


def test_delivery_payload_applies_only_the_redirect_override():
    from cron.alert_routing import delivery_payload

    target = SimpleNamespace(job={"_alert_content": "pm body", "_alert_media": []})
    job, content, media = delivery_payload(target, "original", ["attachment"])
    assert job is target.job
    assert content == "pm body"
    assert media == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["push", "homeassistant"])
async def test_standalone_cron_push_targets_redirect(tmp_path, monkeypatch, platform):
    from cron.alert_routing import cron_alert_metadata
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$event"

    metadata = cron_alert_metadata({"id": "job-1", "name": "Disk watch"}, platform)
    result = await route_standalone_payload(
        _pconfig(), "device", {"body": "ordinary report", "m.mentions": {}},
        post=post, metadata=metadata,
    )
    assert result == ("$event", None)
    assert sent[0][0] == ALERTS
    assert sent[0][1]["m.mentions"] == {"user_ids": [PM]}
    assert sent[0][1]["body"].endswith("Redirected from default, Disk watch")


@pytest.mark.asyncio
async def test_redirect_metadata_prevents_a_second_redirect(tmp_path, monkeypatch):
    from gateway import alert_routing
    from plugins.platforms.matrix.alert_routing import route_standalone_payload

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    sent = []

    async def post(room_id, content):
        sent.append((room_id, content))
        return "$event"

    result = await route_standalone_payload(
        _pconfig(), ROOM, {"body": f"hello {EVAN}", "m.mentions": {"user_ids": [EVAN]}},
        post=post, metadata={"alert_redirect": True, "alert_route_checked": True},
    )
    assert result is None
    assert sent == []


@pytest.mark.asyncio
async def test_matrix_outer_send_does_not_prechunk_before_routing(monkeypatch):
    from gateway.config import Platform
    from gateway.outbound import send

    calls = []

    async def fake_send(*args, **kwargs):
        calls.append(args[2])
        return {"success": True}

    monkeypatch.setattr(send, "_platform_max_length", lambda _platform: 5)
    monkeypatch.setattr(send, "_standalone_send_policy", lambda _platform: None)
    monkeypatch.setattr(send, "_send_matrix_via_adapter", fake_send)

    result = await send._send_to_platform(
        Platform.MATRIX, SimpleNamespace(enabled=True), "!room:example.org", "abcdefgh",
    )

    assert result["success"] is True
    assert calls == ["abcdefgh"]


@pytest.mark.parametrize("platform", ["push", "homeassistant"])
def test_deliver_result_redirects_phone_target_before_standalone_send(tmp_path, monkeypatch, platform):
    from cron import alert_routing as cron_routing
    from cron import scheduler_delivery as delivery
    from gateway import alert_routing
    from gateway.config import GatewayConfig, Platform, PlatformConfig

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    monkeypatch.delenv("_HERMES_CRON_EXTERNAL_WORKER", raising=False)
    target = {"platform": platform, "chat_id": "device", "thread_id": None}
    monkeypatch.setattr(delivery, "_resolve_delivery_targets", lambda *_args, **_kwargs: [target])
    monkeypatch.setattr(delivery._sched, "load_config", lambda: {"cron": {"wrap_response": False}})
    config = GatewayConfig()
    config.platforms[Platform.MATRIX] = PlatformConfig(
        enabled=True, token="token", extra={"homeserver": "https://matrix.example.org"},
    )
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: config)
    calls = []

    def fake_standalone(t, content, media_files):
        calls.append((t.platform_name, t.chat_id, content, media_files, t.job))
        return {"success": True, "message_id": "$event"}, None

    monkeypatch.setattr(delivery, "_standalone_send", fake_standalone)
    job = {"id": "job-1", "name": "Disk watch", "deliver": platform}

    error = delivery._deliver_result(job, "disk full")

    assert error is None
    assert len(calls) == 1
    platform_name, chat_id, content, media_files, delivered_job = calls[0]
    assert (platform_name, chat_id) == ("matrix", ALERTS)
    assert content.startswith(PM)
    assert content.endswith("Redirected from ops, Disk watch")
    assert media_files == []
    assert delivered_job["_alert_redirect"] is True


@pytest.mark.asyncio
async def test_live_adapter_failure_dict_keeps_partial_receipts(monkeypatch):
    from gateway.config import Platform
    from gateway.outbound import send
    from gateway.platforms.base import SendResult

    partial = SendResult(
        success=False,
        error="matrix unavailable",
        message_id="$event1",
        delivered_message_ids=("$event1",),
        delivery="partial",
        next_chunk_index=1,
        raw_response={
            "delivery": "partial",
            "delivered_message_ids": ["$event1"],
            "partial_overflow": True,
        },
    )

    class Adapter:
        async def send(self, *args, **kwargs):
            return partial

    monkeypatch.setattr(send, "_live_adapter", lambda *args: (object(), Adapter()))
    response = await send._send_via_adapter(
        Platform.MATRIX, SimpleNamespace(enabled=True), ROOM, "body", media_files=[],
    )

    assert response["error"].startswith("Adapter send failed:")
    assert response["delivery"] == "partial"
    assert response["delivered_message_ids"] == ["$event1"]
    assert response["next_chunk_index"] == 1
    assert response["partial_overflow"] is True
    assert "retryable" not in response


def test_delivery_fields_do_not_copy_retryable_without_state():
    from gateway.platforms._shared import send_result_delivery_fields
    from gateway.platforms.base import SendResult

    result = SendResult(success=False, error="timeout", retryable=True)
    fields = send_result_delivery_fields(result)
    assert "retryable" not in fields


@pytest.mark.asyncio
async def test_outbound_matrix_send_carries_cron_routing_metadata(monkeypatch):
    from gateway.config import Platform
    from gateway.outbound import send, senders

    captured = {}

    class Adapter:
        async def send(self, chat_id, message, metadata=None, max_message_length=None):
            captured.update({
                "chat_id": chat_id, "message": message, "metadata": metadata,
                "max_message_length": max_message_length,
            })
            return SimpleNamespace(success=True, message_id="$event")

    monkeypatch.setattr(senders, "_live_adapter", lambda *args, **kwargs: (object(), Adapter()))
    monkeypatch.setattr(send, "_platform_max_length", lambda _platform: 5)
    metadata = {
        "cron": True, "job_id": "job-1", "job_name": "Disk watch",
        "delivery_platform": "matrix", "alert_redirect": True,
        "alert_route_checked": True, "alert_deputy": PM,
    }

    result = await send._send_to_platform(
        Platform.MATRIX, SimpleNamespace(enabled=True), "!room:example.org", "hello",
        routing_metadata=metadata,
    )

    assert result["success"] is True
    assert captured["metadata"]["cron"] is True
    assert captured["metadata"]["job_id"] == "job-1"
    assert captured["metadata"]["alert_redirect"] is True
    assert captured["metadata"]["alert_deputy"] == PM
    assert captured["max_message_length"] is None  # the adapter resolves its own configured limit


def test_cron_redirect_fan_out_is_coalesced_by_alerts_destination(tmp_path, monkeypatch):
    from cron import alert_routing as cron_routing
    from gateway import alert_routing

    path = tmp_path / "state" / "alert-routing.json"
    _write_policy(path)
    monkeypatch.setattr(alert_routing, "policy_file_path", lambda: path)
    monkeypatch.setattr(cron_routing, "current_seat", lambda: "ops")
    targets = [
        {"platform": "push", "chat_id": "device", "thread_id": None},
        {"platform": "homeassistant", "chat_id": "phone", "thread_id": None},
    ]

    routed = cron_routing.route_cron_targets(
        {"id": "job-1", "name": "Disk watch"}, targets, "disk full",
    )

    assert len(routed) == 1
    assert routed[0]["platform"] == "matrix"
    assert routed[0]["chat_id"] == ALERTS
    assert routed[0]["thread_id"] is None
