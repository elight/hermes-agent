"""Attachment surface for kanban tasks: store, record, list, get, delete,
completion staging, and the explicit hash backfill.

Moved verbatim out of ``kanban_db/__init__.py`` (and the hash pair out of
``kanban_db/microhelpers.py``) per the health ratchet's FILE_LINES remedy
(the facade is over its line cap and may only shrink; moved code keeps its
caps). ``hermes_cli.kanban_db`` re-exports every name, so ``kb.<name>`` stays
the canonical attribute path for callers, the plugin/CLI/tool sites, and
patched tests. Helpers that remain in the facade are resolved through it at
call time (``_kb.X`` inside function bodies) so monkeypatching the facade
still reaches them (t_c02edf6e).
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from hermes_cli.kanban_db.microhelpers import _row_get

@dataclass
class Attachment:
    """In-memory view of a row from the ``task_attachments`` table."""

    id: int
    task_id: str
    filename: str
    stored_path: str
    content_type: Optional[str]
    size: int
    uploaded_by: Optional[str]
    created_at: int
    # sha256 of the stored bytes; NULL only on rows that predate content
    # hashing (t_c02edf6e) or whose blob was already gone at backfill time.
    content_hash: Optional[str] = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Attachment:
        from hermes_cli import kanban_db as _kb  # late-bound: the facade owns _to_epoch
        return cls(
            id=r["id"], task_id=r["task_id"], filename=r["filename"],
            stored_path=r["stored_path"], content_type=r["content_type"],
            size=r["size"] or 0, uploaded_by=r["uploaded_by"], created_at=_kb._to_epoch(r["created_at"]) or 0,
            content_hash=_row_get(r, "content_hash"),
        )


class AttachmentTooLarge(ValueError):
    """Attachment over the size cap. A ``ValueError`` so generic 400 handlers
    still catch it while the tool/CLI can give a 413-style message."""


def _safe_attachment_name(raw: str) -> str:
    """Client filename -> safe basename: strip directories (both separators),
    control chars and leading dots (no dotfiles, no traversal); ValueError when
    nothing usable remains. Only ever joined under the per-task attachments dir."""
    name = (raw or "").replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch.isprintable() and ch not in "\x00").strip()
    name = name.lstrip(".").strip()
    if not name:
        raise ValueError("invalid attachment filename")
    return name[:200]


def _collision_free_path(dest_dir: Path, safe_name: str) -> Path:
    """``foo.pdf`` -> ``foo.pdf``, ``foo (1).pdf``, ... first one that doesn't exist."""
    stem, dot, ext = safe_name.partition(".")
    candidate = safe_name
    n = 1
    while (dest_dir / candidate).exists():
        candidate = f"{stem} ({n}){dot}{ext}"
        n += 1
    return dest_dir / candidate


def store_attachment_bytes(
    conn: sqlite3.Connection, task_id: str, filename: str, data: bytes, *,
    content_type: Optional[str] = None, uploaded_by: Optional[str] = None,
    board: Optional[str] = None, max_bytes: Optional[int] = None,
    run_id: Optional[int] = None,
) -> int:
    """Single attachment write path (dashboard, tools, CLI): size cap, safe
    basename, collision-free blob under :func:`task_attachments_dir`, then the
    metadata row (sha256 of ``data`` included). ``run_id`` binds the
    ``attached`` event to the writer's run when its context carries one —
    CLI/dashboard writers leave it NULL, and that NULL is precisely the
    out-of-band signal (t_c02edf6e). Raises :class:`AttachmentTooLarge` /
    ``ValueError``; a blob whose row insert fails is removed before
    re-raising. Returns the new id."""
    from hermes_cli import kanban_db as _kb  # late-bound: facade owns the cap + dir helper
    if max_bytes is None:
        max_bytes = _kb.KANBAN_ATTACHMENT_MAX_BYTES
    if len(data) > max_bytes:
        raise AttachmentTooLarge(f"attachment exceeds {max_bytes // (1024 * 1024)} MB limit")
    safe_name = _safe_attachment_name(filename)
    dest_dir = _kb.task_attachments_dir(task_id, board=board)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = _collision_free_path(dest_dir, safe_name)
    dest_path.write_bytes(data)
    try:
        return add_attachment(
            conn, task_id, filename=dest_path.name, stored_path=str(dest_path.resolve()),
            content_type=content_type, size=len(data), uploaded_by=uploaded_by,
            content_hash=hashlib.sha256(data).hexdigest(), run_id=run_id,
        )
    except Exception:
        # Don't leave an orphan blob if the metadata insert fails (most
        # commonly: the task id doesn't exist).
        with contextlib.suppress(OSError):
            dest_path.unlink(missing_ok=True)
        raise


