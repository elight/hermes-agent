"""Pure pm-first routing decisions for outgoing agent messages.

The policy is data, not a second config system. Callers load it from the shared
Hermes root; this module only decides and formats. No Matrix or cron imports are
needed here, which keeps the decision table cheap to test.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote, unquote

SEND = "send"
REDIRECT = "redirect"
logger = logging.getLogger(__name__)


def _get(obj, key, default=None):
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text(value) -> str:
    return "" if value is None else str(value)


def _localpart(mxid: str) -> str:
    return _text(mxid).lstrip("@").split(":", 1)[0].casefold()


def _protected_ids(policy: Mapping) -> list[str]:
    return [_text(value) for value in (policy.get("protected") or []) if _text(value)]


def _origin_value(origin, *names, default=""):
    for name in names:
        value = _get(origin, name)
        if value not in (None, ""):
            return value
    return default


def _room_value(room, *names, default=None):
    for name in names:
        value = _get(room, name)
        if value not in (None, ""):
            return value
    return default


def _room_id(room) -> str:
    if isinstance(room, str):
        return room
    return _text(_room_value(room, "id", "room_id", "chat_id", default=""))


def _room_members(room) -> list[str]:
    raw = _room_value(room, "member_ids", "members", "joined_members", default=[]) or []
    if isinstance(raw, Mapping):
        raw = list(raw)
    members = []
    for member in raw:
        if isinstance(member, Mapping):
            member = _room_value(member, "user_id", "mxid", "id", default="")
        elif not isinstance(member, str):
            member = getattr(member, "user_id", getattr(member, "mxid", ""))
        if _text(member):
            members.append(_text(member))
    return members


def _content_parts(content):
    if not isinstance(content, Mapping):
        return _text(content), "", {}, False
    new_content = content.get("m.new_content")
    if isinstance(new_content, Mapping) and new_content.get("body") is not None:
        body = _text(new_content.get("body"))
    else:
        body = _text(content.get("body", content.get("text", "")))
    formatted = _text(content.get("formatted_body", ""))
    mentions = content.get("m.mentions")
    return body, formatted, mentions if isinstance(mentions, Mapping) else {}, "m.mentions" in content


def _mentions_have_protected(mentions: Mapping, protected: list[str]) -> bool:
    folded = {value.casefold() for value in protected}
    localparts = {_localpart(value) for value in protected}
    for mention in mentions.get("user_ids", []) or []:
        value = _text(mention)
        if value.casefold() in folded:
            return True
        if ":" not in value and _localpart(value) in localparts:
            return True
    return False


_MATRIX_TO_TARGET_RE = re.compile(r"matrix\.to/#/([^\s\)<\"']+)", re.IGNORECASE)
_ROOM_MENTION_RE = re.compile(
    r"(?<![\w/])@room(?!(?:[\w:./=+]|-|"
    r"%(?!(?:20|09|0A|0D)(?![\w=/+.%:-]))|[?#&][\w=/+.%:-]))",
    re.IGNORECASE,
)


def _emphasis_alternatives(body: str, boundary: str) -> str:
    """Match exact one-to-three-underscore emphasis without consuming delimiters."""
    alternatives = []
    for count in (1, 2, 3):
        marks = "_" * count
        alternatives.append(
            rf"(?<!{marks}_)(?<={marks})(?<![A-Za-z0-9]{marks})"
            rf"{body}(?={marks}(?!_){boundary})"
        )
    return "(?:" + "|".join(alternatives) + ")"


def _recipient_body_pattern(value: str) -> str:
    """Match each character literally or as its percent-encoded UTF-8 bytes."""
    alternatives = []
    for char in value:
        choices = []
        for variant in dict.fromkeys((char, char.lower(), char.upper())):
            choices.append(re.escape(variant))
            choices.append("".join(f"%{byte:02X}" for byte in variant.encode("utf-8")))
        alternatives.append("(?:" + "|".join(choices) + ")")
    return "".join(alternatives)


def _full_mxid_pattern(protected_id: str) -> re.Pattern:
    """Match one complete MXID, not a prefix of a different user's identity."""
    # Percent-encoded whitespace ends a recipient; other encoded bytes remain
    # continuations so another user's identity cannot be truncated. URL
    # separators only continue a token when identity text follows them.
    boundary = (
        r"(?!(?:[\w=+-]|[.:/-][\w=+:-]|:\d|"
        r"%(?!(?:20|09|0A|0D)(?![\w=/+.%:-]))|[?#&][\w=/+.%:-]))"
    )
    recipient = _recipient_body_pattern(protected_id)
    ordinary = rf"(?<![A-Za-z0-9/@]){recipient}{boundary}"
    emphasized = _emphasis_alternatives(recipient, boundary)
    return re.compile(rf"(?:{ordinary}|{emphasized})", re.IGNORECASE)


