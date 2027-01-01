"""Contract tests for the pm-first outgoing alert decision."""

from __future__ import annotations

import pytest

EVAN = "@evan:llmbox.tail291e4.ts.net"
PM = "@pm:llmbox.tail291e4.ts.net"
ALERTS = "!gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o"
OPS = "@ops:llmbox.tail291e4.ts.net"


def _policy(**changes):
    policy = {
        "version": 1,
        "mode": "on",
        "protected": [EVAN],
        "deputy": PM,
        "room": ALERTS,
        "exempt_seats": ["pm", "libby"],
        "redact_body_seats": ["bones"],
        "allowed_jobs": [],
    }
    policy.update(changes)
    return policy


def _origin(**changes):
    origin = {
        "kind": "agent_turn",
        "actor_id": OPS,
        "chat_id": "!origin:llmbox.tail291e4.ts.net",
        "cron": False,
    }
    origin.update(changes)
    return origin


def _room(**changes):
    room = {
        "id": "!room:llmbox.tail291e4.ts.net",
        "member_ids": [OPS, "@alice:llmbox.tail291e4.ts.net"],
        "member_count": 2,
    }
    room.update(changes)
    return room


def _decide(policy, seat="ops", origin=None, room=None, content="hello"):
    from gateway.alert_routing import decide_alert_route

    return decide_alert_route(
        policy,
        seat,
        _origin() if origin is None else origin,
        _room() if room is None else room,
        content,
    )


@pytest.mark.parametrize(
    ("seat", "origin", "room", "content", "expected", "rule"),
    [
        ("pm", None, None, EVAN, "send", "exempt_seat"),
        ("libby", None, None, EVAN, "send", "exempt_seat"),
        (
            "ops",
            _origin(actor_id=EVAN, chat_id="!room:llmbox.tail291e4.ts.net"),
            None,
            "reply",
            "send",
            "evan_turn_same_room",
        ),
        (
            "ops",
            _origin(actor_id=EVAN, chat_id="!elsewhere:llmbox.tail291e4.ts.net"),
            None,
            EVAN,
            "redirect",
            "protected_mention",
        ),
        ("ops", _origin(exec_approval=True), None, EVAN, "send", "exec_approval"),
        ("ops", _origin(kanban_notice=True), None, EVAN, "send", "kanban_notice"),
        (
            "ops",
            _origin(requests_room=True),
            _room(id="!requests:llmbox.tail291e4.ts.net"),
            EVAN,
            "send",
            "requests_room",
        ),
        (
            "ops",
            _origin(requests_room=True, cron=True, kind="cron", job_id="job-1"),
            _room(id="!requests:llmbox.tail291e4.ts.net"),
            EVAN,
            "redirect",
            "protected_mention",
        ),
        (
            "ops",
            _origin(cron=True, kind="cron", job_id="allowed"),
            None,
            EVAN,
            "send",
            "allowed_job",
        ),
        (
            "ops",
            _origin(cron=True, kind="cron", job_id="blocked"),
            None,
            EVAN,
            "redirect",
            "protected_mention",
        ),
        ("ops", None, None, "ordinary report", "send", "no_notification"),
        ("ops", None, None, f"please see {EVAN}", "redirect", "protected_mention"),
        (
            "ops",
            None,
            None,
            {"body": "hello", "m.mentions": {"user_ids": [EVAN]}},
            "redirect",
            "protected_mention",
        ),
        (
            "ops",
            None,
            None,
            {"body": "hello", "m.mentions": {"user_ids": ["@evan"]}},
            "redirect",
            "protected_mention",
        ),
        (
            "ops",
            None,
            None,
            {"body": "hello", "formatted_body": '<a href="https://matrix.to/#/@evan:llmbox.tail291e4.ts.net">Evan</a>'},
            "redirect",
            "protected_mention",
        ),
        ("ops", None, None, "@room stand up", "redirect", "room_mention"),
        (
            "ops",
            None,
            None,
            {"body": "stand up", "m.mentions": {"room": True}},
            "redirect",
            "room_mention",
        ),
        (
            "ops",
            None,
            _room(member_ids=[OPS, EVAN], member_count=2),
            "ordinary report",
            "redirect",
            "two_person_room",
        ),
        (
            "ops",
            _origin(cron=True, kind="cron", delivery_platform="push"),
            None,
            "ordinary report",
            "redirect",
            "cron_push_target",
        ),
        (
            "ops",
            _origin(cron=True, kind="cron", delivery_platform="homeassistant"),
            None,
            "ordinary report",
            "redirect",
            "cron_push_target",
        ),
        (
            "ops",
            _origin(cron=True, kind="cron", job_id="allowed", delivery_platform="push"),
            None,
            "ordinary report",
            "send",
            "allowed_job",
        ),
        ("ops", _origin(redirect=True), None, EVAN, "send", "redirect_guard"),
        ("ops", None, None, "evan", "redirect", "missing_mentions_bare_name"),
        (
            "ops",
            None,
            None,
            {"body": "evan", "m.mentions": {}},
            "send",
            "no_notification",
        ),
    ],
)
def test_decision_table(seat, origin, room, content, expected, rule):
    from gateway.alert_routing import route_rule

    policy = _policy(allowed_jobs=["allowed"])
    assert _decide(policy, seat, origin, room, content) == expected
    assert route_rule(policy, seat, _origin() if origin is None else origin, _room() if room is None else room, content) == rule