def add_attachment(
    conn: sqlite3.Connection, task_id: str, *, filename: str, stored_path: str,
    content_type: Optional[str] = None, size: int = 0, uploaded_by: Optional[str] = None,
    content_hash: Optional[str] = None, run_id: Optional[int] = None,
) -> int:
    """Record the metadata row (+ ``attached`` event) for a blob the caller already wrote.

    ``content_hash`` is the sha256 of the stored bytes; ``run_id`` attributes
    the event to the writer's run (NULL = out-of-band writer, by design)."""
    if not filename or not filename.strip():
        raise ValueError("attachment filename is required")
    if not stored_path or not stored_path.strip():
        raise ValueError("attachment stored_path is required")
    from hermes_cli import kanban_db as _kb  # late-bound: patch-effective facade txn/event seam
    now = int(time.time())
    with _kb.write_txn(conn):
        _kb._require_task(conn, task_id)
        cur = conn.execute(
            "INSERT INTO task_attachments "
            "(task_id, filename, stored_path, content_type, size, uploaded_by, created_at, content_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, filename.strip(), stored_path, content_type, int(size), uploaded_by, now, content_hash),
        )
        _kb._append_event(
            conn, task_id, "attached",
            {"filename": filename.strip(), "size": int(size), "by": uploaded_by},
            run_id=run_id,
        )
        return int(cur.lastrowid or 0)


def list_attachments(conn: sqlite3.Connection, task_id: str) -> list[Attachment]:
    from hermes_cli import kanban_db as _kb  # late-bound: facade owns _task_rows
    return [Attachment.from_row(r) for r in _kb._task_rows(conn, "task_attachments", task_id, "created_at ASC, id ASC")]


def get_attachment(conn: sqlite3.Connection, attachment_id: int) -> Optional[Attachment]:
    r = conn.execute("SELECT * FROM task_attachments WHERE id = ?", (attachment_id,)).fetchone()
    return None if r is None else Attachment.from_row(r)


def delete_attachment(
    conn: sqlite3.Connection, attachment_id: int, *, run_id: Optional[int] = None,
) -> Optional[Attachment]:
    """Delete the row (source of truth) and best-effort its blob; None when no row matched.

    ``run_id`` attributes the ``attachment_removed`` event to the deleting
    run; NULL means an out-of-band deleter (CLI / dashboard / operator)."""
    from hermes_cli import kanban_db as _kb  # late-bound: facade owns write_txn/_append_event
    with _kb.write_txn(conn):
        att = get_attachment(conn, attachment_id)
        if att is None:
            return None
        conn.execute("DELETE FROM task_attachments WHERE id = ?", (attachment_id,))
        has_remaining_blob_reference = conn.execute(
            "SELECT 1 FROM task_attachments WHERE stored_path = ? LIMIT 1",
            (att.stored_path,),
        ).fetchone() is not None
        _kb._append_event(
            conn, att.task_id, "attachment_removed", {"filename": att.filename},
            run_id=run_id,
        )
    if not has_remaining_blob_reference:
        with contextlib.suppress(OSError):
            p = Path(att.stored_path)
            if p.is_file():
                p.unlink()
    return att