def _bare_handle_pattern(protected_id: str, *, with_at: bool = True) -> re.Pattern:
    prefix = _recipient_body_pattern("@" if with_at else "")
    local = _recipient_body_pattern(_localpart(protected_id))
    # A dot or colon is punctuation only when it is not followed by identity
    # text. Any other localpart character makes this a longer handle, never
    # the protected bare handle. Percent-encoded identity text is also a
    # continuation, not a reason to match the raw ``@evan`` prefix.
    boundary = (
        r"(?!(?:[\w=/+-]|[.:][\w=/+.:-]|"
        r"%(?!(?:20|09|0A|0D)(?![\w=/+.%:-]))|[?#&][\w=/+.%:-]))"
    )
    ordinary = rf"(?<![\w/@]){prefix}{local}{boundary}"
    if not with_at:
        return re.compile(ordinary, re.IGNORECASE)
    # Markdown underscores around a handle are formatting, not a longer
    # localpart. Do not treat a word-char + underscore prefix as emphasis.
    emphasized = _emphasis_alternatives(rf"{prefix}{local}", boundary)
    return re.compile(rf"(?:{ordinary}|{emphasized})", re.IGNORECASE)


def _matrix_to_target_is_protected(raw_target: str, protected: list[str]) -> bool:
    target = unquote(raw_target).split("?", 1)[0].rstrip(".,;!?").rstrip(">")
    if not target:
        return False
    candidate = target if target.startswith("@") else f"@{target}"
    folded = candidate.casefold()
    if folded in {value.casefold() for value in protected}:
        return True
    # A matrix.to link can use a bare localpart.  A link with a domain is a
    # complete MXID and must never fall back to the localpart comparison.
    return ":" not in candidate and folded in {
        f"@{_localpart(value)}".casefold() for value in protected
    }


def _matrix_to_rewrite(match: re.Match, protected: list[str]) -> str:
    raw_target = match.group(1)
    if not _matrix_to_target_is_protected(raw_target, protected):
        return match.group(0)
    prefix = match.group(0)[: match.start(1) - match.start(0)]
    trimmed = raw_target.rstrip(".,;!?").rstrip(">")
    suffix = raw_target[len(trimmed):]
    return f"{prefix}Evan{suffix}"


def _text_has_protected(text: str, protected: list[str]) -> bool:
    if not text or not protected:
        return False
    # Match complete recipients in the original text. The full-MXID pattern
    # includes common percent-encoded spellings; decoding the whole message
    # would invent a new token boundary after an encoded punctuation suffix.
    for item in protected:
        if _full_mxid_pattern(item).search(text) or _bare_handle_pattern(item).search(text):
            return True
    # A matrix.to target is decoded and compared as one complete recipient;
    # this is also what recognizes encoded Evan links without decoding other
    # users' identities into Evan.
    return any(
        _matrix_to_target_is_protected(match.group(1), protected)
        for match in _MATRIX_TO_TARGET_RE.finditer(text)
    )


def _has_room_mention(body: str, formatted: str, mentions: Mapping) -> bool:
    if mentions.get("room") is True:
        return True
    return bool(_ROOM_MENTION_RE.search(body) or _ROOM_MENTION_RE.search(formatted))


def _is_two_person_with_protected(room, protected: list[str]) -> bool:
    members = _room_members(room)
    folded = {value.casefold() for value in protected}
    direct_target = _room_id(room).casefold() in folded
    has_protected = direct_target or any(member.casefold() in folded for member in members)
    explicit = _room_value(room, "with_protected", "protected_member", default=None)
    if explicit is not None:
        has_protected = has_protected or bool(explicit)
    if not has_protected:
        return False
    count = _room_value(room, "member_count", "joined_member_count", default=None)
    if count is None and (direct_target or _room_value(room, "chat_type", default="") == "dm"):
        count = 2
    if count is None:
        count = len(members) if members else None
    try:
        return count is not None and int(count) <= 2
    except (TypeError, ValueError):
        return False


