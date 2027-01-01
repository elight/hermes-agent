"""Shared-root policy loading and body-free audit log tests."""

from __future__ import annotations

import json
import logging

from gateway.alert_routing import load_policy, record_log_decision

EVAN = "@evan:llmbox.tail291e4.ts.net"
PM = "@pm:llmbox.tail291e4.ts.net"
ALERTS = "!alerts:example.org"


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


def test_missing_policy_is_off(tmp_path):
    assert load_policy(tmp_path / "state" / "alert-routing.json")["mode"] == "off"


def test_policy_reloads_and_broken_file_keeps_last_good(tmp_path, caplog):
    path = tmp_path / "state" / "alert-routing.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_policy("log")), encoding="utf-8")
    assert load_policy(path)["mode"] == "log"
    path.write_text(json.dumps(_policy("on")), encoding="utf-8")
    assert load_policy(path)["mode"] == "on"
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert load_policy(path)["mode"] == "on"
    assert "alert-routing.json" in caplog.text


def test_log_record_has_metadata_but_no_message_body(tmp_path):
    path = tmp_path / "state" / "alert-routing.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_policy("log")), encoding="utf-8")
    policy = load_policy(path)
    record_log_decision(
        policy,
        "ops",
        {"job_id": "job-1", "job_name": "Disk watch"},
        {"id": "!room:example.org"},
        "protected_mention",
        path=path,
    )
    lines = path.with_name("alert-routing.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record == {
        "seat": "ops",
        "job": "Disk watch",
        "room": "!room:example.org",
        "rule": "protected_mention",
    }
    assert "private body" not in lines[0]
