"""Matrix-specific glue for the pure alert-routing policy."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from gateway import alert_routing as routing
from gateway.platforms.base import SendResult


class AlertRoutingError(RuntimeError):
    """A redirect or its fallback could not be delivered."""


def _seat(adapter) -> str:
    owner = getattr(adapter, "_owner_profile", None)
    if owner:
        return str(owner)
    from gateway.session_context import bound_session_env
    profile = bound_session_env("HERMES_SESSION_PROFILE")
    if profile:
        return profile
    from hermes_constants import get_hermes_home, profile_name_for_home
    return profile_name_for_home(get_hermes_home()) or "default"


def _origin(adapter, room_id: str, metadata: dict) -> dict:
    from gateway.session_context import bound_session_env

    session_chat = bound_session_env("HERMES_SESSION_CHAT_ID")
    cron_session = bool(bound_session_env("HERMES_CRON_SESSION"))
    job_id = str(metadata.get("job_id") or metadata.get("cron_job_id") or "")
    cron = cron_session or bool(job_id)
    actor = bound_session_env("HERMES_SESSION_ACTOR_ID") or bound_session_env("HERMES_SESSION_USER_ID")
    return {
        "kind": "cron" if cron else ("agent_turn" if session_chat else "standalone"),
        "actor_id": actor,
        "chat_id": session_chat,
        "cron": cron,
        "job_id": job_id,
        "job_name": str(metadata.get("job_name") or ""),
        "delivery_platform": str(metadata.get("platform") or getattr(adapter.platform, "value", "matrix")),
        "exec_approval": bool(metadata.get("is_approval_prompt") or metadata.get("exec_approval")),
        "kanban_notice": bool(metadata.get("kanban_notice")),
        "requests_room": str(room_id) == str(getattr(adapter, "_requests_room_id", "") or ""),
        "redirect": bool(metadata.get("alert_redirect") or metadata.get("redirect")),
    }


async def _room_context(adapter, room_id: str) -> dict:
    room = {"id": str(room_id), "member_ids": [], "is_requests": False}
    try:
        identity = await adapter._resolve_room_identity(str(room_id))
        room["member_count"] = getattr(identity, "joined_member_count", None)
    except Exception:
        identity = None
    try:
        room["member_ids"] = list(await adapter._get_room_member_ids(str(room_id)) or [])
        if room["member_ids"]:
            room["member_count"] = len(room["member_ids"])
    except Exception:
        pass
    room["is_requests"] = str(room_id) == str(getattr(adapter, "_requests_room_id", "") or "")
    if str(room_id) in routing._protected_ids(routing.load_policy()):
        room["with_protected"] = True
        room["member_count"] = 2
    return room


async def _send_redirect(adapter, policy: dict, seat: str, origin: dict, room: dict,
                         original, redirected: dict, *, rule: str = "redirect") -> SendResult:
    last_error = "matrix send failed"
    for _attempt in range(2):
        try:
            result = await adapter.send(
                policy["room"],
                redirected["body"],
                metadata={
                    "alert_redirect": True,
                    "alert_deputy": policy["deputy"],
                    "notify": True,
                    "job_id": origin.get("job_id", ""),
                    "job_name": origin.get("job_name", ""),
                },
            )
            if result.success:
                return result
            last_error = result.error or last_error
        except Exception as error:  # the second attempt is the one retry allowed
            last_error = str(error)
    routing.record_undelivered(policy, seat, origin, room, redirected, last_error, rule=rule)
    return SendResult(success=False, error=f"alert redirect failed: {last_error}")


async def _fallback(adapter, policy: dict, seat: str, origin: dict, room: dict,
                    original, error: Exception) -> SendResult:
    try:
        redirected = routing.build_redirect_content(policy, seat, origin, room, original)
        return await _send_redirect(
            adapter, policy, seat, origin, room, original, redirected, rule="check_error")
    except Exception as fallback_error:
        routing.record_undelivered(policy, seat, origin, room, original, fallback_error, rule="check_error")
        return SendResult(success=False, error=f"alert routing check failed: {error}; {fallback_error}")


async def route_adapter_message(adapter, room_id: str, content: dict, metadata=None):
    """Return a redirect result, or None when the original send should proceed."""
    content.setdefault("m.mentions", {})
    if metadata and metadata.get("alert_route_checked"):
        return None
    policy = routing.load_policy()
    if str(policy.get("mode", "off")).lower() == "off":
        return None
    metadata = dict(metadata or {})
    seat = _seat(adapter)
    origin = _origin(adapter, str(room_id), metadata)
    if origin["redirect"]:
        return None
    room = await _room_context(adapter, str(room_id))
    try:
        action, rule = routing.evaluate_alert_route(policy, seat, origin, room, content)
    except Exception as error:
        return await _fallback(adapter, policy, seat, origin, room, content, error)
    if action == routing.SEND:
        if str(policy.get("mode", "off")).lower() == "log":
            try:
                routing.record_log_decision(policy, seat, origin, room, rule)
            except Exception as error:
                # Audit failure must not suppress the original message.
                import logging
                logging.getLogger(__name__).error("Could not write alert routing log: %s", error)
        return None
    try:
        redirected = routing.build_redirect_content(policy, seat, origin, room, content)
    except Exception as error:
        return await _fallback(adapter, policy, seat, origin, room, content, error)
    return await _send_redirect(adapter, policy, seat, origin, room, content, redirected)


def _standalone_origin(pconfig, room_id: str) -> tuple[str, dict]:
    from gateway.session_context import bound_session_env
    from hermes_constants import get_hermes_home, profile_name_for_home

    session_chat = bound_session_env("HERMES_SESSION_CHAT_ID")
    cron = bool(bound_session_env("HERMES_CRON_SESSION"))
    actor = bound_session_env("HERMES_SESSION_ACTOR_ID") or bound_session_env("HERMES_SESSION_USER_ID")
    seat = bound_session_env("HERMES_SESSION_PROFILE") or profile_name_for_home(get_hermes_home()) or "default"
    extra = getattr(pconfig, "extra", {}) or {}
    requests_room = str(extra.get("requests_room_id") or "")
    return seat, {
        "kind": "cron" if cron else ("agent_turn" if session_chat else "standalone"),
        "actor_id": actor,
        "chat_id": session_chat,
        "cron": cron,
        "delivery_platform": "matrix",
        "requests_room": bool(requests_room and str(room_id) == requests_room),
        "redirect": False,
    }


async def _post_standalone(pconfig, room_id: str, content: dict) -> str:
    """Small HTTP sender used only for a redirected standalone payload."""
    import aiohttp
    from gateway.platforms._shared import get_scoped_secret
    from gateway.platforms.base import gateway_trust_env

    extra = getattr(pconfig, "extra", {}) or {}
    homeserver = str(extra.get("homeserver") or "").rstrip("/")
    token = str(getattr(pconfig, "token", None) or get_scoped_secret("MATRIX_ACCESS_TOKEN", ""))
    if not homeserver or not token:
        raise RuntimeError("standalone Matrix credentials are missing")
    url = (f"{homeserver}/_matrix/client/v3/rooms/{quote(str(room_id), safe='')}"
           f"/send/m.room.message/{quote('alert-redirect', safe='')}")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), trust_env=gateway_trust_env()) as session:
        async with session.put(url, headers=headers, json=content) as response:
            if response.status not in (200, 201):
                raise RuntimeError(f"Matrix redirect returned HTTP {response.status}")
            data = await response.json()
            return str(data.get("event_id") or "")


async def route_standalone_payload(pconfig, room_id: str, payload: dict, post=None):
    """Route one standalone payload; return ``(event_id, error)`` or None to use the normal lane."""
    payload.setdefault("m.mentions", {})
    policy = routing.load_policy()
    if str(policy.get("mode", "off")).lower() == "off":
        return None
    seat, origin = _standalone_origin(pconfig, str(room_id))
    protected = routing._protected_ids(policy)
    room = {"id": str(room_id), "member_ids": []}
    if str(room_id) in protected:
        room.update({"with_protected": True, "member_count": 2})
    try:
        action, rule = routing.evaluate_alert_route(policy, seat, origin, room, payload)
    except Exception as error:
        action, rule = routing.REDIRECT, "check_error"
    if action == routing.SEND:
        if str(policy.get("mode", "off")).lower() == "log":
            routing.record_log_decision(policy, seat, origin, room, rule)
        return None
    try:
        redirected = routing.build_redirect_content(policy, seat, origin, room, payload)
    except Exception:
        redirected = {
            "msgtype": "m.text",
            "body": f"{policy['deputy']}\n{seat} needs attention\nRedirected from {seat}, {room_id}",
            "m.mentions": {"user_ids": [policy["deputy"]]},
        }
    sender = post or (lambda target, content: _post_standalone(pconfig, target, content))
    last_error = "matrix send failed"
    for _attempt in range(2):
        try:
            event_id = await sender(policy["room"], redirected)
            return event_id, None
        except Exception as error:
            last_error = str(error)
    routing.record_undelivered(policy, seat, origin, room, redirected, last_error, rule=rule)
    return None, f"alert redirect failed: {last_error}"
