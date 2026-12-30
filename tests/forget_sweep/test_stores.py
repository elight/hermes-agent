"""Functional tests for the five store sweeps (synthetic data only)."""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import byte_grep
from forget_sweep.sqlite_sweep import scan_hits
from forget_sweep.store_files import sweep_files_store
from forget_sweep.store_hindsight import PgTarget, sweep_hindsight_store
from forget_sweep.store_lcmx import sweep_lcm_store
from forget_sweep.store_sessions import sweep_sessions_store
from forget_sweep.tombstones import TombstoneList, promotion_verdict

TOPIC = "Aurora"


# ---------------------------------------------------------------- fixtures


def _mk_state_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, created_at REAL);
        CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
                              role TEXT, content TEXT, tool_name TEXT, tool_calls TEXT);
        CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages',
                                                     content_rowid='id');
        CREATE TABLE gateway_routing(device_id TEXT PRIMARY KEY, session_id TEXT);
        """
    )
    conn.executescript(
        """
        INSERT INTO sessions VALUES ('s-aurora','weekly sync',1.0), ('s-clean','lunch',2.0);
        INSERT INTO messages(session_id, role, content, tool_name, tool_calls)
        VALUES ('s-aurora','user','ship Aurora tonight','terminal',NULL),
               ('s-aurora','assistant','Aurora deployed','terminal','{"a":1}'),
               ('s-clean','user','tuna melt','terminal',NULL);
        UPDATE messages SET tool_calls='{"cmd":"ssh aurora"}' WHERE id=1;
        INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
        INSERT INTO gateway_routing VALUES ('dev-1','s-aurora');
        """
    )
    conn.commit()
    conn.close()


def _mk_lcm_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE messages(store_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
                              role TEXT, content TEXT, timestamp REAL);
        CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages',
                                                     content_rowid='store_id');
        CREATE TABLE summary_nodes(node_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
                                   depth INTEGER, summary TEXT, source_ids TEXT DEFAULT '[]',
                                   source_type TEXT DEFAULT 'messages', created_at REAL);
        CREATE VIRTUAL TABLE nodes_fts USING fts5(summary, content='summary_nodes',
                                                  content_rowid='node_id');
        CREATE TABLE lcm_lifecycle_state(conversation_id TEXT PRIMARY KEY,
                                         current_session_id TEXT, current_frontier_store_id INT);
        CREATE TABLE lcm_rollups(rollup_id INTEGER PRIMARY KEY, period TEXT, summary TEXT);
        CREATE TABLE lcm_rollup_sources(rollup_id INT, node_id INT,
                                        PRIMARY KEY(rollup_id, node_id));
        """
    )
    conn.executescript(
        """
        INSERT INTO messages(session_id, role, content, timestamp)
        VALUES ('conv-1','user','plan the Aurora launch',1.0),
               ('conv-1','user','lunch tomorrow',2.0),
               ('conv-2','user','Aurora budget review',3.0);
        INSERT INTO summary_nodes(session_id, depth, summary, source_ids, created_at) VALUES
          ('conv-1',0,'launch plan mentions Aurora budget','["1"]',10.0),
          ('conv-1',0,'lunch plans','["2"]',10.0),
          ('conv-2',0,'Aurora money talk','["3"]',10.0),
          ('conv-1',1,'week: launch + lunch','[{"node_id":1},{"node_id":2}]',11.0),
          ('conv-1',2,'month arc','[{"node_id":3}]',12.0);
        INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild');
        INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
        INSERT INTO lcm_lifecycle_state VALUES ('conv-1','conv-1',2), ('conv-2','conv-2',3);
        INSERT INTO lcm_rollups VALUES (9,'2026-W47','weekly: Aurora and lunches');
        INSERT INTO lcm_rollup_sources VALUES (9,1), (9,2);
        """
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- sessions


def test_sessions_sweep_deletes_matching_and_proves_bytes(tmp_path: Path):
    db = tmp_path / "state.db"
    _mk_state_db(db)
    m = TermMatcher((TOPIC,))
    assert byte_grep([db], TOPIC), "fixture must contain the token before the sweep"

    res = sweep_sessions_store(db, m, use_repo_delete=False)
    assert res.sql_absence and res.status == "gone", res.to_dict()
    assert res.deleted.get("state.messages", 0) == 2
    assert res.deleted.get("state.sessions.shells") == 1

    conn = sqlite3.connect(db)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content LIKE '%Aurora%'"
        ).fetchone()[0]
        == 0
    )
    assert conn.execute("SELECT id FROM sessions").fetchall() == [("s-clean",)]
    # FTS rebuilt: no ghost hits in the index either
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'Aurora'"
        ).fetchone()[0]
        == 0
    )
    conn.close()
    # vacuumed + checkpointed: raw bytes clean
    assert not byte_grep([db, Path(str(db) + "-wal")], TOPIC)
    # unrelated data survived
    conn = sqlite3.connect(db)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content LIKE '%tuna%'"
        ).fetchone()[0]
        == 1
    )
    conn.close()


