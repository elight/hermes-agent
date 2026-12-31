"""Marks runtime-written notices so a chat platform can deliver them away from the conversation.

A notice is text Hermes wrote itself (model fallback, recalled memories, "still working", shutdown,
a failed turn),
as opposed to the model's reply or a prompt someone must answer. An adapter that has somewhere else to
put them sets ``routes_system_notices = True`` and diverts sends whose metadata carries
``system_notice``. On every other adapter these helpers change nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

SYSTEM_NOTICE_KEY = "system_notice"


def routes_system_notices(adapter: Any) -> bool:
    """True only for an adapter that diverts notices (a real ``True``, never a truthy stand-in)."""
    return getattr(adapter, "routes_system_notices", False) is True


def system_notice_metadata(metadata: Optional[dict[str, Any]], adapter: Any) -> Optional[dict[str, Any]]:
    """``metadata`` tagged as a system notice when ``adapter`` diverts them, else unchanged."""
    if not routes_system_notices(adapter):
        return metadata
    return {**(metadata or {}), SYSTEM_NOTICE_KEY: True}


def is_system_notice(metadata: Any) -> bool:
    return isinstance(metadata, dict) and metadata.get(SYSTEM_NOTICE_KEY) is True


def diverting_adapter(runner: Any, source: Any) -> Any:
    """The adapter that would deliver to ``source`` when it diverts notices, else ``None``."""
    resolve = getattr(runner, "_delivery_adapter_for", None)
    adapter = resolve(source) if callable(resolve) else None
    return adapter if routes_system_notices(adapter) else None


async def divert_failed_turn(runner: Any, source: Any, text: Optional[str], event: Any = None) -> bool:
    """Send a failed turn's runtime copy to the notice room. True when it left the conversation, so the
    caller must send nothing there; ``event`` is marked so its processing reaction reports the failure."""
    adapter = diverting_adapter(runner, source) if text else None
    if adapter is None:
        return False
    if event is not None:
        event._turn_failure_diverted = True
    try:
        await adapter.send(source.chat_id, str(text), metadata=system_notice_metadata(None, adapter))
    except Exception:
        logger.warning("Failed-turn notice for %s was not delivered: %s", source.chat_id, text, exc_info=True)
    return True
