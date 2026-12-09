"""Store 1 — the session store (state.db).

Matching session rows are deleted through the repo's OWN delete machinery
(``hermes_state.SessionDB.delete_session``): the store has RESTRICT-side foreign
keys, compression-lineage chains, transcript spillover files and media leases —
hand-rolled SQL would either fail or leak. After the cascade, the generic SQLite
pass catches any residue in every other table (tool payloads, receipts, admissions).

Exact-match strategy (documented per the card): a session dies when ANY message
column (content, tool_calls, tool_name) matches a term case-insensitively, as
substring. The whole session goes — message-level surgery inside a live transcript
would leave a Frankenstein history and the tool does not trust itself to be clever.
Sessions that only *mention* the term in passing die too: false positives are the
accepted price of a sweep that can be believed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import (
    STATUS_FAILED,
    STATUS_GONE,
    STATUS_UNVERIFIED,
    StoreResult,
)
from forget_sweep.sqlite_sweep import (
    SqliteSweepPlan,
    SqliteSweepOutcome,
    compact_sqlite,
    sweep_sqlite,
)

_SESSION_TEXT_SOURCES = (
    ("messages", ("content", "tool_calls", "tool_name")),
    (
        "sessions",
        ("title",),
    ),  # guarded: absent column just never matches via policy below
)


def _matching_session_ids(conn: sqlite3.Connection, matcher: TermMatcher) -> list[str]:
    ids: set[str] = set()
    for table, cols in _SESSION_TEXT_SOURCES:
        have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        live_cols = [c for c in cols if c in have]
        if not live_cols or "id" not in have and table == "sessions":
            continue
        from forget_sweep.sqlite_sweep import _like_params

        where, params = _like_params(matcher)
        clause = " OR ".join(f'"{c}" {where}' for c in live_cols)
        id_col = "id" if table == "sessions" else "session_id"
        if id_col not in have:
            continue
        for (sid,) in conn.execute(
            f'SELECT DISTINCT "{id_col}" FROM "{table}" WHERE {clause}',
            params * len(live_cols),
        ):
            if sid:
                ids.add(str(sid))
    return sorted(ids)


def sweep_sessions_store(
    db_path: Path,
    matcher: TermMatcher,
    *,
    sessions_dir: Path | None = None,
    use_repo_delete: bool = True,
    dry_run: bool = False,
) -> StoreResult:
    result = StoreResult(store="1.session-store")
    db_path = Path(db_path)
    if not db_path.exists():
        result.status = STATUS_UNVERIFIED
        result.unverified.append(f"session db not found: {db_path}")
        return result

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        session_ids = _matching_session_ids(conn, matcher)
    except sqlite3.Error as exc:
        result.status = STATUS_FAILED
        result.failures.append(f"schema unreadable: {exc}")
        conn.close()
        return result
    conn.close()

    if dry_run:
        result.deleted["sessions.matched"] = len(session_ids)
        result.status = STATUS_UNVERIFIED
        result.note("dry-run: nothing deleted")
        return result

    if session_ids and use_repo_delete:
        try:
            from hermes_state import (
                SessionDB,
            )  # repo machinery: FKs, lineage, transcript files

            store = SessionDB(db_path=db_path)
            removed_any = 0
            for sid in session_ids:
                if store.delete_session(
                    sid,
                    sessions_dir=sessions_dir,
                    exclude_active_write_guards=True,
                    include_compression_chain=True,
                ):
                    removed_any += 1
            result.deleted["sessions.deleted"] = removed_any
        except Exception as exc:
            result.failures.append(
                f"repo session delete failed for {len(session_ids)} ids: {exc}"
            )
            result.unverified.append(
                "sessions may still contain the topic; see failures"
            )

    plan = SqliteSweepPlan(
        label="state",
        db_path=db_path,
        table_policy={
            "messages_fts": "skip",
            "messages_fts_stem": "skip",
            "messages_fts_trigram": "skip",
            "sessions": "cascade",
            "messages": "cascade",
        },
        pre_cascade=_pre_delete_session_shells(session_ids),
        fts_rebuild=tuple(
            f
            for f in ("messages_fts", "messages_fts_stem", "messages_fts_trigram")
            if _table_exists(db_path, f)
        ),
    )
    conn = sqlite3.connect(db_path)
    try:
        outcome: SqliteSweepOutcome = sweep_sqlite(conn, plan, matcher)
    finally:
        conn.close()
    result.deleted.update(outcome.deleted)
    result.unverified.extend(outcome.unverified)
    result.failures.extend(outcome.failures)
    result.sql_absence = outcome.sql_absence
    if outcome.sql_absence:
        try:
            compact_sqlite(db_path)
        except sqlite3.Error as exc:
            result.failures.append(f"VACUUM failed: {exc}")
        result.status = STATUS_GONE if not result.failures else STATUS_FAILED
    else:
        result.status = STATUS_FAILED if result.failures else STATUS_UNVERIFIED
    result.notes.append(f"scanned {len(outcome.scanned_tables)} tables")
    return result


def _pre_delete_session_shells(session_ids: list[str]):
    """Delete any matched session ROW the repo delete did not take (orphan shells).

    With the repo path this is a no-op (rows already gone); in test/no-repo mode it
    guarantees the session row itself dies with its messages, not just the messages.
    """

    def _hook(conn: sqlite3.Connection, matcher: TermMatcher) -> dict[str, int]:
        if not session_ids:
            return {}
        marks = ",".join("?" * len(session_ids))
        cur = conn.execute(f'DELETE FROM "sessions" WHERE id IN ({marks})', session_ids)
        conn.commit()
        return {"state.sessions.shells": max(cur.rowcount, 0)}

    return _hook


def _table_exists(db_path: Path, name: str) -> bool:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','virtual table') AND name=?",
                (name,),
            ).fetchone()
            is not None
        )
    finally:
        conn.close()
