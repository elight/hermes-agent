"""Matrix-specific glue for the pure alert-routing policy."""

from __future__ import annotations

import inspect
import logging
import os
import time
from typing import Any
from urllib.parse import quote

from gateway import alert_routing as routing
from gateway.platforms.base import SendResult

logger = logging.getLogger(__name__)


class AlertRoutingError(RuntimeError):
    """A redirect or its fallback could not be delivered."""


def _flag(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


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

    metadata = metadata or {}
    session_chat = bound_session_env("HERMES_SESSION_CHAT_ID")
    cron_session = bound_session_env("HERMES_CRON_SESSION")
    job_id = str(metadata.get("job_id") or metadata.get("cron_job_id") or "")
    cron = _flag(cron_session) or _flag(metadata.get("cron")) or bool(job_id)
    actor = bound_session_env("HERMES_SESSION_ACTOR_ID") or bound_session_env("HERMES_SESSION_USER_ID")
    requests_id = str(getattr(adapter, "_requests_room_id", "") or "")
    return {
        "kind": "cron" if cron else ("agent_turn" if session_chat else "standalone"),
        "actor_id": actor,
        "chat_id": session_chat,
        "cron": cron,
        "job_id": job_id,
        "job_name": str(metadata.get("job_name") or ""),
        "delivery_platform": str(
            metadata.get("delivery_platform") or metadata.get("platform")
            or getattr(adapter.platform, "value", "matrix")
        ).lower(),
        "exec_approval": bool(metadata.get("is_approval_prompt") or metadata.get("exec_approval")),
        "kanban_notice": bool(metadata.get("kanban_notice")),
        "requests_room": bool(metadata.get("requests_room")) or (bool(requests_id) and str(room_id) == requests_id),
        "redirect": bool(metadata.get("alert_redirect") or metadata.get("redirect")),
    }


def _base_room_context(adapter, room_id: str, policy: dict) -> dict:
    room = {
        "id": str(room_id),
        "member_ids": [],
        "membership_read": False,
        "is_requests": str(room_id) == str(getattr(adapter, "_requests_room_id", "") or ""),
    }
    if str(room_id) in routing._protected_ids(policy):
        room.update({"with_protected": True, "member_count": 2})
    return room


def _validated_membership(room: dict) -> dict | None:
    """Return normalized room context only when membership is provable enough to route."""
    members = routing._room_members(room)
    raw_count = routing._room_value(room, "member_count", "joined_member_count", default=None)
    try:
        count = int(raw_count) if raw_count not in (None, "") else None
    except (TypeError, ValueError):
        return None
    read = routing._room_value(room, "membership_read", default=None)
    if read is None:
        read = any(key in room for key in ("member_ids", "members", "joined_members"))
    raw_members = routing._room_value(room, "member_ids", "members", "joined_members", default=None)
    if any(key in room for key in ("member_ids", "members", "joined_members")) and raw_members is None:
        return None
    if read:
        if count is not None and count != len(members):
            return None
        return {
            **room, "member_ids": members, "member_count": len(members), "membership_read": True,
        }
    if room.get("chat_type") == "dm":
        return None
    if count is not None and count > 2:
        return {**room, "member_ids": [], "member_count": count}
    return None


async def _room_context(adapter, room_id: str, policy: dict) -> dict:
    room = _base_room_context(adapter, room_id, policy)
    resolver = getattr(adapter, "_resolve_room_identity", None)
    if callable(resolver):
        identity = await resolver(str(room_id))
        room["member_count"] = getattr(identity, "joined_member_count", None)
        if getattr(identity, "chat_type", None) == "dm":
            room["chat_type"] = "dm"
    member_resolver = getattr(adapter, "_get_room_member_ids", None)
    if callable(member_resolver):
        members = await member_resolver(str(room_id))
        if members is not None:
            room["member_ids"] = list(members)
            room["membership_read"] = True
            if room.get("member_count") is None:
                room["member_count"] = len(room["member_ids"])
    return room


def _result_ok(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("success", True)) and not result.get("error")
    if hasattr(result, "success"):
        return bool(result.success)
    return result is not None


def _result_error(result: Any) -> str:
    if isinstance(result, dict):
        return str(result.get("error") or "matrix send failed")
    return str(getattr(result, "error", None) or "matrix send failed")


def _preserve_undelivered(policy, seat, origin, room, content, error, rule):
    try:
        routing.record_undelivered(policy, seat, origin, room, content, error, rule=rule)
    except Exception as record_error:  # health: allow BLE001 -- a failed audit write must not hide the original failure
        logger.error("Could not preserve undelivered alert: %s", record_error, exc_info=True)


async def _retry_send(send_one, policy, seat, origin, room, content, *, rule: str):
    last_error = "matrix send failed"
    last_result = None
    for _attempt in range(2):
        try:
            result = await send_one()
            last_result = result
            if _result_ok(result):
                return result, None
            last_error = _result_error(result)
        except Exception as error:  # health: allow BLE001 -- the redirect contract retries any sender failure once
            last_error = str(error)
            logger.warning("Matrix alert redirect attempt failed: %s", last_error, exc_info=True)
    _preserve_undelivered(policy, seat, origin, room, content, last_error, rule)
    return last_result, f"alert redirect failed: {last_error}"


def _generic_redirect(policy: dict, seat: str, origin: dict, room: dict) -> dict:
    deputy = str(policy.get("deputy") or "")
    source = str(origin.get("job_name") or origin.get("job_id") or room.get("id") or "unknown")
    return {
        "msgtype": "m.text",
        "body": f"{deputy}\n{seat} {source} needs attention\nRedirected from {seat}, {source}",
        "m.mentions": {"user_ids": [deputy] if deputy else []},
    }


def _remember_redirect(adapter, room: dict, policy: dict, seat: str, origin: dict, result) -> None:
    """Remember where a redirected event lives so a later stream edit can replace it."""
    if result is None or not getattr(result, "success", False):
        return
    mapping = getattr(adapter, "_alert_redirect_events", None)
    if mapping is None:
        mapping = {}
        adapter._alert_redirect_events = mapping
    continuation_ids = [
        str(value) for value in (getattr(result, "continuation_message_ids", ()) or ())
        if value is not None
    ]
    primary_id = getattr(result, "message_id", None)
    event_ids = [*continuation_ids]
    if primary_id is not None:
        event_ids.append(str(primary_id))
    raw = getattr(result, "raw_response", None)
    if isinstance(raw, dict):
        for key in ("message_ids", "delivered_message_ids"):
            for event_id in raw.get(key) or ():
                if event_id is not None and str(event_id) not in event_ids:
                    event_ids.append(str(event_id))
    ids = list(dict.fromkeys(event_ids))
    context = {
        "room": str(policy["room"]),
        "deputy": str(policy["deputy"]),
        "policy": policy,
        "seat": seat,
        "origin": origin,
        "source_room": room,
        "event_ids": ids,
    }
    for event_id in ids:
        mapping[(str(room.get("id") or ""), str(event_id))] = context
    # Bounded best-effort edit context; normal sends never depend on this map.
    while len(mapping) > 512:
        mapping.pop(next(iter(mapping)))


async def _send_redirect(adapter, policy: dict, seat: str, origin: dict, room: dict,
                         original, redirected: dict, *, rule: str = "redirect") -> SendResult:
    if not policy.get("room") or not policy.get("deputy"):
        _preserve_undelivered(policy, seat, origin, room, redirected, "missing redirect destination", rule)
        return SendResult(success=False, error="alert redirect failed: missing redirect destination")

    redirect_state = {
        "next_index": 0,
        "delivered_ids": [],
        "ambiguous": False,
        "txn_prefix": f"hermes_alert_{int(time.time() * 1000)}_{os.urandom(4).hex()}",
    }

    async def send_one():
        result = await adapter.send(
            policy["room"],
            redirected["body"],
            metadata={
                "alert_redirect": True,
                "alert_route_checked": True,
                "alert_deputy": policy["deputy"],
                "alert_txn_prefix": redirect_state["txn_prefix"],
                "alert_resume_index": redirect_state["next_index"],
                "alert_delivered_ids": list(redirect_state["delivered_ids"]),
                "alert_ambiguous": redirect_state["ambiguous"],
                "notify": True,
                "job_id": origin.get("job_id", ""),
                "job_name": origin.get("job_name", ""),
            },
        )
        if isinstance(result, SendResult):
            delivered = getattr(result, "delivered_message_ids", None)
            if delivered is not None:
                redirect_state["delivered_ids"] = [str(value) for value in delivered]
            next_index = getattr(result, "next_chunk_index", None)
            if next_index is not None:
                redirect_state["next_index"] = int(next_index)
            raw = getattr(result, "raw_response", None)
            redirect_state["ambiguous"] = redirect_state["ambiguous"] or bool(
                getattr(result, "delivery", None) == "uncertain"
                or (isinstance(raw, dict) and raw.get("ambiguous"))
            )
        return result

    result, error = await _retry_send(
        send_one, policy, seat, origin, room, redirected, rule=rule,
    )
    if error:
        if not isinstance(result, SendResult):
            result = SendResult(
                success=False, error=error,
                raw_response=result if isinstance(result, dict) else None,
            )
        from plugins.platforms.matrix.adapter import _with_redirect_provenance
        return _with_redirect_provenance(result, policy["room"])
    if result is not None:
        from plugins.platforms.matrix.adapter import _with_redirect_provenance
        result = _with_redirect_provenance(result, policy["room"])
    if result is None:
        return SendResult(success=False, error="alert redirect failed: no result")
    _remember_redirect(adapter, room, policy, seat, origin, result)
    return result


def _log_check_error(policy, seat, origin, room) -> bool:
    if str(policy.get("mode", "off")).lower() != "log":
        return False
    try:
        routing.record_log_decision(policy, seat, origin, room, "check_error")
    except Exception as log_error:  # health: allow BLE001 -- an audit failure must not suppress the original message
        logger.error("Could not write alert routing check log: %s", log_error, exc_info=True)
    return True


async def _fallback(adapter, policy: dict, seat: str, origin: dict, room: dict,
                    original, error: Exception) -> SendResult | None:
    logger.error("Alert routing check failed: %s", error, exc_info=True)
    if _log_check_error(policy, seat, origin, room):
        return None
    redirected = _generic_redirect(policy, seat, origin, room)
    return await _send_redirect(
        adapter, policy, seat, origin, room, original, redirected, rule="check_error",
    )


async def route_adapter_message(adapter, room_id: str, content: dict, metadata=None):
    """Return a redirect result, or None when the original send should proceed."""
    content.setdefault("m.mentions", {})
    if metadata and metadata.get("alert_route_checked"):
        return None
    policy = routing._off_policy()
    seat = str(getattr(adapter, "_owner_profile", "") or "unknown")
    origin = {"kind": "standalone"}
    room = {"id": str(room_id), "member_ids": []}
    try:
        policy = routing.load_policy()
        if str(policy.get("mode", "off")).lower() == "off":
            return None
        metadata = dict(metadata or {})
        seat = _seat(adapter)
        origin = _origin(adapter, str(room_id), metadata)
        if origin["redirect"]:
            return None
        room = _base_room_context(adapter, str(room_id), policy)
        action, rule = routing.evaluate_alert_route(policy, seat, origin, room, content)
        if action == routing.SEND and rule == "no_notification":
            room = await _room_context(adapter, str(room_id), policy)
            validated = _validated_membership(room)
            if validated is None:
                raise RuntimeError("Matrix room membership was not readable")
            room = validated
            action, rule = routing.evaluate_alert_route(policy, seat, origin, room, content)
    except Exception as error:  # health: allow BLE001 -- any check error must fall back to pm, never lose the message
        return await _fallback(adapter, policy, seat, origin, room, content, error)
    if action == routing.SEND:
        return None
    if str(policy.get("mode", "off")).lower() == "log":
        try:
            routing.record_log_decision(policy, seat, origin, room, rule)
        except Exception as log_error:  # health: allow BLE001 -- an audit failure must not suppress the original message
            logger.error("Could not write alert routing log: %s", log_error, exc_info=True)
        return None
    try:
        redirected = routing.build_redirect_content(policy, seat, origin, room, content)
    except Exception as error:  # health: allow BLE001 -- formatting failure uses the redacted fallback
        return await _fallback(adapter, policy, seat, origin, room, content, error)
    return await _send_redirect(adapter, policy, seat, origin, room, content, redirected)


def _standalone_origin(pconfig, room_id: str, metadata=None) -> tuple[str, dict]:
    from cron.execution_identity import current_cron_execution
    from gateway.session_context import bound_session_env
    from hermes_constants import get_hermes_home, profile_name_for_home

    metadata = metadata or {}
    extra = getattr(pconfig, "extra", {}) or {}
    execution = current_cron_execution()
    session_chat = bound_session_env("HERMES_SESSION_CHAT_ID")
    cron = _flag(bound_session_env("HERMES_CRON_SESSION")) or _flag(metadata.get("cron")) or _flag(extra.get("cron"))
    job_id = str(metadata.get("job_id") or metadata.get("cron_job_id") or extra.get("job_id") or "")
    job_name = str(metadata.get("job_name") or extra.get("job_name") or "")
    if execution is not None:
        cron = True
        job_id = job_id or execution.job_id
        job_name = job_name or execution.job_name
    cron = cron or bool(job_id)
    actor = bound_session_env("HERMES_SESSION_ACTOR_ID") or bound_session_env("HERMES_SESSION_USER_ID")
    if execution is not None:
        seat = execution.profile
    else:
        seat = bound_session_env("HERMES_SESSION_PROFILE") or profile_name_for_home(get_hermes_home()) or "default"
    requests_id = str(metadata.get("requests_room_id") or extra.get("requests_room_id") or "")
    return seat, {
        "kind": "cron" if cron else ("agent_turn" if session_chat else "standalone"),
        "actor_id": actor,
        "chat_id": session_chat,
        "cron": cron,
        "job_id": job_id,
        "job_name": job_name,
        "delivery_platform": str(
            metadata.get("delivery_platform") or extra.get("delivery_platform") or "matrix"
        ).lower(),
        "exec_approval": bool(metadata.get("is_approval_prompt") or metadata.get("exec_approval")),
        "kanban_notice": bool(metadata.get("kanban_notice")),
        "requests_room": bool(metadata.get("requests_room")) or (bool(requests_id) and str(room_id) == requests_id),
        "redirect": bool(metadata.get("alert_redirect") or metadata.get("redirect")),
    }


async def _post_standalone(
    pconfig, room_id: str, content: dict, *, txn_id: str | None = None,
) -> str:
    """Small HTTP sender used only for a redirected standalone payload."""
    # Lazy import avoids the adapter <-> alert-routing module cycle at import time.
    from plugins.platforms.matrix.adapter import _MAX_CONTENT_BYTES, _standalone_event_bytes

    event_bytes = _standalone_event_bytes(content)
    if event_bytes > _MAX_CONTENT_BYTES:
        raise ValueError(
            f"Matrix standalone event content is {event_bytes} bytes; content byte cap is {_MAX_CONTENT_BYTES}"
        )
    import aiohttp
    from agent.secret_scope import get_secret
    from gateway.platforms.base import gateway_trust_env

    extra = getattr(pconfig, "extra", {}) or {}
    homeserver = str(extra.get("homeserver") or get_secret("MATRIX_HOMESERVER", "") or "").rstrip("/")
    token = str(getattr(pconfig, "token", None) or get_secret("MATRIX_ACCESS_TOKEN", "") or "")
    if not homeserver or not token:
        raise RuntimeError("standalone Matrix credentials are missing")
    if txn_id is None:
        txn_id = f"hermes_alert_{int(time.time() * 1000)}_{os.urandom(4).hex()}"
    url = (f"{homeserver}/_matrix/client/v3/rooms/{quote(str(room_id), safe='')}"
           f"/send/m.room.message/{quote(txn_id, safe='')}")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), trust_env=gateway_trust_env()) as session:
        async with session.put(url, headers=headers, json=content) as response:
            if response.status not in (200, 201):
                raise RuntimeError(f"Matrix redirect returned HTTP {response.status}")
            data = await response.json()
            return str(data.get("event_id") or "")


