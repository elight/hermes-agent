"""Shared micro-helpers for kanban rows (row access, JSON, env, git).

Moved verbatim out of ``hermes_cli/kanban_db/__init__.py`` per the health
ratchet's FILE_LINES remedy (that facade is over its line cap and may only
shrink; moved code keeps its caps). ``hermes_cli.kanban_db`` re-exports every
name, so ``kb._row_get`` / ``_kb._lossy_text`` keep resolving from the facade.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Optional


def _lossy_text(value: Any) -> Any:
    """``bytes`` -> ``str`` with U+FFFD for undecodable sequences; anything else passes through.

    Installed as every board connection's ``text_factory`` (a TEXT cell holding
    invalid UTF-8 otherwise aborts the whole ``fetchall`` with "Could not decode
    to UTF-8") and applied to BLOB-typed cells in the ``from_row`` constructors
    (task, comment, event, run), so one
    corrupt row degrades to replacement characters instead of taking the board
    listing down."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _row_get(row: Any, col: str, default: Any = None) -> Any:
    """``row[col]`` tolerant of the column being absent from the SELECT / schema."""
    if row is None or col not in row.keys():
        return default
    return row[col]


def _json_or(value: Any, default: Any = None) -> Any:
    """Decode a JSON text column; any decode failure or empty value yields ``default``."""
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


def _json_dict(value: Any) -> dict:
    """Decode a JSON text column that must be an object; anything else yields ``{}``."""
    parsed = _json_or(value, {})
    return parsed if isinstance(parsed, dict) else {}


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """Integer env override: absent/empty/non-integer/below ``minimum`` falls back to ``default``."""
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            return default
        if parsed >= minimum:
            return parsed
    return default


def _git_out(cwd: Path, *args: str, timeout: int = 30) -> Optional[str]:
    """Run ``git -C cwd args`` and return stripped stdout, or ``None`` on any failure / empty output."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip() or None


def _head_sha_pair(metadata: Any) -> dict:
    """``{"head_sha": ...}`` when a handoff metadata declares its head commit,
    else ``{}`` — spread into the ``review_requested`` event payload so the
    unchanged-head review gate (t_b670a34c D3) reads the pending head from the
    board's record of the handoff, not from private run context."""
    head = metadata.get("head_sha") if isinstance(metadata, dict) else None
    if isinstance(head, str) and head.strip():
        return {"head_sha": head.strip()}
    return {}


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
    the truth, not whatever the path points at today. Returns counts
    ``{"hashed", "missing", "already"}``.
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