def test_sessions_sweep_uses_repo_delete_when_available(tmp_path: Path, monkeypatch):
    """The repo path is wired: matched ids go through SessionDB.delete_session with
    lineage expansion + write guards before the generic residue pass."""
    db = tmp_path / "state.db"
    _mk_state_db(db)
    calls: list[tuple] = []

    class FakeSessionDB:
        def __init__(self, db_path=None):
            self.db_path = db_path

        def delete_session(self, sid, **kw):
            calls.append((sid, kw))
            conn = sqlite3.connect(self.db_path)
            conn.execute("DELETE FROM messages WHERE session_id=?", (sid,))
            conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
            conn.commit()
            conn.close()
            return sid

    fake = types.ModuleType("hermes_state")
    fake.SessionDB = FakeSessionDB  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hermes_state", fake)

    res = sweep_sessions_store(
        db, TermMatcher((TOPIC,)), sessions_dir=tmp_path / "sessions"
    )
    assert [c[0] for c in calls] == ["s-aurora"]
    assert calls[0][1]["include_compression_chain"] is True
    assert calls[0][1]["exclude_active_write_guards"] is True
    assert res.deleted.get("sessions.deleted") == 1
    assert res.sql_absence and res.status == "gone"


def test_sessions_sweep_reports_missing_db(tmp_path: Path):
    res = sweep_sessions_store(tmp_path / "nope.db", TermMatcher((TOPIC,)))
    assert res.status == "unverified" and not res.sql_absence


# ---------------------------------------------------------------- lcm-X


def test_lcm_sweep_kills_leaves_mixed_parents_and_forces_rebuild(tmp_path: Path):
    db = tmp_path / "lcm.db"
    _mk_lcm_db(db)
    m = TermMatcher((TOPIC,))
    res, files = sweep_lcm_store(db, m)
    assert res.sql_absence and res.status == "gone", res.to_dict()

    conn = sqlite3.connect(db)
    nodes = {r[0] for r in conn.execute("SELECT node_id FROM summary_nodes")}
    # leaves 1 (Aurora) and 3 (Aurora) die; node 4 is MIXED (cites leaf 1) -> dies too;
    # node 5 cites dead leaf 3 -> ancestor dies; node 2 (lunch only) survives.
    assert nodes == {2}, f"mixed-summary loss wrong: {nodes}"
    assert res.deleted.get("lcm.summary_nodes.deleted") == 4
    # rollup citing dead node died with its basis
    assert conn.execute("SELECT COUNT(*) FROM lcm_rollups").fetchone()[0] == 0
    # raw messages mentioning the topic gone; innocent ones kept
    kept = conn.execute("SELECT content FROM messages ORDER BY store_id").fetchall()
    assert [k[0] for k in kept] == ["lunch tomorrow"]
    # frontier rows for affected sessions dropped => compaction re-walks survivors
    assert conn.execute("SELECT COUNT(*) FROM lcm_lifecycle_state").fetchone()[0] == 0
    # nodes_fts rebuilt without ghosts
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM nodes_fts WHERE nodes_fts MATCH 'Aurora'"
        ).fetchone()[0]
        == 0
    )
    conn.close()
    assert not byte_grep(files, TOPIC), "vacuumed lcm db + wal must not keep the bytes"