async def _standalone_room_context(pconfig, room_id: str, *, session=None) -> dict:
    """Read joined MXIDs for the standalone two-person-room decision."""
    import aiohttp
    from agent.secret_scope import get_secret
    from gateway.platforms.base import gateway_trust_env

    extra = getattr(pconfig, "extra", {}) or {}
    homeserver = str(extra.get("homeserver") or get_secret("MATRIX_HOMESERVER", "") or "").rstrip("/")
    token = str(getattr(pconfig, "token", None) or get_secret("MATRIX_ACCESS_TOKEN", "") or "")
    if not homeserver or not token:
        raise RuntimeError("standalone Matrix credentials are missing")
    url = (f"{homeserver}/_matrix/client/v3/rooms/{quote(str(room_id), safe='')}"
           "/joined_members")
    headers = {"Authorization": f"Bearer {token}"}

    async def fetch(active_session):
        async with active_session.get(url, headers=headers, timeout=30) as response:
            if response.status != 200:
                raise RuntimeError(f"Matrix joined members returned HTTP {response.status}")
            data = await response.json()
            joined = data.get("joined") if isinstance(data, dict) else None
            if not isinstance(joined, dict):
                raise RuntimeError("Matrix joined members returned an invalid response")
            members = [str(mxid) for mxid in joined]
            return {"id": str(room_id), "member_ids": members, "member_count": len(members)}

    if session is not None:
        return await fetch(session)
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30), trust_env=gateway_trust_env(),
    ) as owned_session:
        return await fetch(owned_session)