@pytest.mark.parametrize(
    "text",
    [
        "@evan:other.example.org",
        "@evan.foo:other.example.org",
        "@evan_foo",
        "@evan_",
        "@evan=",
        "@evan=foo",
        "@evan=:other.example.org",
        "@evan=foo:other.example.org",
        "@evan.:other.example.org",
        "@evan::other.example.org",
        "@evan+foo",
        "@evan%3Dfoo",
        "@evan%3Dfoo%3Aother.example.org",
        "@evan%5Ffoo",
        "@evan%2Efoo",
        "@evan%2Dfoo",
        "@evan%2Bfoo",
        "@evan%20foo",
        f"{EVAN}%20foo",
        "@evan#1234",
        "@evan#foo",
        f"{EVAN}#1234",
        f"{EVAN}#foo",
        "https://example.org/?q=@evan%3Dfoo%3Aother.example.org",
        f"{EVAN}%3Dfoo",
        "%40evan%3Dfoo%3Aother.example.org",
        "@evanさん",
        f"{EVAN}さん",
        f"__{EVAN}_",
        "__@evan_",
        "@evan_:other.example.org",
        "_@evan_.foo",
        "https://matrix.to/#/@evan:other.example.org",
        "https://matrix.to/#/%40evan%3Aother.example.org",
        "<https://matrix.to/#/%40evan%3Aother.example.org>",
    ],
)
def test_other_matrix_users_are_not_protected_or_neutralized(text):
    from gateway.alert_routing import build_redirect_content, route_rule

    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    assert route_rule(_policy(), "ops", _origin(), _room(), content) == "no_notification"
    redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)
    assert text in redirected["body"]


def test_equals_in_other_localpart_is_not_evan_or_neutralized():
    from gateway.alert_routing import build_redirect_content, evaluate_alert_route

    other = "@evan=foo:other.example.org"
    content = {
        "body": "hello @evan=foo",
        "formatted_body": "hello @evan=foo",
        "m.mentions": {"user_ids": [other]},
    }
    assert evaluate_alert_route(
        _policy(), "ops", _origin(), _room(), content
    ) == ("send", "no_notification")
    redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)
    assert "hello @evan=foo" in redirected["body"]


@pytest.mark.parametrize("suffix", [".evil", ":8080"])
@pytest.mark.parametrize("protected_form", ["raw", "encoded"])
def test_redirect_preserves_encoded_other_mxid_sharing_evan_prefix(suffix, protected_form):
    from urllib.parse import quote

    from gateway.alert_routing import build_redirect_content, evaluate_alert_route

    protected_text = EVAN if protected_form == "raw" else quote(EVAN, safe="")
    other_text = quote(EVAN + suffix, safe="")
    text = f"{protected_text} {other_text}"
    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    assert evaluate_alert_route(
        _policy(), "ops", _origin(), _room(), content
    ) == ("redirect", "protected_mention")

    redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)

    assert redirected["body"].splitlines()[1] == f"Evan {other_text}"
    assert redirected["m.mentions"] == {"user_ids": [PM]}