def _evaluate(policy: Mapping, seat: str, origin, room, content) -> tuple[str, str]:
    if str(policy.get("mode", "off")).lower() not in {"log", "on"}:
        return SEND, "off"
    if _get(origin, "redirect", False) or _get(origin, "alert_redirect", False):
        return SEND, "redirect_guard"
    if seat in (policy.get("exempt_seats") or []):
        return SEND, "exempt_seat"
    if _get(origin, "exec_approval", False) or _get(origin, "is_approval_prompt", False):
        return SEND, "exec_approval"
    if _get(origin, "kanban_notice", False):
        return SEND, "kanban_notice"

    protected = _protected_ids(policy)
    protected_folded = {value.casefold() for value in protected}
    actor = _text(_origin_value(origin, "actor_id", "user_id", "started_by"))
    origin_chat = _text(_origin_value(origin, "chat_id", "room_id", "origin_chat_id"))
    kind = _text(_origin_value(origin, "kind", "source")).lower()
    is_agent_turn = kind in {"agent_turn", "gateway_turn", "message"} or bool(_get(origin, "agent_turn", False))
    if (is_agent_turn and actor.casefold() in protected_folded
            and origin_chat and origin_chat == _room_id(room)):
        return SEND, "evan_turn_same_room"

    job_id = _text(_origin_value(origin, "job_id", "cron_job_id"))
    cron = bool(_get(origin, "cron", False)) or kind == "cron" or bool(job_id)
    requests_room = bool(_get(origin, "requests_room", False) or _get(room, "is_requests", False))
    if requests_room and not cron:
        return SEND, "requests_room"
    if cron and job_id in (policy.get("allowed_jobs") or []):
        return SEND, "allowed_job"

    body, formatted, mentions, has_mentions = _content_parts(content)
    delivery_platform = _text(_origin_value(
        origin, "delivery_platform", "target_platform", "platform", default="")).lower()
    if not delivery_platform:
        delivery = _text(_origin_value(origin, "deliver", "delivery"))
        delivery_platform = delivery.split(":", 1)[0].strip().lower()
    if cron and delivery_platform in {"push", "homeassistant"}:
        return REDIRECT, "cron_push_target"
    if _mentions_have_protected(mentions, protected) or _text_has_protected(body, protected) \
            or _text_has_protected(formatted, protected):
        return REDIRECT, "protected_mention"
    if _has_room_mention(body, formatted, mentions):
        return REDIRECT, "room_mention"
    if _is_two_person_with_protected(room, protected):
        return REDIRECT, "two_person_room"
    # Synapse 1.165 can infer a push from a bare localpart when the field is
    # absent. An explicit empty field is the safe form and does not trigger it.
    if not has_mentions:
        for protected_id in protected:
            if _bare_handle_pattern(protected_id, with_at=False).search(body):
                return REDIRECT, "missing_mentions_bare_name"
    return SEND, "no_notification"


def evaluate_alert_route(policy: Mapping, seat: str, origin, room, content) -> tuple[str, str]:
    """Return ``(action, rule)`` with one evaluation of the policy."""
    return _evaluate(policy, seat, origin, room, content)


def decide_alert_route(policy: Mapping, seat: str, origin, room, content) -> str:
    """Return ``send`` or ``redirect`` for one outgoing message."""
    return _evaluate(policy, seat, origin, room, content)[0]


def route_rule(policy: Mapping, seat: str, origin, room, content) -> str:
    """Return the stable reason for the decision, for logs and tests."""
    return _evaluate(policy, seat, origin, room, content)[1]


def _neutralize(text: str, protected: list[str]) -> str:
    result = text
    for protected_id in protected:
        # Rewrite only links whose decoded target is this exact recipient.
        result = _MATRIX_TO_TARGET_RE.sub(
            lambda match: _matrix_to_rewrite(match, [protected_id]), result,
        )
        result = _full_mxid_pattern(protected_id).sub("Evan", result)
        result = _bare_handle_pattern(protected_id).sub("Evan", result)
        encoded = quote(protected_id, safe="")
        result = re.sub(re.escape(encoded), "Evan", result, flags=re.IGNORECASE)
    return _ROOM_MENTION_RE.sub("room", result)


def build_redirect_content(policy: Mapping, seat: str, origin, room, content, *, force_redact: bool = False) -> dict:
    """Build a new ALERTS payload; never reuse the original room or mentions."""
    body, formatted, _mentions, _has_mentions = _content_parts(content)
    source = _text(_origin_value(origin, "job_name", "job_id"))
    if not source:
        source = _room_id(room) or _text(_origin_value(origin, "chat_id")) or "unknown"
    if force_redact or seat in (policy.get("redact_body_seats") or []):
        body_text = f"{seat} {source} needs attention"
    else:
        original = body or re.sub(r"<[^>]+>", "", formatted)
        body_text = _neutralize(original, _protected_ids(policy))
    deputy = _text(policy.get("deputy"))
    text = f"{deputy}\n{body_text}\nRedirected from {seat}, {source}"
    return {
        "msgtype": "m.text",
        "body": text,
        "m.mentions": {"user_ids": [deputy] if deputy else []},
    }


_POLICY_CACHE: dict[str, tuple[tuple, dict]] = {}
_POLICY_ERROR_CACHE: set[tuple] = set()


