"""Agent-facing ASK tools for the REQUESTS channel (clarify + card_decision).

These carry the two non-approval request classes from Evan's scope rule:
kanban-card decisions and blocking clarifications. Approval gates do NOT come
through here — they ride the transport in ``transport.py``.

The contract that makes rule 4 real: the bridge records replies verbatim but
judges nothing for asks. ``requests_await`` returns the authority's words
plus a deterministic verdict *hint*; the originating agent — the only party
that knows whether the answer unblocks its work — decides satisfaction and
calls ``requests_resolve``, which performs the ❓→👍/👎 flip. There is no
background poller: the originator owns its request's whole lifecycle, and the
cron orphan scan catches the cases where the originator died mid-flight.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid

from . import format_gate, registry, transport, verdicts
from .matrix_http import MatrixError

logger = logging.getLogger("matrix_requests.asks")

_MAX_AWAIT_S = 7200.0
_DEFAULT_AWAIT_S = 1800.0
_POLL_S = 5.0
_sleep = time.sleep  # test seam
_now = time.time      # test seam


def _context() -> tuple:
    cfg = transport._plugin_config()
    return (cfg, transport.resolve_room_id(cfg), transport.resolve_authority(cfg),
            transport.build_client(cfg), transport.profile_name())


def _thread_root_body(request_id: str, kind: str, question: str, card_id: str,
                      profile: str, authority: str) -> str:
    """Compose the request root. The wrapper itself must survive the format
    gate (it is part of the body that gets validated): mention first on line
    1, no em/en dashes, no emoji, no bolded header bullets."""
    label = {"card_decision": "card decision", "clarify": "clarification"}[kind]
    card = f", card {card_id}" if card_id else ""
    return "\n".join([
        f"{authority} {label} request from {profile} (request `{request_id}`{card})",
        "",
        question.strip(),
        "",
        "Reply in this thread. The requesting agent closes the request when it",
        "judges the answer sufficient; approve or deny words help it decide, and",
        "a counter-question keeps the request open.",
    ])[:6000]


def tool_requests_post(kind: str = "", question: str = "", card_id: str = "",
                       mention_user_ids: list | None = None) -> str:
    kind = (kind or "").strip()
    if kind not in ("clarify", "card_decision"):
        return json.dumps({"ok": False, "error": "kind must be clarify or card_decision"})
    if not (question or "").strip():
        return json.dumps({"ok": False, "error": "question is required"})
    cfg, room, authority, client, profile = _context()
    card_id = (card_id or os.environ.get("HERMES_KANBAN_TASK", "")).strip()
    ttl = float(cfg.get("ask_ttl_seconds") or 604800)

    # Pre-generate the id: the body quotes it, and the gate validates the body
    # before any registry entry or Matrix PUT exists.
    request_id = "req-" + uuid.uuid4().hex[:10]
    body = _thread_root_body(request_id, kind, question, card_id, profile, authority)
    fails, warns = format_gate.validate(body)
    if fails:
        # Evan's ruling of 2026-12-06: the anatomy is a gate. Refuse BEFORE the
        # PUT; echo the violations so the caller fixes and resubmits. Recorded
        # born-expired (evidence, never live, never drains a command).
        registry.create(request_id=request_id, kind=kind,
                        question=question.strip()[:2000], owner_profile=profile,
                        card_id=card_id, room_id=room,
                        extra={"state": "expired", "expires_at": _now(),
                               "delivery": "not_sent",
                               "verdict": {"kind": "format-rejected",
                                           "summary": f"{len(fails)} format violations",
                                           "source": "format-gate",
                                           "decided_at": _now()},
                               "violations": fails})
        return json.dumps({"ok": False, "request_id": request_id,
                           "error": "format check failed: body refused before send "
                                    "(requests-room anatomy + mechanical humanizer rules)",
                           "violations": fails})

    entry = registry.create(request_id=request_id, kind=kind,
                            question=question.strip()[:2000],
                            owner_profile=profile, card_id=card_id,
                            room_id=room, expires_at=_now() + ttl)
    mentions = [authority] + [m for m in (mention_user_ids or []) if m and m != authority]
    try:
        root = client.send_text(room, body, mentions=mentions)
        echoed = client.read_event(room, root) or {}
        if not (echoed.get("content") or {}).get("body"):
            raise transport.TransportConfigError(f"read-back of {root} returned no content")
        reaction = client.send_reaction(room, root, "❓")
    except (MatrixError, transport.TransportConfigError) as exc:
        error_text = str(exc)[:300]  # bind before the lambda: `exc` unbinds at block exit
        registry.update(entry["request_id"],
                        lambda e, err=error_text: e.update(
                            state="expired",
                            verdict={"kind": "delivery-failed", "error": err}))
        return json.dumps({"ok": False, "request_id": entry["request_id"],
                           "error": f"delivery failed (request marked expired): {exc}"})
    entry = registry.update(entry["request_id"],
                            lambda e: e.update(root_event_id=root, reaction_event_id=reaction)) \
        or entry
    return json.dumps({"ok": True, "request_id": entry["request_id"],
                       "root_event_id": root, "room_id": room, "warnings": warns})


def _collect_replies(client, entry: dict) -> list[dict]:
    """Record new authority replies on this thread; return the new ones."""
    room = entry["room_id"]
    root = entry["root_event_id"]
    if not room or not root:
        return []
    authority = transport.resolve_authority()
    start = entry.get("poll_token") or ""
    try:
        if not start:
            _, start = client.messages(room, from_token="", direction="b", limit=1)
        events, end = client.messages(room, from_token=start, direction="f", limit=50)
    except MatrixError as exc:
        logger.debug("matrix-requests: ask poll failed: %s", exc)
        return []
    new: list[dict] = []
    for event in events:
        content = event.get("content") or {}
        rel = content.get("m.relates_to") or {}
        rel_type = rel.get("rel_type")
        if rel_type == "m.replace":
            if ((rel.get("m.in_reply_to") or {}).get("event_id")) != root:
                continue
            content = content.get("m.new_content") or {}
        elif rel_type == "m.thread":
            if rel.get("event_id") != root:
                continue
        else:
            continue
        if event.get("sender") != authority or (event.get("unsigned") or {}).get("redacted_because"):
            continue
        if not str(event.get("type", "")).startswith("m.room.message") \
                or content.get("msgtype") == "m.notice":
            continue
        text = str(content.get("body", ""))
        kind, _scope = verdicts.classify_verdict(text)
        reply = {"event_id": event.get("event_id", ""), "text": text[:2000],
                 "kind": kind, "at": _now()}
        if registry.add_reply(entry["request_id"], reply):
            new.append(reply)
    if end and end != entry.get("poll_token"):
        registry.update(entry["request_id"], lambda e: e.update(poll_token=end))
    if new and entry.get("state") == "open":
        registry.update(entry["request_id"], lambda e: e.update(state="answered",
                                                                answered_at=_now()))
    return new


def tool_requests_poll(request_id: str = "") -> str:
    entry = registry.get((request_id or "").strip())
    if entry is None:
        return json.dumps({"ok": False, "error": f"unknown request {request_id!r}"})
    try:
        new = _collect_replies(client=transport.build_client(), entry=entry)
    except (MatrixError, transport.TransportConfigError) as exc:
        return json.dumps({"ok": False, "error": f"poll transport failure: {exc}"})
    entry = registry.get(entry["request_id"]) or entry
    return json.dumps({"ok": True, "entry": entry, "new_replies": new})


def tool_requests_await(request_id: str = "", timeout: int = int(_DEFAULT_AWAIT_S)) -> str:
    entry = registry.get((request_id or "").strip())
    if entry is None:
        return json.dumps({"ok": False, "error": f"unknown request {request_id!r}"})
    if entry.get("kind") == "approval":
        return json.dumps({"ok": False, "error":
                           "approval requests are delivered to the blocked gate by the "
                           "transport, not by this tool; await your own ask only"})
    if entry.get("state") == "expired" \
            and (entry.get("verdict") or {}).get("kind") == "format-rejected":
        # Refused at send time: never in the room, so waiting is always wrong.
        return json.dumps({"ok": False,
                           "error": "request was refused at send time: the body failed "
                                    "the format gate and never reached the room; fix the "
                                    "violations and post a new request",
                           "violations": entry.get("violations", [])})
    try:
        client = transport.build_client()
    except (MatrixError, transport.TransportConfigError) as exc:
        return json.dumps({"ok": False, "error": f"transport unavailable: {exc}"})
    window = max(1.0, min(float(timeout or _DEFAULT_AWAIT_S), _MAX_AWAIT_S))
    deadline = _now() + window
    while True:
        new = _collect_replies(client, entry)
        if new:
            entry = registry.get(entry["request_id"]) or entry
            latest = new[-1]
            hint = verdicts.classify_verdict(latest["text"])
            return json.dumps({"ok": True, "answered": True, "entry": entry,
                               "reply": latest,
                               "verdict_hint": {"kind": hint[0], "scope": hint[1]},
                               "note": "hint only — YOU judge satisfaction, then "
                                       "requests_resolve to flip the emoji"})
        if _now() >= deadline:
            entry = registry.get(entry["request_id"]) or entry
            return json.dumps({"ok": True, "answered": False, "entry": entry,
                               "note": "no authority reply yet; the ❓ stays up; "
                                       "do not re-post — keep waiting or proceed "
                                       "without (and say so on the card)"})
        _sleep(min(_POLL_S, max(deadline - _now(), 0.5)))


def tool_requests_resolve(request_id: str = "", note: str = "", declined: bool = False) -> str:
    entry = registry.get((request_id or "").strip())
    if entry is None:
        return json.dumps({"ok": False, "error": f"unknown request {request_id!r}"})
    profile = transport.profile_name()
    if entry.get("owner_profile") != profile:
        return json.dumps({"ok": False, "error":
                           f"only the originating profile ({entry.get('owner_profile')}) "
                           "may close its request"})
    if entry.get("state") == "done":
        return json.dumps({"ok": True, "note": "already closed", "entry": entry})
    if entry.get("kind") == "approval":
        return json.dumps({"ok": False, "error":
                           "approval requests are closed by the transport on verdict"})
    room, root = entry.get("room_id", ""), entry.get("root_event_id", "")
    if not (room and root):
        return json.dumps({"ok": False, "error": "request has no room/root event to close"})
    client = transport.build_client()
    if entry.get("reaction_event_id"):
        try:
            client.redact(room, entry["reaction_event_id"], reason="closed by originator")
        except MatrixError:
            logger.debug("matrix-requests: resolve redaction failed", exc_info=True)
    try:
        flip = client.send_reaction(room, root, "👎" if declined else "👍")
    except MatrixError as exc:
        return json.dumps({"ok": False, "error": f"flip failed: {exc}"})
    entry = registry.update(
        entry["request_id"],
        lambda e: e.update(state="done", done_at=_now(), flip_event_id=flip,
                           close_note=str(note)[:1000], declined=bool(declined))) \
        or entry
    registry.add_receipt(entry["request_id"],
                         f"closed by {profile}: {'declined' if declined else 'satisfied'}")
    return json.dumps({"ok": True, "entry": entry})


def tool_requests_list(state: str = "", mine: bool = True) -> str:
    states = tuple(s.strip() for s in (state or "").split(",") if s.strip()) \
        or ("open", "answered")
    profile = transport.profile_name()

    def match(entry: dict) -> bool:
        return (not mine) or entry.get("owner_profile") == profile

    entries = registry.find(match, states=states)
    slim = [{"request_id": e["request_id"], "kind": e["kind"], "state": e["state"],
             "question": e.get("question", "")[:120], "card_id": e.get("card_id", ""),
             "owner_profile": e.get("owner_profile", ""),
             "root_event_id": e.get("root_event_id", ""),
             "replies": len(e.get("replies") or [])} for e in entries]
    return json.dumps({"ok": True, "profile": profile, "count": len(slim), "requests": slim})
