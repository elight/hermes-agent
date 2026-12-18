"""Learn thread roots this Matrix account posted, from the /sync echo (t_05dbe1d3, t_065746af).

Two lanes, one mechanism. Matrix ``/sync`` echoes events sent by our own other
sessions back as ordinary timeline events, and the adapter's self-sender drop
branch harvests that echo into the persistent ``ThreadParticipationTracker``.

REQUESTS lane (t_05dbe1d3, unchanged): the sender script files an approval ask
with the SAME Matrix account the profile's adapter signs in with, but straight
against the client API. The adapter never sees that send, so the root's event id
never enters the tracker, and ``_requests_room_may_hear`` reads the authority's
later plain thread reply as a foreign thread and drops it silently (live loss:
event $Ma75i7K3_EfQhMMse8Q51M4nGG846fLpROHa-63SdaM, 2026-12-11 23:11:02 UTC —
the verdict existed, the asking seat never woke).

General lane (t_065746af): the owner bypass (t_ed217eb1) fires on tracker
membership, but outside the REQUESTS room the bot's own top-level ALERTS/ALL
post never entered the tracker — so the authority's FIRST un-@'d reply-in-thread
died at the require_mention gate and only the second reply woke the seat. This
lane marks own sends in every room whose mention gate can consult the tracker,
gated on ``thread_require_mention`` being on. That gate is what keeps the
bot<->bot loop safe: tracker membership exempts EVERYONE from the require_mention
gate, so a profile that deliberately lets anyone reply un-@'d inside bot threads
(``thread_require_mention=false``) must get NO new markings — its behavior stays
byte-identical to before this lane existed. A profile with the flag on drops
everyone but the authority inside its own threads anyway (the shipped thread
gate), so learning our own roots opens no lane there.

Scope guards keep the blast radius at zero elsewhere: the requests lane learns
only when requests-room deafness is armed and only inside the requests room; the
general lane skips free-response rooms, DMs, and rooms outside the room
whitelist, because the hearing gate never consults the tracker there and a mark
would only churn the capped tracker (_MAX_TRACKED); reactions (``m.annotation``)
and edits (``m.replace``) annotate, they never root; and an unresolved own MXID
never learns (``_is_self_sender`` fails closed by claiming every sender is us
until whoami resolves — ownership is never guessed). The marking records event
ids only: it wakes no session, adds no relay path, and non-authority senders
stay deaf because the hearing rules still check the sender first.

Module contract (same as echo_guard.py): import nothing from the adapter; the
adapter passes itself in explicitly.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _thread_identity_of(content: dict, event: Any) -> str:
    """Thread root this own-account event belongs to; ``""`` when it roots nothing.

    An in-thread echo roots at its ``m.thread`` target; a top-level event roots
    at its own id (any event can be a thread root); edits (``m.replace``) and
    reactions (``m.annotation``) annotate other events — their ids must never
    enter the tracker, or an edit of a foreign thread would claim it as ours.
    """
    if content.get("msgtype") == "m.reaction":
        return ""
    relates_to = content.get("m.relates_to")
    relates_to = relates_to if isinstance(relates_to, dict) else {}
    rel_type = relates_to.get("rel_type")
    if rel_type == "m.thread":
        return str(relates_to.get("event_id") or "")
    if rel_type:
        return ""  # m.replace (edit) or m.annotation: they annotate, they are not roots
    return str(getattr(event, "event_id", "") or "")


def _hearing_room(adapter: Any, room_id: str) -> bool:
    """True when a root marked in *room_id* could ever matter to the hearing gate.

    Churn guard for the capped tracker (``_MAX_TRACKED``): skip rooms whose
    non-DM gate never consults it. Rooms outside the whitelist die at the room
    check before the tracker is read; free-response rooms are never mention-
    gated; DMs bypass the mention gates entirely. A mark in any of them is pure
    eviction pressure on real thread entries.
    """
    if adapter._allowed_rooms and room_id not in adapter._allowed_rooms:
        return False
    if room_id in adapter._free_rooms:
        return False
    if adapter._dm_rooms.get(room_id):
        return False
    return True


async def learn_own_roots(adapter: Any, event: Any, room_id: str) -> None:
    """Record the thread identity of an own-account message seen in the /sync echo.

    Called from the adapter's self-sender drop branch — the /sync echo of a send
    this account performed (out-of-band or not).
    """
    if not adapter._user_id:
        return
    content = getattr(event, "content", None)
    if content is None:
        return
    if not isinstance(content, dict):
        content = content.serialize() if hasattr(content, "serialize") else None
    if not isinstance(content, dict):
        return
    root = _thread_identity_of(content, event)
    if not root:
        return
    if adapter._requests_deaf and bool(adapter._requests_room_id) and room_id == adapter._requests_room_id:
        # REQUESTS lane (t_05dbe1d3), byte-for-byte the shipped contract.
        await adapter._threads.mark_async(root)
        logger.debug("Matrix: learned own ask root %s in %s (out-of-band send echo)", root, room_id)
        return
    if adapter._thread_require_mention and _hearing_room(adapter, room_id):
        # General lane (t_065746af): own sends become known roots the moment the
        # sync echoes them — and the echo precedes every reply to the root in the
        # same room timeline, so the authority's FIRST un-@'d reply-in-thread is
        # heard. Loop-safe by the thread_require_mention gate (module docstring).
        await adapter._threads.mark_async(root)
        logger.debug(
            "Matrix: learned own root %s in %s (own-send echo, thread_require_mention on)", root, room_id)
