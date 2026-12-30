"""Marks runtime-written notices so a chat platform can deliver them away from the conversation.

A notice is text Hermes wrote itself (model fallback, recalled memories, "still working", shutdown),
as opposed to the model's reply or a prompt someone must answer. An adapter that has somewhere else to
put them sets ``routes_system_notices = True`` and diverts sends whose metadata carries
``system_notice``. On every other adapter these helpers change nothing.
"""

from __future__ import annotations

from typing import Any, Optional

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
