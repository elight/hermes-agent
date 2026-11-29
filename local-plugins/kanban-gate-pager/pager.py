"""The pager's per-tick work: claim new gate events, page the ones waiting on Evan.

Three deliberate choices are load-bearing (README.md carries the full case):

* We read ``task_events``, not lifecycle hooks. ``gave_up`` and
  ``review_requested`` fire no hook at all — they exist only as events — so the
  events table is the single complete surface for "a card now waits on a human".
* The watermark is persisted between ticks, keyed by the board's resolved DB
  path. That is what makes the page once-per-gate-entry instead of once-per-tick:
  a parked card's later ticks see no new events and stay silent.
* Delivery shells out to ``hermes -p ops send`` — the one Matrix path proven to
  carry the real ``m.mentions`` field (notify-evan-matrix; PR #32). A plugin
  must not re-implement the adapter, or it silently regresses the mention.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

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


def _watermark_path(db_path: Path) -> Path:
    """One watermark per physical DB, not per slug: several slugs can pin one
    file, and a per-slug watermark would page that board's events twice."""
    digest = hashlib.sha256(str(db_path).encode("utf-8")).hexdigest()[:16]
    return _state_dir() / f"{digest}.watermark"


def _read_watermark(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_watermark(path: Path, value: int) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(value), encoding="utf-8")
    tmp.replace(path)


# -------------------------------------------------------------- the scan --

def tick_board(slug: str) -> int:
    """Page every gate event committed since this board's last tick.

    Returns the number of pages sent. The watermark advances after the sends,
    never before: a crash mid-tick re-pages rather than silently dropping a
    page (duplicate pings are recoverable; a silent gate is the failure this
    card exists to fix).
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
        return 0
    events, head = scan

    sent = 0
    for event in events:
        page = build_page(cfg, slug, event)
        if page is None:
            continue
        if send_page(cfg, page):
            sent += 1
    _write_watermark(_watermark_path(db_path), head)
    return sent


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
    exit-0 without an id is NOT proof of delivery)."""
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
