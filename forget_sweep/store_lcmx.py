"""Store 2 — lcm-X summary store (lcm.db).

The card's mechanism, honoured literally: topic-purging a summary store means
DELETING mixed-topic summary nodes that mention X and forcing re-compaction of
their parents. Rewriting one in place is not the mechanism — a summary whose
sources died is itself dead (it paraphrases what she asked to forget), so the
whole ancestor chain goes with the leaves. Losing a mixed summary is the honest,
disclosed cost.

Concretely:
  * leaf ``summary_nodes`` whose summary text matches -> deleted;
  * every ancestor node whose ``source_ids`` transitively cite a deleted node -> deleted;
  * ``lcm_rollups`` citing a deleted node -> deleted (their sources are pruned);
  * raw ``messages`` rows matching -> deleted (else the next compaction just
    re-derives the topic from them);
  * ``lcm_lifecycle_state`` rows for every affected conversation -> deleted:
    row absence is the plugin's handled "fresh/unproven session" state
    (lifecycle_state.py returns None and the compactor re-walks from scratch), so
    the next compaction rebuilds WITHOUT the dead nodes. That is the dirty-mark.
  * the topic lands in the curator tombstone list — a forgotten topic is never
    re-promoted by the rebuild we just forced.
"""

from __future__ import annotations

import json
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


def _matching_node_ids(conn: sqlite3.Connection, matcher: TermMatcher) -> set[int]:
    where_bits, params = [], []
    for term in matcher.terms:
        esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where_bits.append("summary LIKE ? ESCAPE '\\'")
        params.append(f"%{esc}%")
    return {
        int(r[0])
        for r in conn.execute(
            f"SELECT node_id FROM summary_nodes WHERE {' OR '.join(where_bits)}", params
        )
    }


def _ancestor_closure(conn: sqlite3.Connection, dead: set[int]) -> set[int]:
    """Nodes whose source_ids transitively cite a dead node (mixed summaries die with it)."""
    rows = conn.execute(
        "SELECT node_id, source_ids, source_type FROM summary_nodes"
    ).fetchall()
    parents: dict[int, list[tuple[int, str]]] = {}
    for node_id, source_ids, source_type in rows:
        try:
            sources = json.loads(source_ids or "[]")
        except ValueError:
            sources = []
        for src in sources:
            parents.setdefault(
                int(src) if not isinstance(src, dict) else int(src.get("node_id", -1)),
                [],
            ).append((int(node_id), str(source_type)))
    frontier, grown = list(dead), set()
    while frontier:
        nid = frontier.pop()
        for parent_id, ptype in parents.get(nid, ()):
            if parent_id not in dead and parent_id not in grown:
                grown.add(parent_id)
                frontier.append(parent_id)
    return grown


def _affected_sessions(
    conn: sqlite3.Connection, dead_nodes: set[int], matcher: TermMatcher
) -> set[str]:
    sessions: set[str] = set()
    if dead_nodes:
        marks = ",".join("?" * len(dead_nodes))
        for (sid,) in conn.execute(
            f"SELECT DISTINCT session_id FROM summary_nodes WHERE node_id IN ({marks})",
            list(dead_nodes),
        ):
            sessions.add(str(sid))
    where_bits, params = [], []
    for term in matcher.terms:
        esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where_bits.append("content LIKE ? ESCAPE '\\'")
        params.append(f"%{esc}%")
    for (sid,) in conn.execute(
        f"SELECT DISTINCT session_id FROM messages WHERE {' OR '.join(where_bits)}",
        params,
    ):
        sessions.add(str(sid))
    return sessions


def _pre_cascade(conn: sqlite3.Connection, matcher: TermMatcher) -> dict[str, int]:
    dead = _matching_node_ids(conn, matcher)
    dead |= _ancestor_closure(conn, dead)
    out: dict[str, int] = {}
    if dead:
        marks = ",".join("?" * len(dead))
        cur = conn.execute(
            f"DELETE FROM summary_nodes WHERE node_id IN ({marks})", list(dead)
        )
        out["lcm.summary_nodes.deleted"] = max(cur.rowcount, 0)
        if _table_exists(conn, "summary_node_provenance"):
            cur = conn.execute(
                f"DELETE FROM summary_node_provenance WHERE node_id IN ({marks})",
                list(dead),
            )
            out["lcm.summary_node_provenance.deleted"] = max(cur.rowcount, 0)
        # rollups citing dead nodes lose their basis entirely -> the rollup dies too
        if _table_exists(conn, "lcm_rollups"):
            cur = conn.execute(
                f"DELETE FROM lcm_rollups WHERE rollup_id IN "
                f"(SELECT rollup_id FROM lcm_rollup_sources WHERE node_id IN ({marks}))",
                list(dead),
            )
            out["lcm.lcm_rollups.deleted"] = max(cur.rowcount, 0)
        if _table_exists(conn, "lcm_rollup_sources"):
            cur = conn.execute(
                f"DELETE FROM lcm_rollup_sources WHERE node_id IN ({marks})", list(dead)
            )
            out["lcm.lcm_rollup_sources.pruned"] = max(cur.rowcount, 0)
    conn.commit()
    return {k: v for k, v in out.items() if v}


