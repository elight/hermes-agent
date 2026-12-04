#!/usr/bin/env python3
"""One-time REQUESTS room setup (idempotent).

Creates the Matrix REQUESTS room, invites the authority (Evan), records the
room id where the plugin and the ops digest read it, and prints the recovery
next-steps. Token auth only — never /login (the homeserver rate-limits login
hard; matrix-gateway-ops skill). Prints no secrets, ever.

    python3 scripts/requests_room_setup.py [--evan @mxid] [--force]

Room id resolution written here (the ops contract, read in this order by the
plugin's transport.resolve_room_id):
  1. plugins.entries.matrix-requests.config.room_id   (config, operator-set)
  2. <hermes home>/state/requests-room.json           (this script writes it)
  3. registry meta room_id                            (this script writes it)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.approvals.matrix_requests import registry, transport
from plugins.approvals.matrix_requests.matrix_http import MatrixClient, MatrixError

DEFAULT_AUTHORITY = os.environ.get("REQUESTS_AUTHORITY", "") or transport.DEFAULT_EVAN
TOPIC = ("Requests an agent needs from the authority. One request = one "
         "thread root with a ❓; the ❓ comes off only on a verdict.")


def _existing_room() -> str:
    fallback = str(registry.meta_get("room_id", "") or "").strip()
    try:
        doc = json.loads(registry.room_file_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"NOTE: existing room file unreadable ({exc}); falling back to registry meta")
        return fallback
    room = str((doc or {}).get("room_id") or "").strip()
    return room or fallback


def setup(evan: str, force: bool) -> int:
    try:
        client = transport.build_client()
    except (MatrixError, transport.TransportConfigError) as exc:
        print(f"NO_CREDENTIALS: {exc}")
        return 1

    try:
        me = client.whoami()
    except MatrixError as exc:
        print(f"NO_WHOAMI: {exc}")
        return 1
    print(f"acting as: {me}")

    room = "" if force else _existing_room()
    if room:
        try:
            members = client.joined_members(room)
            print(f"existing REQUESTS room is alive: {room}")
            print(f"joined: {len(members)}")
        except MatrixError as exc:
            print(f"recorded room {room} unreachable ({exc.errcode or exc.status}); "
                  "creating a fresh one")
            room = ""
    if not room:
        try:
            room = client.create_room("REQUESTS", invite=[evan], topic=TOPIC)
        except (MatrixError, KeyError) as exc:
            print(f"CREATE_FAILED: {exc}")
            return 1
        print(f"created room: {room}")

    # Ops contract: the digest script and every profile's transport read this.
    room_file = registry.room_file_path()
    room_file.parent.mkdir(parents=True, exist_ok=True)
    room_file.write_text(json.dumps(
        {"room_id": room, "authority": evan, "recorded_at": time.time()}, indent=1),
        encoding="utf-8")
    registry.meta_set("room_id", room)
    registry.meta_set("authority_user_id", evan)
    print(f"recorded in {room_file} and registry meta")

    # Health warnings — never fatal to the setup, always printed.
    try:
        members = client.joined_members(room)
        if evan not in members:
            print(f"WARN: {evan} has not joined yet (invite pending). Agents "
                  "auto-join only Evan's invites — have Evan join, then "
                  "re-invite each agent profile into this room.")
    except MatrixError as exc:
        print(f"WARN: joined_members failed: {exc}")
    try:
        if client.encryption_state(room) is not None:
            print("WARN: room has m.room.encryption — the bridge paginates "
                  "/messages as JSON and needs this room PLAINTEXT. Create a "
                  "fresh room without encryption (--force); do not enable E2EE.")
    except MatrixError as exc:
        print(f"WARN: encryption_state failed: {exc}")

    print("NEXT STEPS:")
    print("  1. have Evan post one message in the room (proves the path both ways)")
    print("  2. invite every agent profile that must request approvals")
    print("  3. arm the orphan scan cron: scripts/requests_orphan_scan.py")
    print("  4. per profile: security.approval.transport: matrix-requests and")
    print("     plugins.enabled including matrix-requests, then restart")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--evan", default=DEFAULT_AUTHORITY,
                    help=f"authority MXID (default {DEFAULT_AUTHORITY})")
    ap.add_argument("--force", action="store_true",
                    help="create a fresh room even if a live one is recorded")
    args = ap.parse_args(argv)
    return setup(args.evan, args.force)


if __name__ == "__main__":
    raise SystemExit(main())
