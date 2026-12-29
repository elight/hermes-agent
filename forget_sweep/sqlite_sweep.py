"""Generic topic-term sweep over one SQLite store.

Design: introspect every user table, find every TEXT-affinity column, and treat a row
as a hit when any such column matches a term. Row-deletion policy per table comes
from the caller; the engine itself knows nothing about sessions or summaries — it only
knows that privacy sweeps must be *complete* and must *report what they could not
verify*:

  * ``skip``    — never scanned (FTS shadow tables, sequences, epoch bookkeeping).
  * ``cascade`` — not row-deleted here; a caller hook handles the whole entity first
                  (e.g. session delete via the repo's own machinery), leftovers still
                  get caught by the final generic scan.
  * ``delete``  — matching rows are deleted directly (default for unknown tables).

After deletes: derived indexes are rebuilt (FTS content tables go stale on raw
DELETE), the schema is re-scanned to prove SQL-level absence, then
``secure_delete``/checkpoint/``VACUUM`` runs and the caller byte-greps the files.
Any table whose scan or delete raised is reported UNVERIFIED — the sweep never
claims a table it failed to read.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from forget_sweep.matcher import TermMatcher

# sqlite-internal / derived families that carry no independent copy of user text
# (FTS *shadow* tables are rebuilt from content tables; sequences/epochs hold no text).
_DERIVED_PREFIXES = (
    "sqlite_",
    "messages_fts_data",
    "messages_fts_idx",
    "messages_fts_docsize",
    "messages_fts_config",
    "messages_fts_stem_data",
    "messages_fts_stem_idx",
    "messages_fts_stem_docsize",
    "messages_fts_stem_config",
    "nodes_fts_data",
    "nodes_fts_idx",
    "nodes_fts_docsize",
    "nodes_fts_config",
    "messages_fts_trigram_data",
    "messages_fts_trigram_idx",
    "messages_fts_trigram_docsize",
    "messages_fts_trigram_config",
)


@dataclass
class SqliteSweepPlan:
    """Policy for one SQLite database."""

    label: str
    db_path: Path
    # table name -> "skip" | "cascade" | "delete" (missing key == "delete")
    table_policy: dict[str, str] = field(default_factory=dict)
    # FTS content tables to 'rebuild' after deletes (their shadows go stale on raw DELETE)
    fts_rebuild: tuple[str, ...] = ()
    # called with (conn, matcher) BEFORE the generic pass; returns scope->count notes
    pre_cascade: Callable[[sqlite3.Connection, TermMatcher], dict[str, int]] | None = (
        None
    )
    # called with (conn) AFTER deletes to force store-native rebuild (e.g. drop LCM
    # lifecycle rows so the next compaction re-walks surviving messages)
    post_hook: Callable[[sqlite3.Connection], dict[str, int]] | None = None
    # tables whose *absence check* is required for the SQL gate beyond "no scan errors"
    # (defaults to every scanned table)
    files: tuple[
        Path, ...
    ] = ()  # files this store owns (db, -wal, -shm); byte gate input


@dataclass
class SqliteSweepOutcome:
    deleted: dict[str, int] = field(default_factory=dict)
    scanned_tables: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    sql_absence: bool = False


def _text_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [
        r[1]
        for r in conn.execute(f'PRAGMA table_info("{table}")')
        if "TEXT" in (r[2] or "").upper() or not r[2]
    ]


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]


def _escaped_patterns(matcher: TermMatcher) -> list[str]:
    """One LIKE pattern per term: %, _ and \\ escaped so they stay literal
    (paired with the ESCAPE clause below). LIKE is case-insensitive for ASCII
    which matches the decoded-text matcher's case-insensitive policy."""
    patterns = []
    for term in matcher.terms:
        esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        patterns.append(f"%{esc}%")
    return patterns