def test_lcm_sweep_keeps_clean_store_untouched(tmp_path: Path):
    db = tmp_path / "lcm.db"
    _mk_lcm_db(db)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM messages WHERE content LIKE '%Aurora%'")
    conn.execute(
        "DELETE FROM summary_nodes WHERE summary LIKE '%Aurora%' OR node_id IN (4,5)"
    )
    conn.execute("DELETE FROM lcm_rollups")
    conn.execute("DELETE FROM lcm_rollup_sources")
    conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.commit()
    conn.close()
    res, _ = sweep_lcm_store(db, TermMatcher((TOPIC,)))
    assert res.status == "gone"
    conn = sqlite3.connect(db)
    assert (
        conn.execute("SELECT COUNT(*) FROM summary_nodes WHERE node_id=2").fetchone()[0]
        == 1
    )
    conn.close()


# ------------------------------------------------ multi-term sweeps (t_38e5e21d)


def test_scan_hits_two_terms_pairs_every_column_with_every_term(tmp_path: Path):
    """Defect 1 regression: with >=2 terms the OR clause must pair EVERY column
    with EVERY term. The shared ``col LIKE ? OR LIKE ?`` shape threw
    ``sqlite3.OperationalError: near "?": syntax error`` and made ``--alias``
    unusable on the SQLite stores (receipt-cli-sweep-aliased.txt, rows 1-2).
    Census semantics: a row is a hit when ANY column matches ANY term."""
    db = tmp_path / "pair.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE t(a TEXT, b TEXT);"
        "INSERT INTO t VALUES ('bait only',''), ('','the needle here'),"
        "               ('bait and needle',''), ('neither one','');"
    )
    conn.commit()
    assert scan_hits(conn, TermMatcher(("bait",)), ["t"]) == {"t": 2}
    assert scan_hits(conn, TermMatcher(("needle",)), ["t"]) == {"t": 2}
    # 2-term census: rows 1+3 match 'bait', rows 2+3 match 'needle' -> 3 distinct
    assert scan_hits(conn, TermMatcher(("bait", "needle")), ["t"]) == {"t": 3}
    conn.close()


def test_scan_hits_two_terms_binds_each_column_repeated_not_transposed(
    tmp_path: Path,
):
    """Bind-order discriminator for the col x term census (t_75bc1b9f).

    The fixture above counts 3 rows under BOTH the correct bind order and a
    transposed one, so it cannot catch a col/term swap. Here each term lands
    in a different column on some rows. scan_hits builds the clause groups in
    column order — (a,t1),(a,t2),(b,t1),(b,t2) — and binds them with
    ``patterns * len(cols)`` = [t1,t2,t1,t2] (repeat), so every column sees
    every term: row 1 hits a~t1, row 2 hits b~t2, row 3 hits b~t1 -> 3.
    A transposed bind ([t1,t1,t2,t2]: interleave instead of repeat) pairs
    column a with 't1' ONLY and column b with 't2' ONLY, missing row 3's
    't1z' in column b -> 2. assert == 3 is the discriminator."""
    db = tmp_path / "bind_order.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE t(a TEXT, b TEXT);"
        "INSERT INTO t VALUES ('t1x',''), ('','t2y'), ('','t1z');"
    )
    conn.commit()
    assert scan_hits(conn, TermMatcher(("t1", "t2")), ["t"]) == {"t": 3}
    conn.close()


