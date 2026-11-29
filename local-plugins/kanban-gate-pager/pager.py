"""The pager's per-tick work: queue pages for gate events waiting on Evan.

Four deliberate choices are load-bearing (README.md carries the full case):

* We read ``task_events``, not lifecycle hooks. ``gave_up`` and
  ``review_requested`` fire no hook at all — they exist only as events — so the
  events table is the single complete surface for "a card now waits on a human".
* The watermark is persisted between ticks, keyed by the board's resolved DB
  path. That is what makes the page once-per-gate-entry instead of once-per-tick:
  a parked card's later ticks see no new events and stay silent.
* Delivery shells out to ``hermes -p ops send`` — the one Matrix path proven to
  carry the real ``m.mentions`` field (notify-evan-matrix; PR #32). A plugin
  must not re-implement the adapter, or it silently regresses the mention.
* Delivery runs on the pager's own worker thread, off the dispatcher thread
  (a cold CLI start alone costs 5-7 s and a send up to ``send_timeout_seconds``,
  and one dispatcher tick paces every board). Before the watermark advances,
  every page is durable in ``pending.json``; the worker removes a record only
  once the CLI returns a ``message_id``. A failed send is therefore retried —
  by the worker on its backoff, and by the next process after a crash — never
  dropped. At-least-once is deliberate: duplicate pings are recoverable, a
  silent gate is not.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

PLUGIN_NAME = "kanban-gate-pager"

# Defaults are this fleet's live facts (notify-evan-matrix skill, 2026-11-29):
# the ops profile owns the Matrix credentials; its home channel is the one room
# both @ops and Evan are in. Any of it can be overridden in config.yaml under
# kanban.gate_pager.
DEFAULTS = {
    "enabled": True,
    "evan_mention": "@evan:llmbox.tail291e4.ts.net",
    "send_profile": "ops",
    "room": "!1tS0ALgdYkJePogJYpXvB9oexwGWjN8SpdfzQbaRCng",
    "hermes_bin": "hermes",
    "human_block_kinds": ["needs_input", "capability"],
    "human_reviewers": ["evan"],
    "send_timeout_seconds": 60,
    # Delivery worker: a failed send retries after retry_backoff_seconds,
    # doubled per attempt up to max_retry_backoff_seconds; poll_seconds bounds
    # how long a due retry waits when no tick wakes the worker first.
    "retry_backoff_seconds": 30.0,
    "max_retry_backoff_seconds": 900.0,
    "poll_seconds": 5.0,
}

# Event kinds that mean "a human is now the critical path". ``dependency_wait``
# is deliberately NOT here (a card waiting on another card is not waiting on
# Evan); ``crashed``/``timed_out`` are not either — those are retried by the
# dispatcher, not handed to a human.
_BLOCKING_KINDS = ("blocked", "block_loop_detected")


# ---------------------------------------------------------------- config --

def settings() -> dict[str, Any]:
    """``kanban.gate_pager`` merged over defaults; an unreadable config pages
    with defaults rather than silently going dark."""
    cfg: dict[str, Any] = {}
    try:
        from hermes_cli.config import load_config_readonly

        user = load_config_readonly() or {}
        section = user.get("kanban", {})
        if isinstance(section, dict):
            section = section.get("gate_pager", {})
            if isinstance(section, dict):
                cfg = section
    except Exception as exc:
        # Config is the softest surface there is: unreadable → defaults, never dark.
        logger.warning("kanban-gate-pager: config unreadable, using defaults: %s", exc)
    merged = dict(DEFAULTS)
    merged.update(cfg or {})
    return merged


# ------------------------------------------------------------- watermark --

def _state_dir() -> Path:
    from plugins.plugin_storage import plugin_data_dir

    return plugin_data_dir(PLUGIN_NAME)


def _db_digest(db_path: Path) -> str:
    """Stable identity for a physical board DB (see ``_watermark_path``)."""
    return hashlib.sha256(str(db_path).encode("utf-8")).hexdigest()[:16]


def _watermark_path(db_path: Path) -> Path:
    """One watermark per physical DB, not per slug: several slugs can pin one
    file, and a per-slug watermark would page that board's events twice."""
    return _state_dir() / f"{_db_digest(db_path)}.watermark"