async def _send_standalone_redirect(pconfig, policy, seat, origin, room, redirected, *, post=None, rule="redirect"):
    if not policy.get("room") or not policy.get("deputy"):
        _preserve_undelivered(policy, seat, origin, room, redirected, "missing redirect destination", rule)
        return None, "alert redirect failed: missing redirect destination"
    sender = post or (lambda target, content: _post_standalone(pconfig, target, content))

    async def send_one():
        return await sender(policy["room"], redirected)

    return await _retry_send(send_one, policy, seat, origin, room, redirected, rule=rule)


async def _fallback_standalone(pconfig, policy, seat, origin, room, original, error, *, post=None):
    logger.error("Standalone alert routing check failed: %s", error, exc_info=True)
    if _log_check_error(policy, seat, origin, room):
        return None
    redirected = _generic_redirect(policy, seat, origin, room)
    return await _send_standalone_redirect(
        pconfig, policy, seat, origin, room, redirected, post=post, rule="check_error",
    )


async def route_standalone_payload(pconfig, room_id: str, payload: dict, post=None, metadata=None, room_context=None):
    """Route one standalone payload; return ``(event_id, error)`` or None for the normal lane."""
    payload.setdefault("m.mentions", {})
    if metadata and metadata.get("alert_route_checked"):
        return None
    policy = routing._off_policy()
    seat = "unknown"
    origin = {"kind": "standalone"}
    room = {"id": str(room_id), "member_ids": []}
    try:
        policy = routing.load_policy()
        if str(policy.get("mode", "off")).lower() == "off":
            return None
        seat, origin = _standalone_origin(pconfig, str(room_id), metadata)
        if origin["redirect"]:
            return None
        room["is_requests"] = bool(origin.get("requests_room"))
        if str(room_id) in routing._protected_ids(policy):
            room.update({"with_protected": True, "member_count": 2})
        action, rule = routing.evaluate_alert_route(policy, seat, origin, room, payload)
        if action == routing.SEND and rule == "no_notification":
            if room_context is None:
                resolved = await _standalone_room_context(pconfig, str(room_id))
            elif callable(room_context):
                resolved = room_context()
                if inspect.isawaitable(resolved):
                    resolved = await resolved
            else:
                resolved = room_context
            validated = _validated_membership(resolved) if isinstance(resolved, dict) else None
            if validated is None:
                raise RuntimeError("standalone room membership was not readable")
            room = {**room, **validated}
            room["id"] = str(room_id)
            room["is_requests"] = bool(origin.get("requests_room"))
            if str(room_id) in routing._protected_ids(policy):
                room.update({"with_protected": True, "member_count": 2})
            action, rule = routing.evaluate_alert_route(policy, seat, origin, room, payload)
    except Exception as error:  # health: allow BLE001 -- any check error must fall back to pm, never lose the message
        return await _fallback_standalone(pconfig, policy, seat, origin, room, payload, error, post=post)
    if action == routing.SEND:
        return None
    if str(policy.get("mode", "off")).lower() == "log":
        try:
            routing.record_log_decision(policy, seat, origin, room, rule)
        except Exception as log_error:  # health: allow BLE001 -- an audit failure must not suppress the original message
            logger.error("Could not write standalone alert routing log: %s", log_error, exc_info=True)
        return None
    try:
        redirected = routing.build_redirect_content(policy, seat, origin, room, payload)
    except Exception as error:  # health: allow BLE001 -- formatting failure uses the redacted fallback
        return await _fallback_standalone(pconfig, policy, seat, origin, room, payload, error, post=post)
    return await _send_standalone_redirect(
        pconfig, policy, seat, origin, room, redirected, post=post, rule=rule,
    )
