"""The REQUESTS-channel approval transport (host seam: hermes_cli.approval_transport).

``present(request)`` runs ON THE APPROVAL GATE ITSELF. When
``security.approval.transport: matrix-requests`` is selected, every approval
gate — gateway and headless worker sessions included — calls here instead of
prompting a surface nobody watches. This function:

1. POSTs the redacted request to the REQUESTS room as a thread root with an
   explicit ``m.mentions`` for the authority and reads the event back
   (delivery is not receipt), then adds the ❓ reaction.
2. Registers the request in the shared registry (approval-key persistence
   stays HOST-side: on delivery the host's grant/``_persist_choice`` records
   the verdict per pattern key — t_d3e33a0a precedent — so the exact re-run
   passes without re-prompting).
3. Polls ``/messages`` (never ``/sync``) for the authority's thread replies
   until the host deadline; only an explicit verdict acts (verdicts.py);
   counter-questions keep the ❓ and keep waiting.
4. Flips ❓→👍/👎 (the redact+react flip is a delivery receipt for a verdict
   the DETERMINISTIC classifier acted on; the originating-agent heuristic
   owns emoji flips for ASKS — see asks.py), then returns the correlated
   ``ApprovalDecision`` built by ``request.respond``.

Everything this module cannot verify it refuses: missing room/credentials/
authority raise, the host fails closed (deny) or falls back to builtin only
if the operator configured ``transport_fallback: builtin``. Timeout is
host-enforced; this loop polls a few seconds past it solely to post the
"no verdict — expired" note and mark late verdicts rejectable. A verdict
arriving after expiry is NEVER honored here — late ``respond`` values are
discarded by the host's deadline validation.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from . import registry, verdicts
from .matrix_http import MatrixClient, MatrixError

logger = logging.getLogger("matrix_requests.transport")

DEFAULT_EVAN = "@evan:llmbox.tail291e4.ts.net"
_PLUGIN_ID = "matrix-requests"
_POLL_INTERVAL_S = 5.0
# The host deadline already denied the gate at timeout_seconds; polling this
# much longer exists ONLY to announce expiry in-thread. Late decisions stay
# host-rejected regardless.
_EXPIRY_ANNOUNCE_MARGIN_S = 10.0
# A verdict landing in the last seconds of the window is a coin-flip: the
# host's deadline uses the same timeout value but started earlier (before
# the POST), and the host discards any decision whose completion lands past
# it — the verdict would flip 👍 in the room and still be denied. Deterministic
# rejection with an in-thread explanation beats a silent millisecond race.
_ACCEPT_MARGIN_S = 5.0
_REDACT_REASON = "verdict delivered"

# Monkeypatch seams for tests.
_now = time.time
_monotonic = time.monotonic
_sleep = time.sleep


class TransportConfigError(RuntimeError):
    """Room/credentials/authority unusable; the host fails closed on this."""


def _plugin_config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        entries = ((cfg.get("plugins") or {}).get("entries") or {})
        for key in (_PLUGIN_ID, "approvals/matrix_requests"):
            entry = entries.get(key)
            if isinstance(entry, dict) and isinstance(entry.get("config"), dict):
                return entry["config"]
    except Exception:
        logger.debug("matrix-requests: plugin config unreadable; using env/defaults",
                     exc_info=True)
    return {}


# Public alias for ops tooling (scripts/); same behavior.
plugin_config = _plugin_config


def profile_name() -> str:
    name = os.environ.get("HERMES_PROFILE", "").strip()
    if name:
        return name
    home_name = registry.home().name
    return "default" if home_name == ".hermes" else home_name


def _profile_env() -> dict:
    env: dict[str, str] = {}
    try:
        path = MatrixClient.profile_env_path()
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    except (OSError, UnicodeDecodeError):
        logger.debug("matrix-requests: profile .env unreadable; using os.environ only",
                     exc_info=True)
    return env


def resolve_room_id(cfg: dict | None = None) -> str:
    """Config, then the ops-contract file, then registry meta (setup script)."""
    cfg = cfg if cfg is not None else _plugin_config()
    room = str(cfg.get("room_id") or "").strip()
    if room:
        return room
    try:
        import json

        doc = json.loads(registry.room_file_path().read_text(encoding="utf-8-sig"))
        room = str((doc or {}).get("room_id") or "").strip()
        if room:
            return room
    except (OSError, ValueError):
        # Missing/unparsable room file is a normal config state; the registry
        # meta lookup below and the final raise cover both outcomes.
        logger.debug("matrix-requests: room file unreadable; trying registry meta",
                     exc_info=True)
    room = str(registry.meta_get("room_id", "") or "").strip()
    if room:
        return room
    raise TransportConfigError(
        "no REQUESTS room configured: set plugins.entries.matrix-requests.config"
        ".room_id, write state/requests-room.json, or run requests_room_setup.py")


def resolve_authority(cfg: dict | None = None) -> str:
    """The one MXID whose thread replies count as verdicts."""
    env = _profile_env()
    mxid = os.environ.get("REQUESTS_EVAN_MXID", "").strip()
    if mxid:
        return mxid
    cfg = cfg if cfg is not None else _plugin_config()
    mxid = str(cfg.get("authority_user_id") or "").strip()
    if mxid:
        return mxid
    allowed = (os.environ.get("MATRIX_ALLOWED_USERS", "") or env.get("MATRIX_ALLOWED_USERS", ""))
    for piece in allowed.replace(";", ",").split(","):
        piece = piece.strip()
        if piece.startswith("@evan"):
            return piece
    return DEFAULT_EVAN


def build_client(cfg: dict | None = None) -> MatrixClient:
    env = _profile_env()
    homeserver = os.environ.get("MATRIX_HOMESERVER", "").strip() or env.get("MATRIX_HOMESERVER", "")
    token = os.environ.get("MATRIX_ACCESS_TOKEN", "").strip() or env.get("MATRIX_ACCESS_TOKEN", "")
    if homeserver and token:
        return MatrixClient(homeserver, token)
    return MatrixClient.from_env_file(MatrixClient.profile_env_path())


def render_request_body(request, *, profile: str, card_id: str,
                        authority: str, room: str) -> str:
    """The thread root. Plain text, compact, self-contained: an approval
    request must be judgeable without opening any other system."""
    choices = "/".join(request.allowed_choices)
    lines = [
        f"REQUEST `{request.request_id[:12]}` — approval gate ({request.surface})",
        f"profile: {profile}" + (f"  card: {card_id}" if card_id else ""),
        authority,
        "",
        request.description or "flagged action requires approval",
        "",
        f"```\n{request.command}\n```" if request.command else "",
        "",
        f"Reply in this thread within {int(request.timeout_seconds)}s: "
        "approve | deny [reason] | go | no. "
        f"Scopes on offer: {choices} (bare 'approve' = once). "
        "A question keeps the ❓ and the wait.",
    ]
    return "\n".join(line for line in lines if line is not None).strip()[:6000]


def _flip_emoji(client, room: str, entry: dict, approve: bool) -> None:
    """Redact the ❓ and add 👍/👎. Receipt for a verdict the deterministic
    classifier acted on; the originating agent never re-flips approvals."""
    if entry.get("reaction_event_id"):
        try:
            client.redact(room, entry["reaction_event_id"], reason=_REDACT_REASON)
        except MatrixError:
            logger.debug("matrix-requests: ❓ redaction failed (continuing)", exc_info=True)
    try:
        flip = client.send_reaction(room, entry["root_event_id"], "👍" if approve else "👎")
        registry.update(entry["request_id"], lambda e: e.update(flip_event_id=flip))
    except MatrixError:
        logger.warning("matrix-requests: verdict flip reaction failed", exc_info=True)


def _map_choice(kind: str, scope: str | None, allowed) -> str:
    if kind == "deny":
        return "deny"
    if scope in ("always", "session") and scope in allowed:
        return scope
    return "once"


def present(request):
    """ApprovalTransport entry point. Returns ApprovalDecision or raises;
    the host converts either outcome into fail-closed semantics."""
    cfg = _plugin_config()
    profile = profile_name()
    room = resolve_room_id(cfg)
    authority = resolve_authority(cfg)
    client = build_client(cfg)

    body = render_request_body(request, profile=profile,
                               card_id=os.environ.get("HERMES_KANBAN_TASK", "").strip(),
                               authority=authority, room=room)
    root = client.send_text(room, body, mentions=[authority])
    echoed = client.read_event(room, root) or {}
    if not (echoed.get("content") or {}).get("body"):
        raise TransportConfigError(
            f"delivery unverified: read-back of {root} returned no content")
    reaction = client.send_reaction(room, root, "❓")

    entry = registry.create(
        kind="approval",
        question=(request.description or request.command or "approval gate")[:500],
        owner_profile=profile,
        card_id=os.environ.get("HERMES_KANBAN_TASK", "").strip(),
        pattern_keys=list(request.pattern_keys),
        approval_command=request.command,
        prompt_request_id=request.request_id,
        room_id=room,
        expires_at=_now() + float(request.timeout_seconds),
    )
    entry = registry.update(entry["request_id"],
                            lambda e: e.update(root_event_id=root, reaction_event_id=reaction))
    if entry is None:  # registry vanished under us — fail closed, never wait untracked
        raise TransportConfigError("registry lost the entry immediately after create")

    return _wait_for_decision(client, request, entry, room, root, authority)


def _wait_for_decision(client, request, entry: dict, room: str, root: str, authority: str):
    request_id = entry["request_id"]
    window = max(float(request.timeout_seconds or 300), 1.0)
    deadline = _monotonic() + window
    announce_at = deadline + _EXPIRY_ANNOUNCE_MARGIN_S
    poll_s = float(_plugin_config().get("poll_interval_seconds") or _POLL_INTERVAL_S)

    # Baseline token: everything already in the room predates this request.
    _, token = client.messages(room, from_token="", direction="b", limit=1)

    while True:
        try:
            events, end = client.messages(room, from_token=token, direction="f", limit=50)
            if end:
                token = end
        except MatrixError as exc:
            # A flaky homeserver must not fabricate a denial early; keep
            # polling until the real deadline.
            logger.debug("matrix-requests: poll failed (%s); retrying", exc)
            events = []
        for event in events:
            decision = _handle_event(client, request, entry, room, root, authority,
                                     event, deadline)
            if decision is not None:
                return decision
        remaining_to_announce = announce_at - _monotonic()
        if remaining_to_announce <= 0:
            break
        _sleep(min(poll_s, remaining_to_announce))

    # Host deadline passed: the host already denied (failure="timeout"). We
    # stay only to make the expiry explicit for the human and the registry.
    try:
        client.send_text(room,
                         f"⌛ Request `{request.request_id[:12]}` expired with no verdict. "
                         "Late answers here are rejected; re-run the command to re-ask.",
                         thread_root=root, mentions=[authority])
    except MatrixError:
        logger.debug("matrix-requests: expiry note failed", exc_info=True)
    registry.update(request_id, lambda e: e.update(state="expired"))
    return request.respond("deny")


def _handle_event(client, request, entry: dict, room: str, root: str,
                  authority: str, event: dict, deadline: float):
    content = event.get("content") or {}
    rel = content.get("m.relates_to") or {}
    rel_type = rel.get("rel_type")
    if rel_type == "m.replace":
        # An edit stays in its thread via m.in_reply_to; the verdict lives in
        # m.new_content (the wrapper body is quote-noise).
        if ((rel.get("m.in_reply_to") or {}).get("event_id")) != root:
            return None
        content = content.get("m.new_content") or {}
    elif rel_type == "m.thread":
        if rel.get("event_id") != root:
            return None
        if "m.new_content" in content:  # malformed edit shape; ignore wrapper
            content = content.get("m.new_content") or {}
    else:
        return None
    if event.get("sender") != authority:
        return None
    if not str(event.get("type", "")).startswith("m.room.message"):
        return None
    if (event.get("unsigned") or {}).get("redacted_because"):
        return None
    if content.get("msgtype") == "m.notice":
        return None
    event_id = event.get("event_id", "")
    text = str(content.get("body", ""))

    kind, scope = verdicts.classify_verdict(text)
    # A verdict only counts while the host's window can still honor it.
    # Past the accept margin it is recorded verbatim (Evan's words are
    # evidence) and rejected in-thread — never flipped, never responded.
    late = kind != "question" and _monotonic() > deadline - _ACCEPT_MARGIN_S
    reply = {"event_id": event_id, "text": text[:500], "kind": kind, "at": _now()}
    if late:
        reply["rejected"] = True
    registry.add_reply(request_id_of(entry), reply)
    if kind == "question":
        return None  # counter-question: ❓ stays, wait continues
    if late:
        registry.record_event_handled(request_id_of(entry), event_id)
        registry.update(request_id_of(entry), lambda e: e.update(state="expired"))
        registry.add_receipt(request_id_of(entry),
                             f"late {kind} verdict rejected (window closed)")
        try:
            client.send_text(
                room,
                f"⛔ Late verdict not honored (`{request_id_of(entry)[:12]}`): "
                f"“{text[:120]}” arrived after the approval window closed — the "
                "action was already denied and this answer cannot be honored. "
                "Re-run the command to ask fresh.",
                thread_root=root, mentions=[authority])
        except MatrixError:
            logger.debug("matrix-requests: late-verdict rejection note failed",
                         exc_info=True)
        return request.respond("deny")
    if not registry.record_event_handled(entry["request_id"], event_id):
        return None  # another poller already delivered this exact event

    choice = _map_choice(kind, scope, request.allowed_choices)
    entry = registry.update(
        entry["request_id"],
        lambda e: e.update(state="answered", verdict={"kind": kind, "scope": scope,
                                                      "choice": choice, "reply_event": event_id,
                                                      "reply_text": text[:500]},
                           answered_at=_now())) or entry
    _flip_emoji(client, room, entry, approve=(kind == "approve"))
    registry.add_receipt(entry["request_id"],
                         f"verdict {kind} -> choice {choice} delivered to host gate")
    return request.respond(choice)


def request_id_of(entry: dict) -> str:
    return entry["request_id"]