def test_scan_hits_treats_like_wildcards_in_terms_literally(tmp_path: Path):
    """Pin the ESCAPE clause of _like_group: '%' inside a term stays literal.

    Term '0% o' must match the literal text '50% off' and must NOT match
    '100 off'. If the escaping in _escaped_patterns (or the ESCAPE literal)
    regressed, the pattern would degrade to the wildcard '%0% o%' — which
    '100 off' also satisfies (a '0' followed later by ' o') — and the count
    would rise to 2."""
    db = tmp_path / "escape_literal.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE t(a TEXT);INSERT INTO t VALUES ('50% off'), ('100 off');"
    )
    conn.commit()
    assert scan_hits(conn, TermMatcher(("0% o",)), ["t"]) == {"t": 1}
    conn.close()


def test_sessions_sweep_two_terms_alias_term_kills_second_session(tmp_path: Path):
    """Single-term only kills s-aurora; the alias term 'tuna melt' must also take
    s-clean through messages.content. Pre-fix the 2-term SQL raised and the whole
    store reported failed ('schema unreadable: near "?": syntax error')."""
    db = tmp_path / "state.db"
    _mk_state_db(db)
    res = sweep_sessions_store(
        db, TermMatcher((TOPIC, "tuna melt")), use_repo_delete=False
    )
    assert res.status == "gone" and res.sql_absence, res.to_dict()
    assert res.deleted.get("state.messages", 0) == 3, (
        "the 'tuna melt' message must die too"
    )
    assert res.deleted.get("state.sessions.shells") == 2
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    conn.close()
    assert not byte_grep([db, Path(str(db) + "-wal")], "tuna melt")


def test_lcm_sweep_two_terms_alias_term_kills_lunch_nodes(tmp_path: Path):
    """Single-term leaves node 2 ('lunch plans') alive; with 'lunch' as an alias
    term the whole tree dies — and the generic per-table pass must complete with
    NO 'delete/scan failed' entries (the pre-fix signature on all four tables)."""
    db = tmp_path / "lcm.db"
    _mk_lcm_db(db)
    res, files = sweep_lcm_store(db, TermMatcher((TOPIC, "lunch")))
    assert res.status == "gone" and res.sql_absence, res.to_dict()
    assert not [u for u in res.unverified if "delete/scan failed" in u], res.to_dict()
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM summary_nodes").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM lcm_rollups").fetchone()[0] == 0
    conn.close()
    assert not byte_grep(files, "lunch")


# ------------------------------------------------------------- hindsight


def _fake_psql(touched: dict[str, int], *, slot: str = "", recycle: str = "off"):
    executed: list[str] = []
    seen_repairs: set[str] = set()
    tables = [
        "audit_log",
        "documents",
        "entities",
        "memory_links",
        "memory_units",
        "unit_children",
    ]

    def run(argv, sql):
        executed.append(sql)
        if "pg_tables" in sql:
            return 0, "\n".join(tables), ""
        if "information_schema.columns" in sql:
            tbl = sql.split("table_name='")[1].split("'")[0]
            if tbl == "unit_children":
                return 0, "", ""  # pure join table: no text columns
            if tbl == "memory_links":
                return 0, "note|text", ""
            if tbl == "entities":
                return 0, "canonical_name|character varying", ""
            if tbl == "documents":
                return 0, "original_text|text\nblob|bytea", ""
            if tbl == "audit_log":
                return 0, "details|jsonb", ""
            return 0, "text|text\nbank_id|character varying", ""
        if sql.startswith("WITH d AS (DELETE"):
            if "NOT EXISTS" in sql:  # entity orphan sweep
                return 0, "0", ""
            if "NOT IN" in sql:  # dangling-child repair: fires once per (child,col)
                sig = (
                    sql.split('WHERE "')[1].split('"')[0]
                    + sql.split('NOT IN (SELECT "')[1][:20]
                )
                if sig in seen_repairs:
                    return 0, "0", ""
                seen_repairs.add(sig)
                return 0, "2", ""
            tbl = sql.split('DELETE FROM "public"."')[1].split('"')[0]
            return 0, str(touched.get(tbl, 0)), ""
        if "NOT EXISTS" in sql:
            return 0, "0", ""
        if sql.startswith(
            ("SHOW wal_recycle", "ALTER SYSTEM", "SELECT pg_reload_conf")
        ):
            return 0, "" if not sql.startswith("SHOW") else recycle, ""
        if "pg_replication_slots" in sql:
            return 0, slot, ""
        if sql.startswith("VACUUM") or sql.startswith("CHECKPOINT"):
            return 0, "", ""
        if sql.startswith("SELECT COUNT(*)"):  # absence re-check
            return 0, "0", ""
        return 1, "", f"unhandled: {sql[:60]}"

    return run, executed