def _off_policy() -> dict:
    return {
        "version": 1,
        "mode": "off",
        "protected": [],
        "deputy": "",
        "room": "",
        "exempt_seats": [],
        "redact_body_seats": [],
        "allowed_jobs": [],
    }


def policy_file_path() -> Path:
    """The shared-root policy path, resolved at call time for profile scopes."""
    from hermes_constants import get_default_hermes_root

    return Path(get_default_hermes_root()) / "state" / "alert-routing.json"


def _validate_policy(raw) -> dict:
    if not isinstance(raw, Mapping) or raw.get("version") != 1:
        raise ValueError("alert routing policy must be a version 1 object")
    mode = str(raw.get("mode", "")).lower()
    if mode not in {"off", "log", "on"}:
        raise ValueError("alert routing mode must be off, log, or on")
    if not isinstance(raw.get("protected"), list) or not all(
            isinstance(item, str) and item.strip() for item in raw["protected"]):
        raise ValueError("alert routing protected must be a list of non-empty strings")
    for key in ("deputy", "room"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"alert routing {key} must be a non-empty string")
    for key in ("exempt_seats", "redact_body_seats", "allowed_jobs"):
        value = raw.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"alert routing {key} must be a list of strings")
    return deepcopy(dict(raw))


def _policy_key(path: Path) -> str:
    return str(path.expanduser().absolute())


def _log_policy_error(key: str, signature: tuple, error: Exception) -> None:
    marker = (key, signature)
    if marker in _POLICY_ERROR_CACHE:
        return
    _POLICY_ERROR_CACHE.add(marker)
    logger.error("Could not read alert routing policy %s: %s", key, error, exc_info=True)


def load_policy(path=None) -> dict:
    """Load the current policy, retaining the last good copy on a broken file."""
    target = Path(path) if path is not None else policy_file_path()
    key = _policy_key(target)
    try:
        stat = target.stat()
    except FileNotFoundError:
        _POLICY_CACHE.pop(key, None)
        return _off_policy()
    except OSError as error:
        _log_policy_error(key, (), error)
        cached = _POLICY_CACHE.get(key)
        return deepcopy(cached[1]) if cached else _off_policy()
    signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    cached = _POLICY_CACHE.get(key)
    if cached and cached[0] == signature:
        return deepcopy(cached[1])
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        policy = _validate_policy(raw)
    except (OSError, ValueError, TypeError) as error:
        _log_policy_error(key, signature, error)
        return deepcopy(cached[1]) if cached else _off_policy()
    _POLICY_CACHE[key] = (signature, policy)
    return deepcopy(policy)


def remember_policy(policy: Mapping, path=None) -> None:
    """Remember a successful load in memory for the next fail-closed setup fallback."""
    target = Path(path) if path is not None else policy_file_path()
    key = _policy_key(target)
    previous = _POLICY_CACHE.get(key)
    # The real loader refreshes its own cache. This fallback only fills an
    # absent entry and must never overwrite a policy cached by another thread.
    if previous:
        return
    _POLICY_CACHE[key] = ((0, 0, 0), deepcopy(dict(policy)))


def last_good_policy(path=None) -> dict:
    """Return the last validated policy for a path, or the safe off policy."""
    target = Path(path) if path is not None else policy_file_path()
    cached = _POLICY_CACHE.get(_policy_key(target))
    return deepcopy(cached[1]) if cached else _off_policy()


def _append_jsonl(path: Path, record: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def record_log_decision(policy: Mapping, seat: str, origin, room, rule: str, *, path=None) -> None:
    """Write one body-free line when the policy is in log mode."""
    if str(policy.get("mode", "off")).lower() != "log":
        return
    target = Path(path) if path is not None else policy_file_path()
    job = _text(_origin_value(origin, "job_name", "job_id"))
    room_id = _room_id(room) or _text(_origin_value(origin, "chat_id"))
    _append_jsonl(target.with_name("alert-routing.jsonl"), {
        "seat": seat,
        "job": job,
        "room": room_id,
        "rule": rule,
    })


def record_undelivered(
    policy: Mapping,
    seat: str,
    origin,
    room,
    content,
    error: Exception | str,
    *,
    rule: str = "redirect",
    path=None,
) -> None:
    """Preserve a failed redirect for a later operator, without another send."""
    target = Path(path) if path is not None else policy_file_path()
    job = _text(_origin_value(origin, "job_name", "job_id"))
    room_id = _room_id(room) or _text(_origin_value(origin, "chat_id"))
    _append_jsonl(target.with_name("alert-undelivered.jsonl"), {
        "seat": seat,
        "job": job,
        "room": room_id,
        "rule": rule,
        "error": _text(error),
        "content": content,
    })
