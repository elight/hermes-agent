#!/usr/bin/env python3
"""Cron fallback for orphaned REQUESTS-channel requests. FLAGS ONLY.

An originator can die mid-request (gateway restart, crash, reclaim). Nothing
else is allowed to judge its requests — Evan's rule 4 says satisfaction is the
originating agent's judgment, and a background auto-judge is exactly what the
design forbids. This scan only:

  - marks approval entries past their expiry as ``expired`` (the host gate is
    already dead by then; late verdicts are never honored),
  - posts one thread note naming the stale request to the authority,
  - marks long-unanswered asks ``orphaned`` (state), so requests_list shows
    them and a human can intervene,
  - NEVER classifies replies, NEVER flips emoji, NEVER unblocks a card.

Flags are idempotent: one flag note per request per calendar day (a receipt
marker gates reposts). Exit codes: 0 quiet or all flagged; 2 means the room
or credentials were unusable AND there was something to flag (cron alerting).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.approvals.matrix_requests import registry, transport
from plugins.approvals.matrix_requests.matrix_http import MatrixError

LIVE = registry.LIVE_STATES + ("orphaned",)


def _orphan_after() -> int:
    cfg = transport.plugin_config()  # total: returns {} when config is unreadable
    try:
        return max(300, int(cfg.get("orphan_after_seconds") or 3600))
    except (TypeError, ValueError):
        return 3600


def scan(now: float | None = None) -> tuple[list[str], bool]:
    """Return (human-readable actions, transport_ok)."""
    now = now if now is not None else time.time()
    threshold = _orphan_after()
    entries = registry.load()["entries"]

    stale = []
    for entry in entries.values():
        state = entry.get("state", "")
        if state in registry.TERMINAL_STATES:
            continue
        expired_approval = (entry.get("kind") == "approval"
                            and entry.get("expires_at")
                            and now > float(entry["expires_at"]))
        anchor = float(entry.get("answered_at") or entry.get("created_at") or 0)
        too_old = (now - anchor) > threshold
        if expired_approval or too_old:
            stale.append((entry, expired_approval))

    if not stale:
        return [], True

    room = ""
    client = None
    try:
        room = transport.resolve_room_id()
        client = transport.build_client()
    except (transport.TransportConfigError, MatrixError):
        client = None  # registry marking still proceeds; posting cannot

    authority = transport.resolve_authority()  # total: falls back to DEFAULT_EVAN

    actions: list[str] = []
    transport_ok = True
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    for entry, expired_approval in stale:
        rid = entry.get("request_id", "?")
        marker = f"orphan-flagged:{day}"
        if expired_approval:
            registry.update(rid, lambda e: e.update(state="expired"))
        if not registry.add_receipt(rid, marker):
            actions.append(f"{rid}: already flagged {day}, skipped")
            continue
        if expired_approval:
            body = (f"⌛ APPROVAL EXPIRED ({rid}): the gate window closed; a "
                    f"late verdict will NOT be honored. Re-run the command to "
                    f"ask fresh. Owner: {entry.get('owner_profile', '?')}")
        else:
            body = (f"⚠️ ORPHANED REQUEST ({rid}, {entry.get('kind')}): nobody "
                    f"is waiting on this thread any more — the originating "
                    f"agent looks dead. Your answer is still recorded here, "
                    f"but a human must revive the owner. Flags only; nothing "
                    f"was auto-judged. Owner: {entry.get('owner_profile', '?')}")
            registry.update(rid, lambda e: e.update(state="orphaned"))
        root = entry.get("root_event_id", "")
        if client and room and root:
            try:
                client.send_text(room, body,
                                 mentions=[authority] if authority else None,
                                 thread_root=root)
                actions.append(f"{rid}: flagged in-thread")
            except MatrixError as exc:
                transport_ok = False
                actions.append(f"{rid}: flagged in registry only "
                               f"(post failed: {exc.errcode or exc.status})")
        else:
            transport_ok = False
            actions.append(f"{rid}: flagged in registry only (no room/client)")
    return actions, transport_ok


def main() -> int:
    actions, ok = scan()
    for line in actions:
        print(line)
    if not actions:
        print("[SILENT]")
        return 0
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