def test_hindsight_sweep_cascade_order_and_bytea_and_status():
    touched = {"memory_units": 3, "documents": 1, "audit_log": 2, "memory_links": 1}
    run, executed = _fake_psql(touched)
    target = PgTarget(
        psql_bin="psql",
        db="hindsight",
        user="pg",
        host="/tmp",
        port=5433,
        pgdata=Path("/tmp/pgdata"),
    )
    res = sweep_hindsight_store(target, TermMatcher((TOPIC,)), run=run)
    assert res.status == "gone" and res.sql_absence, res.to_dict()
    assert res.deleted["pg.memory_units"] == 3 and res.deleted["pg.audit_log"] == 2
    assert res.deleted["pg.unit_children.dangling_unit_id"] == 2
    deletes = [
        e for e in executed if e.startswith("WITH d AS (DELETE") and '"public"' in e
    ]
    order = [e.split('"')[3] for e in deletes]
    # cascade: link tables before the facts; entities only AFTER the dangling repair
    assert order.index("memory_links") < order.index("memory_units")
    assert order.index("unit_children") < order.index("entities")
    # bytea columns go through encode(...,'escape'); jsonb through ::text
    assert any("encode(\"blob\",'escape')" in e for e in deletes)
    assert any('"details"::text ILIKE' in e for e in deletes)
    # VACUUM FULL only on tables that actually lost rows
    vacuums = [e for e in executed if e.startswith("VACUUM")]
    assert sorted(v.split('"')[3] for v in vacuums) == [
        "audit_log",
        "documents",
        "memory_links",
        "memory_units",
        "unit_children",
    ]
    assert "CHECKPOINT" in executed


def test_hindsight_sweep_honest_about_wal_risk():
    run, _ = _fake_psql({"memory_units": 1}, slot="litestream_slot")
    target = PgTarget(psql_bin="psql", db="hindsight", user="pg")
    res = sweep_hindsight_store(target, TermMatcher((TOPIC,)), run=run)
    assert res.status == "unverified"  # slot pins WAL: byte cleanliness is not provable
    assert any("replication slots" in u for u in res.unverified)
    run, _ = _fake_psql({"memory_units": 1}, recycle="on")
    res = sweep_hindsight_store(target, TermMatcher((TOPIC,)), run=run)
    assert res.status == "unverified" and any(
        "wal_recycle" in u for u in res.unverified
    )


def test_hindsight_sweep_reports_survivors_as_failed():
    def run(argv, sql):
        if "pg_tables" in sql:
            return 0, "memory_units", ""
        if "information_schema" in sql:
            return 0, "text|text", ""
        if sql.startswith("WITH d AS (DELETE"):
            return 0, "0", ""  # delete claims nothing to remove...
        if sql.startswith(("SHOW", "SELECT slot", "VACUUM", "CHECKPOINT")):
            return 0, "", ""
        if "pg_replication_slots" in sql:
            return 0, "", ""
        if sql.startswith("SELECT COUNT(*)"):
            return 0, "7", ""  # ...but the absence gate finds 7: FAILED, not gone
        return 0, "", ""

    res = sweep_hindsight_store(
        PgTarget(psql_bin="p", db="d", user="u"), TermMatcher((TOPIC,)), run=run
    )
    assert res.status == "failed" and any("survive" in f for f in res.failures)


# ---------------------------------------------------------- clips + wiki