def _read_watermark(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_watermark(path: Path, value: int) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(value), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------- delivery queue --
#
# One durable JSON file, shared by every board, drained by a worker thread.
# The tick is a producer: it appends gate pages and never sends. The worker
# is the sender: it claims the oldest due record, attempts it, and removes
# it only once the CLI reports a message_id.
#
# Mutual exclusion lives in the filesystem, not in a module-level lock: a
# plugin reload (``discover_plugins(force=True)``) can leave a previous
# module instance's worker running alongside the new one, and two gateway
# processes are possible in dev. ``flock`` (precedent: plugins_state.py) plus
# an in-queue ``claimed_at`` stamp make one record deliver exactly once
# regardless of how many pollers share the file. A claim older than
# ``send_timeout_seconds`` + slack is dead — the holder crashed — and becomes
# claimable again, so a crash mid-send redelivers rather than wedging the
# queue. All writes are tmp+rename.

_QUEUE_LOCK = threading.Lock()
_WAKE = threading.Event()
_WORKER: Optional[threading.Thread] = None

try:
    import fcntl
except ImportError:  # pragma: no cover — non-POSIX dev hosts: process-local only
    fcntl = None  # type: ignore[assignment]


@contextlib.contextmanager
def _queue_locked() -> Iterator[None]:
    """Exclusive access to pending.json across threads, module re-imports,
    and processes sharing the file. Degrades to the process lock where
    ``fcntl`` is unavailable (Windows dev boxes; the fleet is POSIX)."""
    with _QUEUE_LOCK:
        if fcntl is None:
            yield
            return
        with open(_state_dir() / "queue.lock", "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _pending_path() -> Path:
    return _state_dir() / "pending.json"


def _claim_stale_seconds(cfg: dict[str, Any]) -> float:
    """A claim whose holder has not finished within the send timeout plus
    slack is abandoned: the sender died with it."""
    return float(cfg["send_timeout_seconds"]) + 30.0


def _read_pending(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_pending(path: Path, records: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(records), encoding="utf-8")
    tmp.replace(path)


def _enqueue(slug: str, db_path: Path, pages: list[tuple[int, str]]) -> int:
    """Durably append ``(event_id, page)`` records; returns how many were new.

    Keyed ``db-digest:event-id`` so a crash between the enqueue and the
    watermark write replays the rescan without duplicating a page: the dedup
    that used to live only in the watermark now lives in the queue key too.
    """
    if not pages:
        return 0
    digest = _db_digest(db_path)
    now = time.time()
    path = _pending_path()
    with _queue_locked():
        records = _read_pending(path)
        known = {str(r.get("key")) for r in records}
        added = 0
        for event_id, page in pages:
            key = f"{digest}:{event_id}"
            if key in known:
                continue
            records.append({"key": key, "slug": slug, "page": page, "attempts": 0, "due": now})
            added += 1
        if added:
            _write_pending(path, records)
    if added:
        _WAKE.set()
    return added


def _ensure_worker() -> None:
    global _WORKER
    with _QUEUE_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(
            target=_delivery_loop, name="kanban-gate-pager", daemon=True
        )
        _WORKER.start()


def _claim_due(cfg: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Claim the oldest due record: stamp ``claimed_at`` durably, then return
    it. Other pollers skip live claims, so a record in flight sends once; a
    claim older than the send timeout plus slack belongs to a dead sender and
    goes back into circulation (at-least-once)."""
    now = time.time()
    stale_after = _claim_stale_seconds(cfg)
    with _queue_locked():
        path = _pending_path()
        records = _read_pending(path)
        due = [
            r
            for r in records
            if float(r.get("due", 0.0)) <= now
            and now - float(r.get("claimed_at", 0.0)) >= stale_after
        ]
        if not due:
            return None
        due.sort(key=lambda r: (float(r.get("due", 0.0)), str(r.get("key", ""))))
        record = due[0]  # the same dict object held in records
        record["claimed_at"] = now
        _write_pending(path, records)
    return record


def _mark_delivered(key: str) -> None:
    path = _pending_path()
    with _queue_locked():
        records = _read_pending(path)
        remaining = [r for r in records if r.get("key") != key]
        if len(remaining) != len(records):
            _write_pending(path, remaining)


def _mark_failed(key: str, cfg: dict[str, Any]) -> None:
    path = _pending_path()
    with _queue_locked():
        records = _read_pending(path)
        for r in records:
            if r.get("key") != key:
                continue
            attempts = int(r.get("attempts", 0)) + 1
            backoff = float(cfg["retry_backoff_seconds"]) * (2 ** min(attempts - 1, 16))
            r["attempts"] = attempts
            r["due"] = time.time() + min(backoff, float(cfg["max_retry_backoff_seconds"]))
            r.pop("claimed_at", None)  # the holder survived; it may claim again
        _write_pending(path, records)


def _delivery_loop() -> None:
    """The pager's only sender. Runs off the dispatcher thread, forever."""
    while True:
        try:
            cfg = settings()
            if not cfg.get("enabled", True):
                _WAKE.wait(float(cfg["poll_seconds"]))
                _WAKE.clear()
                continue
            record = _claim_due(cfg)
            if record is None:
                _WAKE.wait(float(cfg["poll_seconds"]))
                _WAKE.clear()
                continue
            if send_page(cfg, str(record["page"])):
                _mark_delivered(str(record["key"]))
            else:
                _mark_failed(str(record["key"]), cfg)
                logger.warning(
                    "kanban-gate-pager: page %s failed (attempt %s), will retry",
                    record["key"], record.get("attempts", 0) + 1,
                )
        except Exception:  # the worker must outlive every bad tick and send
            logger.exception("kanban-gate-pager: delivery loop iteration failed")
            time.sleep(1.0)


# -------------------------------------------------------------- the scan --

def tick_board(slug: str) -> int:
    """Queue every gate event committed since this board's last tick.

    Returns the number of new pages enqueued (delivery happens on the worker
    thread, never here). Durability order is the contract: pages land in
    ``pending.json`` *before* the watermark advances, so the advance can never
    strand a page — the only ways to lose a gate are to never scan it (watermark
    not yet advanced — retried next tick) or to lose the queue file (same file
    the watermark lives in). A crash after enqueue, before delivery, re-pages
    from the queue on the next process; duplicate pings are recoverable, a
    silent gate is the failure this card exists to fix.
    """
    cfg = settings()
    if not cfg.get("enabled", True):
        return 0

    from hermes_cli.kanban_db import kanban_db_path  # private, deliberate: README

    db_path = Path(kanban_db_path(board=slug))
    if not db_path.exists():
        return 0

    scan = _new_events(db_path, slug)
    if scan is None:  # first sight: seeded at the head, never page history
        _maybe_resume_delivery()
        return 0
    events, head = scan

    pages: list[tuple[int, str]] = []
    for event in events:
        page = build_page(cfg, slug, event)
        if page is not None:
            pages.append((int(event["id"]), page))
    added = _enqueue(slug, db_path, pages)
    _write_watermark(_watermark_path(db_path), head)
    _maybe_resume_delivery()
    return added


def _maybe_resume_delivery() -> None:
    """Start (or wake) the delivery worker whenever the queue holds work.

    Cheap read per tick; this is also how pages left queued by a crashed or
    restarted gateway get moving again without waiting for a new gate event.
    """
    if _read_pending(_pending_path()):
        _WAKE.set()
        _ensure_worker()


def _new_events(db_path: Path, slug: str) -> Optional[tuple[list[dict[str, Any]], int]]:
    """``(rows past the watermark, new head)``, oldest first; ``None`` on first
    sight of the board (the seed case — that watermark IS written here, since
    seeding carries no page to protect)."""
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    try:
        head_row = conn.execute("SELECT MAX(id) AS head FROM task_events").fetchone()
        head = int(head_row["head"] or 0) if head_row else 0
        watermark = _read_watermark(_watermark_path(db_path))
        if watermark is None:
            _write_watermark(_watermark_path(db_path), head)
            logger.info("kanban-gate-pager: seeded watermark for board %s at event %d", slug, head)
            return None
        if head <= watermark:
            return [], head
        rows = conn.execute(
            "SELECT e.id, e.task_id, e.kind, e.payload, t.title "
            "FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id "
            "WHERE e.id > ? ORDER BY e.id",
            (watermark,),
        ).fetchall()
        return [dict(row) for row in rows], head
    finally:
        conn.close()


# ------------------------------------------------------------ the pages --

def _payload(event: dict[str, Any]) -> dict[str, Any]:
    try:
        raw = json.loads(event.get("payload") or "{}")
        return raw if isinstance(raw, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _clip(value: Any, limit: int = 500) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_page(cfg: dict[str, Any], slug: str, event: dict[str, Any]) -> Optional[str]:
    """The Matrix message for one event, or ``None`` when it waits on no human.

    Line 1 is the bare full-MXID mention and nothing else — the Matrix adapter
    lifts a bare MXID into ``m.mentions`` (MSC3952) but skips anything inside
    formatting, and a mention that does not notify is worse than no message:
    it reads as delivered.
    """
    kind = event.get("kind")
    payload = _payload(event)
    title = _clip(event.get("title") or "<task deleted>", 200)
    task_id = event.get("task_id") or "?"
    board_line = _board_line(slug)

    if kind in _BLOCKING_KINDS:
        block_kind = payload.get("kind")
        human_kinds = {str(k).lower() for k in cfg["human_block_kinds"]}
        if block_kind is not None and str(block_kind).lower() not in human_kinds:
            return None  # dependency (never reaches this kind) / transient / future kinds
        headline = (
            f"Card blocked ({block_kind or 'untyped'}) — waiting on you"
            if kind == "blocked"
            else f"Block loop: card sent to triage ({block_kind or 'untyped'}) — waiting on you"
        )
        reason = _clip(payload.get("reason") or "(no reason given)")
    elif kind == "gave_up":
        failures = payload.get("failures", "?")
        limit = payload.get("effective_limit", "?")
        headline = f"Card gave up after {failures} failures (limit {limit}) — waiting on you"
        reason = _clip(payload.get("error") or payload.get("trigger_outcome") or "(no error recorded)")
    elif kind == "review_requested":
        reviewer = str(payload.get("reviewer") or "").lower()
        if reviewer not in {str(r).lower() for r in cfg["human_reviewers"]}:
            return None  # waiting on an agent reviewer (Levi), not on Evan
        headline = f"Review requested by {payload.get('implementer') or '?'} — waiting on you"
        reason = _clip(payload.get("summary") or "(no summary given)")
    else:
        return None

    return (
        f"{cfg['evan_mention']}\n"
        f"{headline}\n"
        f"\n"
        f"Title: {title}\n"
        f"Card: {task_id}\n"
        f"Board: {board_line}\n"
        f"Reason: {reason}\n"
    )


def _board_line(slug: str) -> str:
    """``slug ("Display Name")`` — slug for machines, display name for the phone."""
    try:
        from hermes_cli.kanban_db import read_board_metadata  # private, deliberate: README

        name = str(read_board_metadata(slug).get("name") or "").strip()
    except Exception:
        # Decoration must never cost a page: slug alone still notifies.
        name = ""
    return f'{slug} ("{name}")' if name else slug


# ------------------------------------------------------------- delivery --

def send_page(cfg: dict[str, Any], page: str) -> bool:
    """One Matrix send through ``hermes -p <profile> send``. True when the CLI
    reported a ``message_id`` (the notify-evan-matrix ground truth; a bare
    exit-0 without an id is NOT proof of delivery).

    Called only from the delivery worker — ``send_timeout_seconds`` bounds that
    thread's stall, never the dispatcher's. A ``False`` here means "retry", not
    "drop": the caller keeps the queue record for another attempt.
    """
    target = f"matrix:{cfg['room']}"
    argv = [
        str(cfg["hermes_bin"]), "-p", str(cfg["send_profile"]), "send",
        "--to", target, "--file", "", "--json",
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(page)
        body_path = f.name
    argv[argv.index("--file") + 1] = body_path
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, check=False,
            timeout=float(cfg["send_timeout_seconds"]),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("kanban-gate-pager: send failed (%s): %s", target, exc)
        return False
    finally:
        Path(body_path).unlink(missing_ok=True)
    try:
        ok = bool(json.loads(proc.stdout).get("message_id"))
    except (json.JSONDecodeError, ValueError):
        ok = False
    if not ok:
        logger.error(
            "kanban-gate-pager: send to %s returned no message_id (rc=%s): %s",
            target, proc.returncode, _clip(proc.stdout or proc.stderr, 300),
        )
    return ok
