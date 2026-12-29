"""Pending-approval ledger: a gate whose waiting process died must leave a trail.

Every approval prompt that reaches a human is recorded here at the delivery receipt and
dropped again by the settle observer when the wait ends (any reason). If the process that
owned the wait dies mid-wait — a gateway restart is the boring case; fleet post-mortem
t_ef5e789b found request ``0a594ec74a294816ad86192d8411c72d`` delivered 16:00 UTC, the
gateway restarted ~19:37, and the wait vanished with ZERO markers — the next startup finds
the record, its owner process gone, and posts an explicit cancellation notice into the same
chat plus a WARNING naming the request, so humans, audits, and the stale-approval watchdog
can all see the death.

No re-arm: the waiting thread died with the process, so re-prompting would promise an
execution that can never happen. Silence is still not consent.

The file lives in the owning profile's home (``approval_pending.json``) so multiplexed
gateways keep one ledger per profile; writes are atomic (tmp + ``os.replace``) and
fsynced, because the whole point is surviving the crash that is about to read it.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from gateway.config import Platform

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "approval_pending.json"
# A restart while the chat transport is down retries the notice on the next two boots, then
# trusts the WARNING markers — a permanently unreachable chat must not page every restart.
_MAX_NOTICE_ATTEMPTS = 3

_LOCK = threading.Lock()


def _home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def profiles_to_serve(multiplex: bool):
    """(profile_name, home) pairs — indirection so callers/tests patch this seam."""
    from hermes_cli.profiles import profiles_to_serve as _impl
    return _impl(multiplex)


def resolve_delivery_transport(platform: Platform, config: Any, adapters: Any):
    """Indirection over :func:`gateway.delivery.resolve_delivery_transport` (patchable seam)."""
    from gateway.delivery import resolve_delivery_transport as _impl
    return _impl(platform, config, adapters)


def get_process_start_time(pid: int):
    """Birth-time fingerprint of *pid* (pid-reuse proof); None when unreadable."""
    from gateway.status import get_process_start_time as _impl
    return _impl(pid)


def ledger_path(home: Optional[Path] = None) -> Path:
    return Path(home or _home()) / LEDGER_FILENAME


# ── file plumbing ────────────────────────────────────────────────────────────────

def _load(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except Exception:
        # A torn ledger must not brick approvals forever: quarantine the body, start clean,
        # and leave the evidence on disk for an audit.
        bad = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            path.rename(bad)
        except OSError:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        logger.warning("approval ledger %s unreadable; quarantined and starting clean", bad if bad.exists() else path,
                       exc_info=True)
        return []
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


def _store(path: Path, entries: list[dict]) -> None:
    tmp = path.with_name(f"{path.name}.tmp")
    payload = json.dumps(entries)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ── the ledger API ───────────────────────────────────────────────────────────────

def record_pending(request_id: str, session_key: str, platform: str, chat_id: str,
                   thread_id: Optional[str] = None, home: Optional[Path] = None) -> bool:
    """Persist one delivered-but-unsettled approval with its owning-process identity.

    Never raises: a ledger failure is logged (the loss of the trail is itself a visibility
    regression) and the delivery it accompanies proceeds.
    """
    if not request_id or not chat_id:
        return False
    entry = {
        "request_id": str(request_id),
        "session_key": str(session_key or ""),
        "platform": str(platform or ""),
        "chat_id": str(chat_id),
        "thread_id": str(thread_id) if thread_id else None,
        "pid": os.getpid(),
        "born": get_process_start_time(os.getpid()),
        "at": time.time(),
    }
    try:
        with _LOCK:
            path = ledger_path(home)
            entries = _load(path)
            if any(e.get("request_id") == entry["request_id"] for e in entries):
                return True
            entries.append(entry)
            _store(path, entries)
        return True
    except Exception:
        logger.warning("approval ledger: could not record pending approval %s", request_id, exc_info=True)
        return False


def drop_pending(request_id: str, home: Optional[Path] = None) -> bool:
    """Remove one settled record. False when it was never recorded or already gone — normal."""
    if not request_id:
        return False
    try:
        with _LOCK:
            path = ledger_path(home)
            entries = _load(path)
            keep = [e for e in entries if e.get("request_id") != str(request_id)]
            if len(keep) == len(entries):
                return False
            _store(path, keep)
        return True
    except Exception:
        logger.warning("approval ledger: could not drop settled approval %s", request_id, exc_info=True)
        return False


def track_pending(request_id: str, session_key: str, platform: str, chat_id: str,
                  thread_id: Optional[str] = None) -> None:
    """Record a delivered approval AND attach the settle observer that drops it again.

    Called from the delivery receipt; attaches via ``observe_gateway_settle`` so every exit
    path (resolved, timeout, session_closed, notify_failed) clears the record without
    replacing the card's own settle hook.
    """
    if not record_pending(request_id, session_key, platform, chat_id, thread_id):
        return
    try:
        from tools.approval import observe_gateway_settle
        observe_gateway_settle(session_key, request_id, lambda reason: drop_pending(request_id))
    except Exception:
        logger.warning("approval ledger: could not attach settle observer for %s", request_id, exc_info=True)


def load_pending(home: Optional[Path] = None) -> list[dict]:
    try:
        with _LOCK:
            return _load(ledger_path(home))
    except Exception:
        logger.warning("approval ledger: load failed", exc_info=True)
        return []


# ── startup reconcile ────────────────────────────────────────────────────────────

def _owner_gone(entry: dict) -> bool:
    """True when the process that asked is provably dead (or its pid was reused).

    Deliberately conservative the other way: a live pid whose birth-time cannot be read is
    KEPT — we never cancel a possibly-live gate on a guess. Malformed entries die (we wrote
    them, so corruption is ours to explain).
    """
    pid = entry.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    if pid == os.getpid():
        return False
    from hermes_cli._subprocess_compat import pid_exists_stdlib
    if not pid_exists_stdlib(pid):
        return True
    born = entry.get("born")
    current = get_process_start_time(pid)
    return born is not None and current is not None and int(born) != int(current)


async def _notify_cancelled(gateway: Any, profile_name: str, entry: dict) -> bool:
    """Post the cancellation notice to the chat that received the (now dead) gate card."""
    from agent.i18n import t
    try:
        platform = Platform(str(entry.get("platform") or ""))
    except ValueError:
        logger.warning("Exec approval %s orphaned by gateway restart: unknown platform %r, notice skipped",
                       entry.get("request_id"), entry.get("platform"))
        return True  # counted as resolved: retrying a value that will never parse is noise
    try:
        transport = resolve_delivery_transport(platform, gateway.config, gateway._adapters_for_profile(profile_name or None))
        if transport is None:
            logger.warning("Exec approval %s orphaned: no live transport for %s — cancellation notice deferred",
                           entry.get("request_id"), platform.value)
            return False
        metadata = {"thread_id": entry["thread_id"]} if entry.get("thread_id") else None
        await transport.send(platform, str(entry["chat_id"]),
                             t("gateway.exec_approval.restart_cancelled_notice", request_id=entry.get("request_id")),
                             metadata=metadata)
        return True
    except Exception:
        logger.warning("Exec approval %s orphaned: cancellation notice could not be delivered (chat=%s)",
                       entry.get("request_id"), entry.get("chat_id"), exc_info=True)
        return False


async def reconcile_orphans(gateway: Any) -> int:
    """Cancel loudly every ledger record whose owner process died before this boot.

    Runs at gateway startup, once per served profile home. The death is marked FIRST (the
    WARNING names the request; the record is dropped) and the chat notice is a courtesy on
    top: notice-delivery failure keeps the record for a bounded number of reboots, but the
    marker never waits for the network. Returns the number of orphans marked.
    """
    try:
        homes = list(profiles_to_serve(bool(getattr(gateway.config, "multiplex_profiles", False))))
    except Exception:
        logger.warning("approval ledger: profile enumeration failed; reconciling the active home only",
                       exc_info=True)
        homes = [("", _home())]
    marked = 0
    for profile_name, home in homes:
        try:
            with _LOCK:
                path = ledger_path(home)
                entries = _load(path)
                dead = [e for e in entries if _owner_gone(e)]
                if dead:
                    _store(path, [e for e in entries if not _owner_gone(e)])
        except Exception:
            logger.warning("approval ledger: reconcile load/partition failed for home %s", home, exc_info=True)
            continue
        for entry in dead:
            marked += 1
            logger.warning("Exec approval %s orphaned by gateway restart (session=%s, chat=%s, dead_pid=%s)",
                           entry.get("request_id"), entry.get("session_key"), entry.get("chat_id"), entry.get("pid"))
            if await _notify_cancelled(gateway, profile_name, entry):
                continue
            attempts = int(entry.get("notice_attempts") or 0) + 1
            if attempts >= _MAX_NOTICE_ATTEMPTS:
                logger.warning("Exec approval %s: cancellation notice unreachable after %d boots; "
                               "dropping the ledger record (the markers above are the trail)",
                               entry.get("request_id"), attempts)
                continue
            entry["notice_attempts"] = attempts
            try:
                with _LOCK:
                    path = ledger_path(home)
                    entries = _load(path)
                    if not any(e.get("request_id") == entry.get("request_id") for e in entries):
                        entries.append(entry)
                        _store(path, entries)
            except Exception:
                logger.warning("approval ledger: could not re-arm notice retry for %s", entry.get("request_id"),
                               exc_info=True)
    return marked