def _stage_completion_artifacts(
    conn: sqlite3.Connection, task_id: str, metadata: dict, now: int, *,
    uploaded_by: str = "kanban_complete", run_id: Optional[int] = None,
) -> list[Path]:
    """Copy scratch artifacts to the attachments dir and record each as an
    attachment row; returns the copies so the caller can discard them if its
    transaction rolls back. The hash covers the STAGED copy, so a
    copy-time corruption shows up in the recorded digest."""
    from hermes_cli import kanban_db as _kb  # late-bound: tests patch the scratch seam on the facade
    _kb._persist_scratch_completion_artifacts(conn, task_id, metadata)
    staged = [Path(stored_path) for stored_path in metadata.pop("_staged_artifacts", [])]
    for path in staged:
        _insert_completion_attachment(
            conn, task_id, filename=path.name, stored_path=str(path),
            size=path.stat().st_size, created_at=now, uploaded_by=uploaded_by,
            content_hash=_sha256_file(path), run_id=run_id,
        )
    return staged


def _insert_completion_attachment(
    conn: sqlite3.Connection, task_id: str, *, filename: str, stored_path: str, size: int,
    created_at: int, uploaded_by: str = "kanban_complete",
    content_hash: Optional[str] = None, run_id: Optional[int] = None,
) -> None:
    """Record a worker-produced artifact in the existing attachment table."""
    conn.execute(
        "INSERT INTO task_attachments "
        "(task_id, filename, stored_path, content_type, size, uploaded_by, created_at, content_hash) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
        (task_id, filename, stored_path, size, uploaded_by, created_at, content_hash),
    )
    from hermes_cli import kanban_db as _kb  # late-bound: facade owns _append_event
    _kb._append_event(
        conn, task_id, "attached", {"filename": filename, "size": size, "by": uploaded_by},
        run_id=run_id,
    )


def _sha256_file(path: Path) -> Optional[str]:
    """sha256 hex digest of a file on disk; ``None`` when it cannot be read.

    Hashes what is actually stored (not the in-memory source) so a
    write/copy-time corruption shows up in the recorded digest itself.
    """
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def backfill_attachment_hashes(conn: sqlite3.Connection, *, dry_run: bool = False) -> dict:
    """One-time catch-up hashing of ``task_attachments`` rows predating content hashes.

    Runs ONLY when explicitly invoked (``/kanban attach-backfill``), never as
    an implicit connect-time pass: an implicit rewrite would touch rows on
    every board startup, and a missing blob must stay visibly NULL because the
    unhashable row is exactly the anomaly trail reviewers hunt (t_c02edf6e).
    Existing non-NULL hashes are never recomputed — the stored bytes define
    the truth, not whatever the path points at today. Returns
    ``{"hashed", "missing", "already"}`` where ``hashed`` counts rows filled
    by this pass (or that a dry run *would* fill), ``missing`` counts NULL
    rows whose blob is unreadable, and ``already`` is the post-pass TOTAL of
    rows carrying a hash — on a write run it therefore includes this pass's
    fills, it is not a skipped-rows count (t_c02edf6e review note 3).
    """
    rows = conn.execute(
        "SELECT id, stored_path FROM task_attachments WHERE content_hash IS NULL"
    ).fetchall()
    hashed = missing = 0
    for row in rows:
        digest = _sha256_file(Path(row["stored_path"]))
        if digest is None:
            missing += 1
            continue
        if not dry_run:
            conn.execute(
                "UPDATE task_attachments SET content_hash = ? WHERE id = ?",
                (digest, row["id"]),
            )
        hashed += 1
    if not dry_run and hashed:
        conn.commit()
    already = conn.execute(
        "SELECT COUNT(*) FROM task_attachments WHERE content_hash IS NOT NULL"
    ).fetchone()[0]
    return {"hashed": hashed, "missing": missing, "already": int(already)}
