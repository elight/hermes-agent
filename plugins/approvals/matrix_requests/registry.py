"""Flock-guarded JSON registry of REQUESTS-channel requests.

One JSON document at ``<hermes home>/state/requests.json`` shared by every
process that loads the plugin (gateway, CLI sessions, kanban workers). All
mutations run under an exclusive ``flock`` on the sidecar ``.lock`` file so
concurrent workers cannot interleave read-modify-write cycles.

Entry states::

    open      -> mirrored to the room; awaiting the authority's answer
    answered  -> authority's verdict/reply recorded and delivered
    done      -> originator closed the request (❓ redacted, 👍/👎 added)
    expired   -> TTL elapsed; late verdicts are rejected in-thread
    orphaned  -> flagged by the cron scan; needs a human, never auto-judged
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1
TERMINAL_STATES = frozenset({"done", "expired"})
LIVE_STATES = ("open", "answered")

logger = logging.getLogger("matrix_requests.registry")


def home() -> Path:
    override = os.environ.get("HERMES_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from hermes_constants import get_hermes_home

        return get_hermes_home()
    except Exception:
        # Deliberate catch-all: the plugin must stay importable from stdlib-only
        # scripts where the hermes package is not on sys.path.
        logger.debug("requests registry: hermes_constants unavailable; using ~/.hermes",
                     exc_info=True)
        return Path.home() / ".hermes"


def registry_path() -> Path:
    return home() / "state" / "requests.json"


def room_file_path() -> Path:
    """Ops contract: ``state/requests-room.json`` = {"room_id": "!...:host"}
    (the file the ops digest script reads; setup writes both this and meta)."""
    return home() / "state" / "requests-room.json"


def _empty() -> dict:
    return {"schema_version": SCHEMA_VERSION, "meta": {}, "entries": {}}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".json.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _locked_mutate():
    """Read the registry, yield it, and save on clean exit if mutated."""
    import fcntl  # POSIX-only: lazy so this module imports cleanly on Windows

    path = registry_path()
    lock_path = path.with_name(path.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict) or "entries" not in data:
                    data = _empty()
            except (FileNotFoundError, ValueError):
                data = _empty()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                _write(path, data)
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def load() -> dict:
    path = registry_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) and "entries" in data else _empty()
    except (FileNotFoundError, ValueError):
        return _empty()


def get(request_id: str) -> dict | None:
    return load()["entries"].get(request_id)


def create(*, kind: str, question: str, owner_profile: str,
           card_id: str = "", pattern_keys: list[str] | None = None,
           approval_command: str = "", prompt_request_id: str = "",
           room_id: str = "", expires_at: float | None = None,
           extra: dict | None = None, request_id: str = "") -> dict:
    """Insert one entry. ``request_id`` may be pre-generated when a caller
    must reference the id in content it validates BEFORE the entry exists
    (the requests_post format gate composes the body first, then records the
    verdict); omit it for the usual random id."""
    entry = {
        "schema_version": SCHEMA_VERSION,
        "request_id": request_id or ("req-" + uuid.uuid4().hex[:10]),
        "kind": kind,
        "state": "open",
        "question": question,
        "owner_profile": owner_profile,
        "owner_pid": os.getpid(),
        "card_id": card_id,
        "pattern_keys": list(pattern_keys or []),
        "approval_command": approval_command,
        "prompt_request_id": prompt_request_id,
        "room_id": room_id,
        "root_event_id": "",
        "reaction_event_id": "",
        "created_at": time.time(),
        "expires_at": expires_at,
        "answered_at": None,
        "done_at": None,
        "verdict": None,
        "handled_event_ids": [],
        "receipts": [],
        "replies": [],
    }
    if extra:
        entry.update(extra)
    with _locked_mutate() as data:
        data["entries"][entry["request_id"]] = entry
    return entry


def update(request_id: str, mutate) -> dict | None:
    """Apply ``mutate(entry)`` under the lock; returns the post-mutation copy."""
    outcome: dict = {"entry": None}

    def _m(entry: dict) -> None:
        mutate(entry)
        outcome["entry"] = dict(entry)

    with _locked_mutate() as data:
        entry = data["entries"].get(request_id)
        if entry is not None:
            _m(entry)
    return outcome["entry"]


def record_event_handled(request_id: str, event_id: str) -> bool:
    """True on FIRST claim of this event id (False = already handled / gone).

    Idempotency gate every poller in every process hits before delivering a
    verdict, so N waiters on one room produce exactly one delivery.
    """
    box = {"claimed": False}

    def mutate(entry: dict) -> None:
        if not event_id:
            return  # no identity => nothing to dedupe on; never claim
        if event_id in entry["handled_event_ids"]:
            return
        entry["handled_event_ids"].append(event_id)
        box["claimed"] = True

    out = update(request_id, mutate)
    return bool(out and box["claimed"])


def find(match, states: tuple[str, ...] | None = None) -> list[dict]:
    """Return copies of entries for which ``match(entry)`` is truthy."""
    out = []
    for entry in load()["entries"].values():
        if states is not None and entry.get("state") not in states:
            continue
        try:
            if match(entry):
                out.append(dict(entry))
        except Exception:
            # Deliberate catch-all boundary: one malformed entry (or caller
            # predicate bug) must not abort the whole scan of the shared file.
            logger.warning("requests registry: match predicate failed for entry %s",
                           entry.get("request_id", "?"), exc_info=True)
            continue
    out.sort(key=lambda e: e.get("created_at", 0))
    return out


def find_by_root_event(root_event_id: str) -> dict | None:
    if not root_event_id:
        return None
    hits = find(lambda e: e.get("root_event_id") == root_event_id, states=LIVE_STATES)
    return hits[-1] if hits else None


def add_receipt(request_id: str, receipt: str) -> bool:
    """Append a receipt line if not already present; True if appended."""
    box = {"added": False}

    def mutate(entry: dict) -> None:
        if receipt in entry["receipts"]:
            return
        entry["receipts"].append(receipt)
        box["added"] = True

    update(request_id, mutate)
    return box["added"]


def add_reply(request_id: str, reply: dict) -> bool:
    """Record an authority thread reply; deduped by event id."""
    box = {"added": False}

    def mutate(entry: dict) -> None:
        if reply.get("event_id") and reply["event_id"] in [
                r.get("event_id") for r in entry["replies"]]:
            return
        entry["replies"].append(reply)
        box["added"] = True

    update(request_id, mutate)
    return box["added"]


def meta_get(key: str, default=None):
    return load()["meta"].get(key, default)


def meta_set(key: str, value) -> None:
    with _locked_mutate() as data:
        if data["meta"].get(key) != value:
            data["meta"][key] = value