def _post_hook_for_sessions(sessions: set[str]):
    def _hook(conn: sqlite3.Connection) -> dict[str, int]:
        if not sessions:
            return {}
        marks = ",".join("?" * len(sessions))
        # Both session_id and conversation_id shapes exist across deployments; try each guarded.
        deleted = 0
        for col in ("session_id", "conversation_id"):
            cols = {
                r[1] for r in conn.execute("PRAGMA table_info(lcm_lifecycle_state)")
            }
            if col not in cols:
                continue
            try:
                cur = conn.execute(
                    f'DELETE FROM lcm_lifecycle_state WHERE "{col}" IN ({marks})',
                    list(sessions),
                )
                deleted += max(cur.rowcount, 0)
            except sqlite3.Error:
                pass
        return {"lcm.lifecycle_rows.dropped_rebuild_forced": deleted}

    return _hook


def sweep_lcm_store(
    db_path: Path,
    matcher: TermMatcher,
    *,
    payload_dir: Path | None = None,
    dry_run: bool = False,
) -> tuple[StoreResult, list[Path]]:
    """Returns the proof result and the store's byte-grep file list (caller runs the gate
    after compaction so both stores' -wal files are included)."""
    result = StoreResult(store="2.lcm-x")
    db_path = Path(db_path)
    files = [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")]
    if not db_path.exists():
        result.status = STATUS_UNVERIFIED
        result.unverified.append(f"lcm db not found: {db_path}")
        return result, []

    conn = sqlite3.connect(db_path)
    try:
        with conn:  # lock the whole pre-cascade in one transaction
            dead = _matching_node_ids(conn, matcher)
            dead |= _ancestor_closure(conn, dead)
            sessions = _affected_sessions(conn, dead, matcher)
        if dry_run:
            result.deleted["lcm.summary_nodes.matched"] = len(dead)
            result.deleted["lcm.sessions.affected"] = len(sessions)
            result.status = STATUS_UNVERIFIED
            result.note("dry-run: nothing deleted")
            return result, []

        plan = SqliteSweepPlan(
            label="lcm",
            db_path=db_path,
            table_policy={
                "messages_fts": "skip",
                "messages_fts_stem": "skip",
                "nodes_fts": "skip",
                "summary_nodes": "cascade",
                "lcm_rollups": "cascade",
            },
            fts_rebuild=tuple(
                f
                for f in ("messages_fts", "messages_fts_stem", "nodes_fts")
                if _table_exists(conn, f)
            ),
            pre_cascade=_pre_cascade,
            post_hook=_post_hook_for_sessions(sessions),
        )
        outcome: SqliteSweepOutcome = sweep_sqlite(conn, plan, matcher)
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
        result.notes.append(
            f"scanned {len(outcome.scanned_tables)} tables; "
            f"{len(sessions)} session frontier(s) reset for rebuild"
        )
        if payload_dir is not None:
            files.extend(_sweep_payload_files(Path(payload_dir), matcher, result))
    finally:
        conn.close()
    return result, files


def _sweep_payload_files(
    payload_dir: Path, matcher: TermMatcher, result: StoreResult
) -> list[Path]:
    """LCM externalized payloads ARE store content: a payload mentioning the topic
    (in content OR filename) is deleted here — this row owns these files, the
    byte gate alone would leave a copy of the topic on disk while claiming the
    row is done. Survivors are what the caller's raw-byte gate then greps.
    Unreadable payloads are named UNVERIFIED, never silently passed."""
    survivors: list[Path] = []
    deleted = 0
    for f in sorted(payload_dir.rglob("*")):
        if not f.is_file():
            continue
        if matcher.matches(f.name):
            try:
                f.unlink()
                deleted += 1
            except OSError as exc:
                result.failures.append(f"payload delete failed: {f}: {exc}")
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            result.unverified.append(
                f"payload unreadable, not proven clean: {f}: {exc}"
            )
            continue
        if matcher.matches(text):
            try:
                f.unlink()
                deleted += 1
            except OSError as exc:
                result.failures.append(f"payload delete failed: {f}: {exc}")
        else:
            survivors.append(f)
    if deleted:
        result.deleted["lcm.payload_files.deleted"] = deleted
    return survivors


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','virtual table') AND name=?",
            (name,),
        ).fetchone()
        is not None
    )
