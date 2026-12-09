"""Hallucination guard for completion-time task-id citations (t_2d88ece9).

Split out of ``hermes_cli.kanban_db`` (facade re-exports every name here, so
``kb._missing_task_ids`` / ``kb.HallucinatedCardsError`` stay canonical). The
fix this module carries: existence resolves FLEET-WIDE — an id is real if a
``tasks`` row exists on any board DB of this host (all statuses, archived rows
included, boards archived under ``boards/_archived/``, and the legacy
pre-boards DB at the kanban home root). The old own-board-only check flagged
~88% of cross-board citations as hallucinations.

Authorship trust is NOT widened: a created_cards claim for a real row created
by another profile is still a phantom. Existence widening never turns a
citation into a pass.

Near-misses get a distinct rule: a cited id that is a strict prefix of exactly
one id on the *scanning* board is a truncation — a wrong citation that still
fails, but is reported apart from fabrication (carrying the real id and the
number of characters dropped). Anything looser (ambiguous prefix, two
characters off, malformed) is the fabrication path.

Degradation policy: foreign board DBs are opened best-effort and read-only;
an unreadable/corrupt/locked DB is skipped, never raised. The advisory scan
never throws and the blocking gate never blocks on a lookup error — a failed
fleet lookup degrades to own-board-only behavior.

Origin-resident helpers are reached late-bound via ``_kb`` (import-cycle
breaking, same pattern as ``kanban_db_boards``) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Iterable, Optional

_log = logging.getLogger(__name__)

# Matches ``kanban_create`` (12 hex) and ``_new_task_id`` (8 hex) ids. The
# floor is permissive (7+) so a cite that dropped one character is still
# caught and can be classified as a truncation (t_2d88ece9); real ids carry 8.
_TASK_ID_PROSE_RE = re.compile(r"\bt_[a-f0-9]{7,}\b")

# A truncation candidate must at least look like a task id; "-placeholder"
# style fabrications are never near-misses.
_TRUNCATION_STEM_RE = re.compile(r"t_[a-f0-9]{7,}")


def _own_db_path(conn: sqlite3.Connection) -> Optional[Path]:
    """Resolve ``conn``'s main DB file; ``None`` for :memory: (the contracts
    in-process oracle has no host context, so own-board-only is all there is)."""
    try:
        row = conn.execute(
            "SELECT file FROM pragma_database_list WHERE name = 'main'"
        ).fetchone()
    except sqlite3.Error:
        return None
    file = str(row[0] or "") if row is not None else ""
    if not file or file == ":memory:":
        return None
    try:
        return Path(file).resolve()
    except OSError:
        return None


def _foreign_board_dbs(exclude: Path) -> list[tuple[str, Path]]:
    """Every board DB on this host except ``exclude`` (this conn's own file):
    the default/legacy ``<home>/kanban.db``, each ``boards/<slug>/kanban.db``,
    and archived boards under ``boards/_archived/``.

    Enumerated by glob rather than ``list_boards`` on purpose: ``remove_board``
    MOVES an archived board's DB under ``_archived/``, which the board registry
    intentionally hides, and existence must see every ``tasks`` row (rorschach:
    the fleet scan that sized this defect was a glob of all 15 DBs)."""
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(label: str, path: Path) -> None:
        try:
            resolved = path.resolve()
            is_file = path.is_file()
        except OSError:
            return
        if not is_file or resolved == exclude or resolved in seen:
            return
        seen.add(resolved)
        out.append((label, path))

    home = _kb.kanban_home()
    add("default", home / "kanban.db")
    root = _kb.boards_root()
    if root.is_dir():
        for db in sorted(root.glob("*/kanban.db")):
            add(db.parent.name, db)
        for db in sorted(root.glob("_archived/*/kanban.db")):
            add(db.parent.name, db)
    return out


def _open_foreign_db(path: Path) -> Optional[sqlite3.Connection]:
    """Open a foreign board DB read-only: ``mode=ro`` URI first; WAL DBs whose
    -shm cannot be used by a URI-readonly opener fall back to a plain connect
    pinned with ``PRAGMA query_only=1``. ``None`` when not readable."""
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=0.5)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(path), timeout=0.5)
        except sqlite3.Error:
            return None
        try:
            conn.execute("PRAGMA query_only=1")
        except sqlite3.Error:
            conn.close()
            return None
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_ids_on_foreign_boards(
    conn: sqlite3.Connection, ids: Iterable[str],
) -> Optional[dict[str, dict]]:
    """``id -> {"board": slug, "created_by": ...}`` for rows found on OTHER
    boards' DBs (all statuses; archived rows stay in place, so no filter).

    Best-effort by contract: an individual unreadable/corrupt/locked DB (or one
    without a ``tasks`` table) is skipped and the scan continues; ``None``
    means the whole scan could not run and the caller must fall back to
    own-board-only semantics. Never raises."""
    wanted = [i for i in dict.fromkeys(str(x) for x in ids if x)]
    if not wanted:
        return {}
    try:
        own = _own_db_path(conn)
        if own is None:
            return {}
        found: dict[str, dict] = {}
        placeholders = ",".join("?" * len(wanted))
        for label, path in _foreign_board_dbs(own):
            try:
                fconn = _open_foreign_db(path)
                if fconn is None:
                    continue
                try:
                    rows = fconn.execute(
                        f"SELECT id, created_by FROM tasks WHERE id IN ({placeholders})",
                        tuple(wanted),
                    ).fetchall()
                finally:
                    fconn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                found.setdefault(row["id"], {"board": label, "created_by": row["created_by"]})
        return found
    except Exception as exc:  # health: allow BLE001 -- lookup degradation must never propagate
        _log.debug("fleet id lookup degraded to own-board-only: %s", exc)
        return None


def _missing_task_ids(
    conn: sqlite3.Connection, ids: Iterable[str], *, own_board_only: bool = False,
) -> list[str]:
    """Subset of ``ids`` (order kept) with no ``tasks`` row on ANY board DB of
    this host. ``own_board_only=True`` keeps the legacy single-DB question —
    used by ``link_tasks``, where a cross-board edge would be unrepresentable
    (``task_links`` rows are per-board). A ``None`` (unavailable) fleet lookup
    silently degrades to own-board-only."""
    ids = list(ids)
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT id FROM tasks WHERE id IN ({placeholders})", ids).fetchall()
    present = {r["id"] for r in rows}
    missing = [p for p in ids if p not in present]
    if missing and not own_board_only:
        foreign = _resolve_ids_on_foreign_boards(conn, missing)
        if foreign:
            missing = [p for p in missing if p not in foreign]
    return missing


def _scan_prose_for_phantom_ids(conn: sqlite3.Connection, text: str) -> list[str]:
    """``t_<hex>`` references in ``text`` that don't resolve to a task on any
    board (deduped; advisory)."""
    if not text:
        return []
    return _missing_task_ids(conn, dict.fromkeys(_TASK_ID_PROSE_RE.findall(text)))


def _classify_truncated_ids(conn: sqlite3.Connection, cited_ids: Iterable[str]) -> list[dict]:
    """Cited ids that are a strict prefix of exactly one id on the SCANNING
    board: ``{"cited", "real_id", "chars_dropped"}``. A wrong citation that
    must still fail, but is not a fabrication — the card exists, the cite
    dropped characters. Zero matches, multiple (ambiguous) matches, ids below
    the permissive floor, and malformed cites are all fabrication path."""
    out: list[dict] = []
    for cited in dict.fromkeys(str(c) for c in cited_ids if c):
        if not _TRUNCATION_STEM_RE.fullmatch(cited):
            continue
        try:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE substr(id, 1, ?) = ? LIMIT 2",
                (len(cited), cited),
            ).fetchall()
        except sqlite3.Error:
            continue
        if len(rows) != 1:
            continue
        real = str(rows[0]["id"])
        if real != cited:
            out.append({"cited": cited, "real_id": real, "chars_dropped": len(real) - len(cited)})
    return out


def _verify_created_cards(
    conn: sqlite3.Connection, completing_task_id: str, claimed_ids: Iterable[str],
) -> tuple[list[str], list[str]]:
    """Partition ``claimed_ids`` into (verified, phantom). Verified = the row
    exists on any board AND ``created_by`` is the completing task's assignee or
    id, OR the card is linked as its child (created elsewhere, attached by the
    worker). Existence widened (t_2d88ece9), authorship NOT: a real row on
    another board created by a different profile stays a phantom.
    Never mutates."""
    ordered = list(dict.fromkeys(str(x).strip() for x in (claimed_ids or []) if str(x).strip()))
    if not ordered:
        return [], []

    row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (completing_task_id,)).fetchone()
    if row is None:
        # Completing task not found — nothing resolves.
        return [], ordered
    completing_assignee = row["assignee"]

    # Batch-fetch own-board existence + created_by in one query, then extend
    # from foreign boards only for the ids still missing (trust rules below
    # are unchanged; a failed fleet lookup degrades to own-board-only).
    placeholders = ",".join(["?"] * len(ordered))
    rows = conn.execute(
        f"SELECT id, created_by FROM tasks WHERE id IN ({placeholders})", tuple(ordered),
    ).fetchall()
    found = {r["id"]: r["created_by"] for r in rows}
    foreign = _resolve_ids_on_foreign_boards(conn, [c for c in ordered if c not in found])
    if foreign:
        found.update({k: v["created_by"] for k, v in foreign.items()})

    # Pull the set of cards linked as children of the completing task.
    # Cheap: one query, indexed on parent_id.
    linked_children: set[str] = set(_kb.child_ids(conn, completing_task_id))

    verified: list[str] = []
    phantom: list[str] = []
    for cid in ordered:
        created_by = found.get(cid)
        trusted = created_by is not None and (
            (completing_assignee and created_by == completing_assignee)
            or created_by == completing_task_id
            or cid in linked_children
        )
        (verified if trusted else phantom).append(cid)
    return verified, phantom


class HallucinatedCardsError(ValueError):
    """``complete_task`` refused: ``created_cards`` has ids that don't exist or
    weren't created by this worker (``.phantom``). A ``ValueError`` so tool
    error handlers treat it as recoverable. ``.truncated`` names the phantom
    cites that are truncations of real same-board ids (wrong citations, not
    fabrications); the block itself is unchanged."""

    def __init__(
        self, phantom: list[str], completing_task_id: str,
        truncated: Optional[list[dict]] = None,
    ):
        self.phantom = list(phantom)
        self.truncated = list(truncated or [])
        self.completing_task_id = completing_task_id
        near = "; ".join(
            f"{t['cited']} is a {t['chars_dropped']}-char truncation of {t['real_id']}"
            for t in self.truncated
        )
        message = (
            f"completion blocked: claimed created_cards that do not exist "
            f"or were not created by this worker: {', '.join(phantom)}"
        )
        if near:
            message += f" — not fabrication, wrong citation: {near}. Cite the full id."
        super().__init__(message)


def _gate_created_cards(
    conn: sqlite3.Connection, task_id: str, created_cards: Optional[Iterable[str]], preview_text: Optional[str],
) -> list[str]:
    """Verify ``created_cards`` BEFORE the main write txn; returns the verified
    ids. A phantom id is recorded in its own tiny txn (auditable) then raised
    as :class:`HallucinatedCardsError` without touching task state. Phantom
    cites that are truncations of real same-board ids are classified in the
    event/exception payload; they still block."""
    if not created_cards:
        return []
    verified_cards, phantom_cards = _verify_created_cards(conn, task_id, created_cards)
    if phantom_cards:
        truncated = _classify_truncated_ids(conn, phantom_cards)
        with _kb.write_txn(conn):
            _kb._append_event(
                conn, task_id, "completion_blocked_hallucination",
                {
                    "phantom_cards": phantom_cards,
                    "verified_cards": verified_cards,
                    "summary_preview": _kb._first_line(preview_text, 200) or None,
                    "truncated_cards": truncated,
                },
            )
        raise HallucinatedCardsError(phantom_cards, task_id, truncated=truncated)
    return verified_cards


def _flag_phantom_prose_refs(
    conn: sqlite3.Connection, task_id: str, run_id: Optional[int],
    summary: Optional[str], result: Optional[str], verified_cards: list[str],
) -> None:
    """Advisory post-commit scan of summary+result for unresolvable ``t_<hex>``
    references; emits ``suspected_hallucinated_references`` in its own txn so
    the completion is already durable. Never blocks; never throws (t_2d88ece9:
    a lookup error may degrade resolution, never disturb a durable
    completion). Cites classified as truncations ride in the payload's
    ``truncated_refs`` alongside ``phantom_refs``."""
    scan_text = " ".join(filter(None, [summary, result]))
    if not scan_text:
        return
    try:
        phantom_refs = [p for p in _scan_prose_for_phantom_ids(conn, scan_text) if p not in set(verified_cards)]
        if not phantom_refs:
            return
        payload = {
            "phantom_refs": phantom_refs,
            "source": "completion_summary",
            "truncated_refs": _classify_truncated_ids(conn, phantom_refs),
        }
        with _kb.write_txn(conn):
            _kb._append_event(
                conn, task_id, "suspected_hallucinated_references", payload, run_id=run_id,
            )
    except Exception as exc:  # health: allow BLE001 -- advisory only; completion is already durable
        _log.debug("phantom prose scan skipped (advisory): %s", exc)


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
