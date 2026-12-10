"""Guarded reclaim of the duplicate ``reasoning_content`` column copies (t_3e2947b0).

The write path stores an identical ``(reasoning, reasoning_content)`` pair once — the duplicate
column holds NULL and the reader hydrators re-derive the carrier key
(``messages_sql.encode_reasoning_content_columns`` / ``derive_reasoning_content``). This module is
the migration twin for rows written before that encoding: it NULLs ``reasoning_content`` exactly
where the encoder would have stored NULL, under the same predicate, in batches.

Lossless by contract, assistant-only: every reader restores the pair from ``reasoning`` on the
rows the encoding covers, so reclamation is invisible to replay, repair, browse and export
(pinned by tests/persistence_sqlite/housekeeping/test_reasoning_reclaim.py). Non-assistant rows
are never touched — nothing restores a carrier there, so their equal pairs keep both columns.

Nothing here runs on its own: the reclaim has no auto-wiring and no config flag — an operator runs
it (``hermes sessions reclaim-reasoning --apply``), which is the approval. No destructive backfill
happens without that explicit act.

Run it with no live writer on the store. The payload UPDATE fires
``messages_transcript_revision_update`` (caches keyed on the transcript revision re-derive once —
correct, the payload did change) and the CAS row digests cover the reclaimed column, so a session
resumed by an older process would adopt its row once.

Space leaves the file only at the next VACUUM / ``hermes sessions optimize``; the batches themselves
rewrite pages in place (free pages are reused by later writes).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

# Rows per write transaction: bounds lock hold time and WAL growth on multi-hundred-MB stores.
DEFAULT_BATCH_ROWS = 5000
# Wait out a short legitimate writer (the maintenance path opens its own connection).
_BUSY_TIMEOUT_MS = 30_000

# The exact write-encoding predicate: a non-empty assistant reasoning whose duplicate column
# repeats it. Assistant-only, symmetric with the encoder and the restore: no reader re-derives a
# non-assistant carrier, so NULLing one would destroy its only copy. Empty pairs are
# load-bearing for round-trip contracts, and the DeepSeek/Kimi thinking pads (reasoning_content
# ' ' over an empty reasoning) are asymmetric on purpose.
_DUPLICATE_WHERE = ("reasoning_content IS NOT NULL AND reasoning_content = reasoning "
                    "AND reasoning != '' AND role = 'assistant'")


@dataclass(frozen=True)
class ReclaimEstimate:
    """How much duplicate reasoning the store holds: rows, UTF-8 bytes, and the id span."""

    rows: int
    bytes: int
    min_id: Optional[int]
    max_id: Optional[int]


@dataclass(frozen=True)
class ReclaimResult:
    """Outcome of one reclaim pass. A dry run reclaims nothing and mutates nothing."""

    rows_reclaimed: int
    bytes_reclaimed: int
    candidates: int
    candidate_bytes: int
    batches: int
    dry_run: bool


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    conn.isolation_level = None  # explicit BEGIN IMMEDIATE per batch
    return conn


def estimate_reasoning_duplicates(db_path: str | Path) -> ReclaimEstimate:
    """Count the duplicate pairs the reclaim would remove (read-only)."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(reasoning AS BLOB))), 0),"
            f" MIN(id), MAX(id) FROM messages WHERE {_DUPLICATE_WHERE}"
        ).fetchone()
    finally:
        conn.close()
    return ReclaimEstimate(rows=int(row[0]), bytes=int(row[1]), min_id=row[2], max_id=row[3])


def reclaim_reasoning_duplicates(
    db_path: str | Path, *, dry_run: bool = True, batch_rows: int = DEFAULT_BATCH_ROWS,
    progress_cb: Optional[Callable[[ReclaimEstimate], None]] = None,
) -> ReclaimResult:
    """NULL the duplicate ``reasoning_content`` copies on rows an older writer stored twice.

    Dry run by default — the operator's ``dry_run=False`` (the CLI's ``--apply``) IS the approval;
    nothing here runs on its own. Batches are independent write
    transactions: interrupting between batches leaves a consistent store, and a re-run finishes
    the job (the walk is id-cursed and the reclaim idempotent).
    """
    estimate = estimate_reasoning_duplicates(db_path)
    if progress_cb is not None:
        progress_cb(estimate)
    if dry_run or estimate.rows == 0:
        return ReclaimResult(rows_reclaimed=0, bytes_reclaimed=0, candidates=estimate.rows,
                             candidate_bytes=estimate.bytes, batches=0, dry_run=dry_run)
    batch_rows = max(1, int(batch_rows))
    reclaimed = batches = 0
    reclaimed_bytes = 0
    cursor_id = 0
    conn = _connect(db_path)
    try:
        while True:
            conn.execute("BEGIN IMMEDIATE")
            selected = conn.execute(
                f"SELECT id, LENGTH(CAST(reasoning AS BLOB)) FROM messages"
                f" WHERE id > ? AND {_DUPLICATE_WHERE} ORDER BY id LIMIT ?",
                (cursor_id, batch_rows)).fetchall()
            if not selected:
                conn.execute("COMMIT")
                break
            ids = [int(row[0]) for row in selected]
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE messages SET reasoning_content = NULL WHERE id IN ({placeholders})", ids)
            conn.execute("COMMIT")
            reclaimed += len(ids)
            reclaimed_bytes += sum(int(row[1]) for row in selected)
            batches += 1
            cursor_id = max(ids)
            if len(ids) < batch_rows:
                break
    except sqlite3.Error:
        # Leave no open transaction behind; already-committed batches stay reclaimed.
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return ReclaimResult(rows_reclaimed=reclaimed, bytes_reclaimed=reclaimed_bytes,
                         candidates=estimate.rows, candidate_bytes=estimate.bytes,
                         batches=batches, dry_run=False)