@pytest.mark.parametrize("text", [
    "hello @room=foo",
    "hello @room+foo",
    "hello @room/foo",
    "hello @room?foo",
    "hello @room#foo",
    "hello @room%foo",
    "hello @room&foo",
    "hello @room_foo",
    "hello @room.foo",
    "hello @room:foo",
    "hello @room-foo",
])
def test_longer_room_handles_are_not_room_mentions_or_neutralized(text):
    from gateway.alert_routing import build_redirect_content, route_rule

    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    assert route_rule(_policy(), "ops", _origin(), _room(), content) == "no_notification"
    redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)
    assert text in redirected["body"]


@pytest.mark.parametrize("text", ["@room stand up", "hello @room?", "hello @room!", "Deploy failed, @room?!"])
def test_real_room_mentions_remain_protected(text):
    from gateway.alert_routing import route_rule

    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    assert route_rule(_policy(), "ops", _origin(), _room(), content) == "room_mention"


@pytest.mark.parametrize(
    "text",
    [
        EVAN,
        "@evan",
        "_@evan_",
        "__@evan__",
        "___@evan___",
        "_@evan_.",
        f"https://matrix.to/#/{EVAN}",
        f"_{EVAN}_",
        f"__{EVAN}__",
        f"___{EVAN}___",
        "https://matrix.to/#/%40evan%3Allmbox.tail291e4.ts.net",
        "<https://matrix.to/#/%40evan%3Allmbox.tail291e4.ts.net>",
        "https://example.org/?q=@evan%3Allmbox.tail291e4.ts.net",
        "https://example.org/?q=%40evan:llmbox.tail291e4.ts.net",
        "https://example.org/?q=@evan:llmbox.tail291e4.ts.net&view=full",
        "https://example.org/?q=@evan:llmbox.tail291e4.ts.net&foo",
        "%40evan:llmbox.tail291e4.ts.net",
        "@evan%3Allmbox.tail291e4.ts.net",
        f"{EVAN}%20",
        "@evan%20",
        f"{EVAN}%20!",
        "@evan%20!",
        "https://matrix.to/#/@evan",
        "https://matrix.to/#/%40evan",
    ],
)
def test_evan_recipient_forms_remain_protected(text):
    from gateway.alert_routing import route_rule

    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    assert route_rule(_policy(), "ops", _origin(), _room(), content) == "protected_mention"


def test_redirect_neutralization_preserves_emphasis_delimiters():
    from gateway.alert_routing import build_redirect_content

    for text, expected in (("_@evan_", "_Evan_"), ("_@evan_.", "_Evan_.")):
        content = {"body": text, "formatted_body": text, "m.mentions": {}}
        redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)
        assert expected in redirected["body"]


def test_angle_bracket_redirect_preserves_closing_delimiter():
    from gateway.alert_routing import build_redirect_content

    text = "<https://matrix.to/#/%40evan%3Allmbox.tail291e4.ts.net>"
    content = {"body": text, "formatted_body": text, "m.mentions": {}}
    redirected = build_redirect_content(_policy(), "ops", _origin(), _room(), content)
    assert "<https://matrix.to/#/Evan>" in redirected["body"]


def test_mode_off_is_send_even_for_evan():
    assert _decide(_policy(mode="off"), content=EVAN) == "send"


def test_redirect_content_has_only_pm_mention_and_neutralizes_evan():
    from gateway.alert_routing import build_redirect_content

    content = build_redirect_content(
        _policy(),
        "ops",
        _origin(job_id="job-1", job_name="Disk watch"),
        _room(),
        {"body": f"Disk full for {EVAN}\n@room\n@ops:llmbox.tail291e4.ts.net", "m.mentions": {"user_ids": [EVAN]}},
    )
    assert content["body"].splitlines()[0] == PM
    assert EVAN not in content["body"]
    assert "@room" not in content["body"]
    assert content["body"].endswith("Redirected from ops, Disk watch")
    assert content["m.mentions"] == {"user_ids": [PM]}


def test_bones_redirect_never_contains_original_body():
    from gateway.alert_routing import build_redirect_content

    content = build_redirect_content(
        _policy(),
        "bones",
        _origin(job_id="job-1", job_name="Health watch"),
        _room(),
        {"body": "private medication details", "m.mentions": {"user_ids": [EVAN]}},
    )
    assert "private medication details" not in content["body"]
    assert "bones" in content["body"]
    assert "Health watch" in content["body"]
    assert "needs attention" in content["body"]
    assert content["m.mentions"] == {"user_ids": [PM]}