def _mk_wiki(tmp_path: Path) -> tuple[Path, Path, Path]:
    clips = tmp_path / "clips"
    wiki = tmp_path / "wiki"
    meta = tmp_path / "meta"
    for d in (clips, wiki, meta):
        d.mkdir()
    (clips / "aurora-launch.md").write_text("clip: the Aurora launch plan\n")
    (clips / "groceries.md").write_text("milk\n")
    # page named by codename (not the topic term); body carries the topic
    (wiki / "project-x.md").write_text("# Project X\nAlso known as Aurora. The page.\n")
    # survivor links the page but never mentions the topic term -> dangling link case
    (wiki / "team.md").write_text("See [[project-x]] for context.\n")
    (meta / "index.md").write_text("- [[groceries]]\n- [[project-x]]\n")
    return clips, wiki, meta


def test_files_sweep_deletes_scrubs_and_tombstones(tmp_path: Path):
    clips, wiki, meta = _mk_wiki(tmp_path)
    stones = TombstoneList(tmp_path / "forget")
    res = sweep_files_store(
        [clips, wiki],
        TermMatcher((TOPIC,)),
        stones,
        topic=TOPIC,
        aliases=("launch project",),
        wiki_meta=meta,
    )
    assert res.deleted["files.deleted"] == 2
    assert (
        not (clips / "aurora-launch.md").exists()
        and not (wiki / "project-x.md").exists()
    )
    assert (clips / "groceries.md").exists()
    idx = (meta / "index.md").read_text()
    assert "project-x" not in idx and "groceries" in idx
    assert "forget-x" in (meta / "log.md").read_text()
    # dangling link from a SURVIVOR is disclosed, page left intact
    assert any("dangling" in u and "team.md" in u for u in res.unverified)
    assert "[[project-x]]" in (wiki / "team.md").read_text()
    # tombstoned: curator gate denies re-promotion; acceptance = clipped-not-promoted
    assert stones.contains("aurora") and stones.contains("launch project")
    (clips / "aurora-again.md").write_text("new clip about Aurora\n")
    verdict = promotion_verdict(stones, candidate_path=clips / "aurora-again.md")
    assert not verdict.allowed and "Aurora" in verdict.matched


def test_files_sweep_reports_missing_root_as_unverified(tmp_path: Path):
    res = sweep_files_store(
        [tmp_path / "ghost"],
        TermMatcher((TOPIC,)),
        TombstoneList(tmp_path / "forget"),
        topic=TOPIC,
    )
    assert res.status == "unverified"


def test_wiki_log_line_is_redacted(tmp_path: Path):
    """The deletion log must not quote the forgotten topic via page titles."""
    _clips, wiki, meta = _mk_wiki(tmp_path)
    sweep_files_store(
        [wiki],
        TermMatcher((TOPIC,)),
        TombstoneList(tmp_path / "forget"),
        topic=TOPIC,
        wiki_meta=meta,
    )
    log = (meta / "log.md").read_text()
    assert "forget-x" in log and "redacted" in log
    assert TOPIC.lower() not in log.lower() and "project-x" not in log.lower()


def test_lcm_sweep_deletes_matching_payload_files(tmp_path: Path):
    """Payloads are THIS row's content: matching ones die here, survivors get
    byte-grepped, filename hits die too, and the token survives in none of them."""
    db = tmp_path / "lcm.db"
    _mk_lcm_db(db)
    payloads = tmp_path / "lcm-large-outputs"
    payloads.mkdir()
    (payloads / "big-1.json").write_text('{"doc": "full Aurora budget table"}')
    (payloads / "big-2.json").write_text('{"doc": "groceries table"}')
    (payloads / "aurora-secret.json").write_text('{"doc": "clean body"}')  # name hit
    res, files = sweep_lcm_store(db, TermMatcher((TOPIC,)), payload_dir=payloads)
    assert res.deleted.get("lcm.payload_files.deleted") == 2
    assert not (payloads / "big-1.json").exists()
    assert not (payloads / "aurora-secret.json").exists()
    assert (payloads / "big-2.json").exists()
    assert payloads / "big-2.json" in files
    assert not byte_grep(files, TOPIC)
    assert res.status == "gone", res.to_dict()
