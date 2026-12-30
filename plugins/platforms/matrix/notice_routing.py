"""Matrix rules that keep machine text from starting agent turns.

* **Peer bots wake an agent only by naming it.** A sender listed in ``bot_users`` (or
  ``agent_user_ids``) is heard only when its own text directly @mentions this account: in rooms,
  threads and DMs alike. ``@room``, thread membership, a reply and a quoted mention do not count, and a
  peer's slash command is never run.
* **@room is the owner's.** Once peers are configured, a room-wide mention wakes this agent only when
  the configured authority sent it.
* **The notice room is write-only.** With ``notice_room`` set, runtime notices go there as ``m.notice``
  instead of into the conversation, and nothing said there is ever heard.

Imports nothing from the adapter; the adapter passes itself in.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from gateway.platforms._shared import csv_set

logger = logging.getLogger(__name__)

_ROOM_NAME_TIMEOUT_SECONDS = 5.0
_MX_REPLY_RE = re.compile(r"<mx-reply>.*?</mx-reply>", re.IGNORECASE | re.DOTALL)
# "/stop", "!model x" -- but not a path ("/mnt/data") or prose ("! careful").
_COMMAND_RE = re.compile(r"^[/!][A-Za-z][\w-]*(?=\s|$)")


def parse_peer_bots(config: Any, echo_roster: frozenset[str]) -> frozenset[str]:
    """Lowercased MXIDs of peer agents: ``bot_users`` plus the echo guard's roster."""
    raw = (getattr(config, "extra", None) or {}).get("bot_users")
    return frozenset(str(u).strip().lower() for u in csv_set(raw or "") if str(u).strip()) | echo_roster


def is_peer_bot(adapter: Any, sender: str) -> bool:
    return (sender or "").strip().lower() in adapter._peer_bots


def _own_text(body: str) -> str:
    """``body`` without a leading ``> quoted`` reply fallback."""
    if not body.startswith(">"):
        return body
    lines = body.split("\n")
    while lines and lines[0].startswith(">"):
        lines.pop(0)
    return "\n".join(lines).strip()


def directly_mentions(user_id: str, content: dict) -> bool:
    """True when the sender's own words address ``user_id``. ``@room`` never counts."""
    if not user_id:
        return False
    me = user_id.lower()
    mentions = content.get("m.mentions")
    user_ids = mentions.get("user_ids") if isinstance(mentions, dict) else None
    if isinstance(user_ids, list) and me in {str(u).lower() for u in user_ids}:
        return True
    whole_id = re.compile(re.escape(me) + r"(?![\w-]|[.:]\w)")
    html = _MX_REPLY_RE.sub("", str(content.get("formatted_body") or "")).lower()
    return bool(whole_id.search(_own_text(str(content.get("body") or "")).lower())
                or re.search(r"matrix\.to/#/" + whole_id.pattern, html))


def peer_drop_reason(adapter: Any, sender: str, content: dict) -> Optional[str]:
    """Why a peer bot's message must not start a turn, or None when it may."""
    if not is_peer_bot(adapter, sender):
        return None
    if not directly_mentions(adapter._user_id, content):
        return "no direct @mention"
    if _COMMAND_RE.match(adapter._strip_mention(_own_text(str(content.get("body") or ""))).lstrip(" ,:")):
        return "slash command"
    return None


def drop_unowned_room_mention(adapter: Any, sender: str, content: dict) -> dict:
    """``content`` without its ``@room`` flag unless the authority sent it. No peers configured: unchanged."""
    mentions = content.get("m.mentions")
    if not (adapter._peer_bots and isinstance(mentions, dict) and mentions.get("room") is True):
        return content
    if adapter._is_requests_authority(sender):
        return content
    return {**content, "m.mentions": {k: v for k, v in mentions.items() if k != "room"}}


async def _origin_label(adapter: Any, chat_id: str) -> str:
    agent = adapter._user_localpart() or "hermes"
    try:
        identity = await asyncio.wait_for(adapter._resolve_room_identity(chat_id), _ROOM_NAME_TIMEOUT_SECONDS)
        name = str(getattr(identity, "display_name", "") or "").strip()
    except Exception as exc:
        logger.debug("Matrix: no name for notice origin %s: %s", chat_id, exc)
        name = ""
    return f"[{agent} · {name or chat_id}]"


async def post_notice(adapter: Any, chat_id: str, text: str) -> None:
    """Post ``text`` to the notice room, labelled with where it came from. A failure is logged and goes
    no further: falling back to the conversation is exactly what this room exists to prevent."""
    room = adapter._notice_room
    try:
        body = text if chat_id == room else f"{await _origin_label(adapter, chat_id)} {text}"
        for chunk in adapter.truncate_message(
                adapter.format_message(body), adapter.max_message_length, len_fn=adapter.message_len_fn):
            content = adapter._build_text_message_content(chunk, msgtype="m.notice")
            content.pop("m.mentions", None)  # a notice pings nobody
            await adapter._send_room_message(room, content)
    except Exception as exc:
        logger.warning("Matrix: could not post to notice room %s: %s; notice from %s was: %.500s",
                       room, exc, chat_id, text)
