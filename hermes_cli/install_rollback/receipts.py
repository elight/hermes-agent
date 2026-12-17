"""JSON receipts for checkpoint/restore operations — the ``update_receipt`` pattern.

``logs/update_receipts/`` is the template this mirrors: one JSON file per
operation in ``<root home>/logs/rollback_receipts/``, atomically written,
bounded to the newest few. A receipt is OBSERVABILITY: a receipt that cannot
be written never blocks (or fails) the operation it documents, so every write
is best-effort with the failure visible only in logs.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

RECEIPT_KEEP = 20  # keep the last N rollback receipts (update_receipt keeps 20)
_RECEIPT_GLOB = "rollback_*.json"
_RECEIPT_STAMP_RE = re.compile(r"[^0-9]")


def receipt_dir():
    """The ROOT home's receipt directory — an install change mutates the checkout
    every profile shares, and readers (Desktop, ops scripts) consult the root."""
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "logs" / "rollback_receipts"


def write_receipt(*, kind: str, change_id: str, actor: str, command: str, outcome: str,
                  steps: list[dict], facts: Optional[dict[str, Any]] = None):
    """Persist one receipt; return its path, or None when the write failed.

    ``kind`` is ``checkpoint`` / ``complete`` / ``restore``; ``outcome`` mirrors
    the update-receipt vocabulary (``begun``/``completed``/``ok``/``failed``/
    ``refused``). Never raises: the receipt follows the operation, not the
    other way around.
    """
    from pm.filesystem import durable_write_bytes

    from hermes_cli.install_rollback.manifest import utc_now_iso

    stamp = utc_now_iso()
    payload = {
        "schema": 1,
        "kind": kind,
        "change_id": change_id,
        "actor": actor,
        "command": command,
        "outcome": outcome,
        "created_at": stamp,
        "steps": steps,
        "facts": facts or {},
    }
    try:
        directory = receipt_dir()
        directory.mkdir(parents=True, exist_ok=True)
        digits = _RECEIPT_STAMP_RE.sub("", stamp)[:14]
        path = directory / f"rollback_{digits[:8]}_{digits[8:]}_{os.getpid()}_{change_id}_{kind}.json"
        durable_write_bytes(path, (json.dumps(payload, indent=2, default=str) + "\n").encode("utf-8"))
        _prune(directory)
        return path
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("rollback receipt (%s/%s) could not be written: %s", kind, change_id, exc)
        return None


def _prune(directory) -> None:
    """Drop all but the newest ``RECEIPT_KEEP`` receipts (names start with the stamp)."""
    newest_first = sorted((p for p in directory.glob(_RECEIPT_GLOB) if p.is_file()),
                          key=lambda p: p.name, reverse=True)
    for stale in newest_first[RECEIPT_KEEP:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:  # a receipt we cannot delete is noise, never a failure
            logger.debug("stale rollback receipt %s kept: %s", stale, exc)
