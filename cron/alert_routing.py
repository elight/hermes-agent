"""Cron-specific inputs and target routing for outgoing alerts."""

from __future__ import annotations

import logging
from typing import Any

from gateway import alert_routing as routing

logger = logging.getLogger(__name__)
_REDIRECT_PLATFORMS = frozenset({"push", "homeassistant"})


def _redact_job_name(value: str) -> str:
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(value, force=True)
    except Exception:  # health: allow BLE001 -- metadata redaction must fail closed
        logger.warning("Could not redact cron alert job name", exc_info=True)
        return "[REDACTED - redaction failed]"


def cron_alert_metadata(job: dict, platform_name: str) -> dict:
    """Return explicit cron identity; never infer it from ambient session variables."""
    metadata = {
        "job_id": str(job.get("id") or ""),
        "job_name": _redact_job_name(str(job.get("name") or "")),
        "cron": True,
        "delivery_platform": str(platform_name).lower(),
    }
    if job.get("_alert_redirect"):
        metadata.update({
            "alert_redirect": True,
            "alert_route_checked": True,
            "alert_deputy": str(job.get("_alert_deputy") or ""),
        })
    return metadata


def current_seat() -> str:
    """Resolve the cron owner's profile without reading another session's identity."""
    from cron.execution_identity import current_cron_execution

    execution = current_cron_execution()
    if execution is not None:
        return execution.profile
    from hermes_cli.profiles import current_profile_name

    return current_profile_name("default") or "default"


def delivery_payload(t: Any, content: str, media_files: list) -> tuple[dict, str, list]:
    """Apply a per-target redirect payload while preserving the normal job defaults."""
    job = t.job
    return job, job.get("_alert_content", content), job.get("_alert_media", media_files)


def _record_log(policy: dict, seat: str, origin: dict, room: dict, rule: str) -> None:
    try:
        routing.record_log_decision(policy, seat, origin, room, rule)
    except Exception as error:  # health: allow BLE001 -- an audit failure must not suppress cron delivery
        logger.error("Could not write cron alert routing log: %s", error, exc_info=True)


def route_cron_targets(job: dict, targets: list[dict], content: str) -> list[dict]:
    """Replace phone/Home Assistant targets with ALERTS only when the policy requires it."""
    if job.get("_alert_redirect"):
        return targets
    policy = routing._off_policy()
    seat = "unknown"
    setup_error = None
    policy_loaded = False
    try:
        policy = routing.load_policy()
        policy_loaded = True
        routing.remember_policy(policy)
        if str(policy.get("mode", "off")).lower() == "off":
            return targets
        seat = current_seat()
    except Exception as error:  # health: allow BLE001 -- setup failure uses the pm fallback
        setup_error = error
        logger.error("Cron alert routing setup failed: %s", error, exc_info=True)
        if not policy_loaded:
            try:
                policy = routing.last_good_policy()
            except Exception:  # health: allow BLE001 -- no cached destination is safer than losing the alert
                policy = routing._off_policy()
        seat = "unknown"
    routed = []
    for target in targets:
        platform = str(target.get("platform") or "").lower()
        if platform not in _REDIRECT_PLATFORMS:
            routed.append(target)
            continue
        origin = cron_alert_metadata(job, platform)
        room = {"id": str(target.get("chat_id") or ""), "member_ids": []}
        payload = {"body": content, "m.mentions": {}}
        if setup_error is not None:
            action, rule = routing.REDIRECT, "check_error"
        else:
            try:
                action, rule = routing.evaluate_alert_route(policy, seat, origin, room, payload)
            except Exception as error:  # health: allow BLE001 -- a check error must redirect to pm, never lose the payload
                action, rule = routing.REDIRECT, "check_error"
                logger.error("Cron alert routing check failed: %s", error, exc_info=True)
        if action == routing.SEND:
            routed.append(target)
            continue
        if str(policy.get("mode", "off")).lower() == "log":
            _record_log(policy, seat, origin, room, rule)
            routed.append(target)
            continue
        try:
            redirected = routing.build_redirect_content(
                policy, seat, origin, room, payload, force_redact=setup_error is not None,
            )
        except Exception as error:  # health: allow BLE001 -- formatting failure uses a body-free redirect
            logger.error("Cron alert redirect formatting failed: %s", error, exc_info=True)
            redirected = routing.build_redirect_content(
                policy, seat, origin, room, payload, force_redact=True,
            )
        alert_job = dict(job)
        alert_job.update({
            "_alert_content": redirected["body"],
            "_alert_media": [],
            "_alert_redirect": True,
            "_alert_deputy": str(policy.get("deputy") or ""),
        })
        if not policy.get("room") or not policy.get("deputy"):
            routing.record_undelivered(
                policy, seat, origin, room, redirected, "missing redirect destination", rule=rule,
            )
            routed.append({**target, "platform": "matrix", "chat_id": "", "_alert_job": alert_job})
            continue
        routed.append({
            **target,
            "platform": "matrix",
            "chat_id": policy["room"],
            "thread_id": None,
            "_alert_job": alert_job,
            "_resolved_from": "alert_redirect",
        })
    deduped = []
    seen_redirects = set()
    for target in routed:
        if target.get("_resolved_from") == "alert_redirect":
            destination = (
                str(target.get("platform") or "").lower(),
                str(target.get("chat_id") or ""),
                target.get("thread_id"),
            )
            if destination in seen_redirects:
                continue
            seen_redirects.add(destination)
        deduped.append(target)
    return deduped