def _like_group(column: str, patterns: list[str]) -> str:
    """One parenthesised OR group pairing *column* with EVERY term.

    The column must repeat inside every LIKE: a shared ``"col" LIKE ? OR LIKE ?``
    is an SQLite syntax error from the second term on (t_38e5e21d — ``--alias``
    died with ``near "?": syntax error`` on every SQLite store).
    Bind order: the group's placeholders are satisfied by ``patterns`` in order."""
    return "(" + " OR ".join(f"\"{column}\" LIKE ? ESCAPE '\\'" for _ in patterns) + ")"


def scan_hits(
    conn: sqlite3.Connection, matcher: TermMatcher, tables: Iterable[str]
) -> dict[str, int]:
    """table -> matching row count, for the given tables. Raises on unreadable schema."""
    out: dict[str, int] = {}
    for table in tables:
        cols = _text_columns(conn, table)
        if not cols:
            continue
        patterns = _escaped_patterns(matcher)
        clause = " OR ".join(_like_group(c, patterns) for c in cols)
        out[table] = conn.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE {clause}', patterns * len(cols)
        ).fetchone()[0]
    return out


def sweep_sqlite(
    conn: sqlite3.Connection, plan: SqliteSweepPlan, matcher: TermMatcher
) -> SqliteSweepOutcome:
    outcome = SqliteSweepOutcome()
    tables = [t for t in _user_tables(conn) if not t.startswith(_DERIVED_PREFIXES)]
    policy = plan.table_policy

    if plan.pre_cascade is not None:
        try:
            outcome.deleted.update(plan.pre_cascade(conn, matcher))
        except Exception as exc:
            outcome.failures.append(f"pre-cascade failed: {exc}")
            return outcome

    # Generic pass: every non-skipped table, delete matching rows table by table so
    # one FK error cannot poison the rest.
    for table in tables:
        kind = policy.get(table, "delete")
        if kind == "skip":
            continue
        try:
            cols = _text_columns(conn, table)
            if not cols:
                continue
            patterns = _escaped_patterns(matcher)
            clause = " OR ".join(_like_group(c, patterns) for c in cols)
            cur = conn.execute(
                f'DELETE FROM "{table}" WHERE {clause}', patterns * len(cols)
            )
            outcome.scanned_tables.append(table)
            if cur.rowcount:
                # For cascade tables the hook already removed entities whole; leftovers
                # (orphans the hook missed) still die here.
                outcome.deleted[f"{plan.label}.{table}"] = outcome.deleted.get(
                    f"{plan.label}.{table}", 0
                ) + max(cur.rowcount, 0)
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            outcome.unverified.append(f"table {table}: delete/scan failed: {exc}")

    if outcome.unverified:
        return outcome  # SQL-absence below would be a lie; report instead

    try:
        for fts in plan.fts_rebuild:
            conn.execute(f'INSERT INTO "{fts}"("{fts}") VALUES (\'rebuild\')')
        conn.commit()
    except sqlite3.Error as exc:
        outcome.failures.append(f"FTS rebuild failed: {exc}")
        return outcome

    if plan.post_hook is not None:
        try:
            outcome.deleted.update(plan.post_hook(conn))
            conn.commit()
        except Exception as exc:
            outcome.failures.append(f"post hook failed: {exc}")
            return outcome

    # SQL-level absence gate: re-scan everything we claim to have cleaned.
    try:
        remaining = {t: n for t, n in scan_hits(conn, matcher, tables).items() if n}
    except sqlite3.Error as exc:
        outcome.unverified.append(f"absence re-scan failed: {exc}")
        return outcome
    if remaining:
        outcome.failures.append(f"rows survive the sweep: {remaining}")
        return outcome
    outcome.sql_absence = True
    return outcome


def compact_sqlite(db_path: Path) -> None:
    """secure_delete + full WAL checkpoint + VACUUM: freed pages must not keep the text.

    Run while nothing else has the store open (cron on an idle box). VACUUM rewrites
    the file; with secure_delete the journal/wal it writes are zero-filled, so the
    byte gate downstream can legitimately claim absence.
    """
    uri = f"file:{Path(db_path).as_posix()}?mode=rw"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
