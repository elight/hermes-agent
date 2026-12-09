"""Store 3 — Hindsight memory bank (local Postgres, hindsight-api <= 0.10.3).

Why raw SQL and not the API: the installed engine has entity deletes
(``delete_document``, ``delete_memories``, HTTP DELETE endpoints) but NO topic/text
predicate — ``delete_where`` matches type/metadata/tags only — and the engine's
deletes never touch the tables that also retain fact text (``audit_log``,
``llm_requests``, ``async_operations``, ``file_storage``). A privacy sweep must be
complete, so this module deletes by TEXT across every user table, in the engine's
own cascade order for the ones with foreign keys:

    memory_links -> observation_history -> memory_units (the facts, incl.
    observations) -> entities (after orphaning) -> everything else by text.

Rows whose jsonb payloads embed the term go too (``payload::text ILIKE``); bytea
columns are matched via ``encode(col,'escape')``. After deletion: VACUUM FULL on
touched tables (plain VACUUM leaves the dead tuple readable on the page), CHECKPOINT
(PG14+ default ``wal_recycle=off`` DROPS superseded WAL segments, which is what
carries the old INSERT bytes away). Replication slots or ``wal_recycle=on`` would
keep those bytes — both are CHECKED and reported, never assumed.

This is the machinery that rides along in the upstream feature request: a real
topic-forget API should not need a customer to replicate the cascade.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import (
    STATUS_FAILED,
    STATUS_GONE,
    STATUS_UNVERIFIED,
    StoreResult,
)

#: Tables that must never be text-deleted (schema bookkeeping; a delete bricks migrations).
SKIP_TABLES = frozenset({"schema_migrations", "alembic_version", "spatial_ref_sys"})

#: Cascade order first (FK parents), then the rest alphabetically.
#: ``entities`` is handled separately, AFTER the dangling-child repair below.
CASCADE_FIRST = (
    "memory_links",
    "observation_history",
    "memory_units",
    "unit_children",
    "entity_cooccurrences",
)

#: Dangling-child repairs replicating the engine's delete_document cascade: text
#: deletes kill the parents; these clear the child rows that carry no text of their
#: own but RESTRICT the parents' deletion if left behind. (child, col, parent, pcol)
DANGLING_FIXES = (
    ("unit_children", "unit_id", "memory_units", "id"),
    ("memory_links", "source_id", "memory_units", "id"),
    ("memory_links", "target_id", "memory_units", "id"),
    ("observation_history", "unit_id", "memory_units", "id"),
    ("entity_cooccurrences", "entity_a", "entities", "id"),
    ("entity_cooccurrences", "entity_b", "entities", "id"),
    ("unit_children", "entity_id", "entities", "id"),
)

_PSQL_TIMEOUT = 120


@dataclass
class PgTarget:
    """How to reach the bank database. The password is an ENV VAR NAME — its value
    never appears in argv, config, logs, or this module's memory."""

    psql_bin: str
    db: str
    user: str
    host: str | None = None  # socket dir or host
    port: int | None = None
    password_env: str = "HINDSIGHT_FORGET_PGPASSWORD"
    pgdata: Path | None = None  # for the raw-byte gate
    schema: str = "public"

    def base_argv(self) -> list[str]:
        argv = [
            self.psql_bin,
            "-X",
            "-qtA",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            self.db,
            "-U",
            self.user,
        ]
        if self.host:
            argv += ["-h", str(self.host)]
        if self.port:
            argv += ["-p", str(self.port)]
        return argv


RunCmd = Callable[[list[str], str], tuple[int, str, str]]


def _default_run(argv: list[str], sql: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv + ["-c", sql],
        input=None,
        capture_output=True,
        text=True,
        timeout=_PSQL_TIMEOUT,
        env=os.environ.copy(),
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_sql(
    target: PgTarget, sql: str, run: RunCmd = _default_run
) -> tuple[bool, str]:
    rc, out, err = run(target.base_argv(), sql)
    return rc == 0, (out or err).strip()


def _escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _predicate(
    target: PgTarget, col: str, terms: tuple[str, ...], datatype: str
) -> str:
    if datatype == "bytea":
        expr = f"encode(\"{col}\",'escape')"
    else:
        expr = f'"{col}"::text'
    ors = " OR ".join(f"{expr} ILIKE '%{_escape(t)}%' ESCAPE '\\'" for t in terms)
    return f"({ors})"


def _user_tables(target: PgTarget, run: RunCmd) -> tuple[list[str], list[str]]:
    sql = (
        "SELECT tablename FROM pg_tables WHERE schemaname = "
        f"'{target.schema}' ORDER BY tablename"
    )
    ok, out = _run_sql(target, sql, run)
    if not ok:
        return [], [f"table census failed: {out}"]
    tables = [t for t in out.splitlines() if t.strip() and t.strip() not in SKIP_TABLES]
    return tables, []


def _text_columns(target: PgTarget, table: str, run: RunCmd) -> list[tuple[str, str]]:
    sql = (
        "SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE table_schema='{target.schema}' AND table_name='{table}' "
        "AND data_type IN ('text','character varying','character','json','jsonb','bytea')"
    )
    ok, out = _run_sql(target, sql, run)
    if not ok:
        return []
    cols = []
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) == 2:
            cols.append((parts[0].strip(), parts[1].strip()))
    return cols


def sweep_hindsight_store(
    target: PgTarget,
    matcher: TermMatcher,
    *,
    run: RunCmd = _default_run,
    dry_run: bool = False,
) -> StoreResult:
    result = StoreResult(store="3.hindsight")
    tables, census_failures = _user_tables(target, run)
    if census_failures:
        result.status = STATUS_FAILED
        result.failures.extend(census_failures)
        return result
    if not tables:
        result.status = STATUS_UNVERIFIED
        result.unverified.append("no user tables found — wrong database/schema?")
        return result

    # WAL hygiene FIRST: PG's default wal_recycle=on RENAMES superseded segments
    # (old bytes survive under future names). A privacy sweep owns this duty:
    # disable recycling up front so every checkpoint after the deletes UNLINKS
    # the segments that hold the original INSERT bytes.
    if not dry_run:
        ok, out = _run_sql(target, "ALTER SYSTEM SET wal_recycle = off", run)
        if ok:
            _run_sql(target, "SELECT pg_reload_conf()", run)
            result.note(
                "wal_recycle disabled for this instance (sweep policy): "
                "superseded WAL segments are dropped, not recycled"
            )
        else:
            result.unverified.append(
                f"could not disable wal_recycle (need superuser?): {out}"
            )

    ordered = [t for t in CASCADE_FIRST if t in tables] + sorted(
        t for t in tables if t not in CASCADE_FIRST and t != "entities"
    )
    present = set(tables)

    def _parent_predicate(parent: str) -> str | None:
        cols = _text_columns(target, parent, run)
        if not cols:
            return None
        return " OR ".join(_predicate(target, c, matcher.terms, dt) for c, dt in cols)

    def _cascade_predel() -> None:
        """Delete child rows JOINED to soon-dying parents BEFORE the parent delete.

        Dangling-repair alone deadlocks under RESTRICT FKs: the child is not
        dangling until the parent dies, and the parent cannot die while the child
        lives. The engine's delete_document solves it by join; so do we. Dangling
        repair stays as the safety net for children orphaned by later passes.
        """
        for child, col, parent, pcol in DANGLING_FIXES:
            if child not in present or parent not in present:
                continue
            pred = _parent_predicate(parent)
            if not pred:
                continue
            ok, out = _run_sql(
                target,
                f'WITH d AS (DELETE FROM "{target.schema}"."{child}" '
                f'WHERE "{col}" IN (SELECT "{pcol}" FROM "{target.schema}"."{parent}" WHERE {pred}) '
                "RETURNING 1) SELECT COUNT(*) FROM d",
                run,
            )
            if not ok:
                result.failures.append(f"cascade pre-delete {child}.{col}: {out}")
            elif out.isdigit() and int(out):
                key = f"pg.{child}.cascade_{col}"
                result.deleted[key] = result.deleted.get(key, 0) + int(out)

    def _delete_text_rows(table: str) -> tuple[bool, str]:
        """Text-delete one table. Returns (ok, error)."""
        cols = _text_columns(target, table, run)
        if not cols:
            return True, ""
        pred = " OR ".join(_predicate(target, c, matcher.terms, dt) for c, dt in cols)
        if dry_run:
            ok, out = _run_sql(
                target,
                f'SELECT COUNT(*) FROM "{target.schema}"."{table}" WHERE {pred}',
                run,
            )
            if ok and out.isdigit() and int(out):
                result.deleted[f"pg.{table}.matched"] = int(out)
            elif not ok:
                result.unverified.append(f"pg.{table}: count failed: {out}")
            return ok, out
        ok, out = _run_sql(
            target,
            f'WITH d AS (DELETE FROM "{target.schema}"."{table}" WHERE {pred} RETURNING 1) '
            "SELECT COUNT(*) FROM d",
            run,
        )
        if ok:
            count = int(out) if out.isdigit() else 0
            if count:
                result.deleted[f"pg.{table}"] = count
        return ok, out

    # First pass. Parent deletes may be refused by RESTRICT FKs from child rows
    # that carry no text (join tables); pre-delete those children by join, and
    # retry any still-refused deletes AFTER the dangling repair below.
    if not dry_run:
        _cascade_predel()
        if result.failures:
            result.status = STATUS_FAILED
            return result
    retry: list[tuple[str, str]] = []
    for table in ordered:
        ok, err = _delete_text_rows(table)
        if not ok:
            retry.append((table, err))

    # Dangling-child repair (engine delete_document equivalent), census-guarded.
    # Run repair -> retry refused parent deletes -> repair again: the first retry
    # can create NEW danglings (e.g. link rows to units removed on retry).

    def run_repairs() -> None:
        for child, col, parent, pcol in DANGLING_FIXES:
            if child not in present or parent not in present:
                continue
            ok, out = _run_sql(
                target,
                f'WITH d AS (DELETE FROM "{target.schema}"."{child}" '
                f'WHERE "{col}" NOT IN (SELECT "{pcol}" FROM "{target.schema}"."{parent}") '
                "RETURNING 1) SELECT COUNT(*) FROM d",
                run,
            )
            if not ok:
                result.failures.append(f"cascade repair {child}.{col}: {out}")
            elif out.isdigit() and int(out):
                key = f"pg.{child}.dangling_{col}"
                result.deleted[key] = result.deleted.get(key, 0) + int(out)

    for attempt in (1, 2):
        run_repairs()
        still: list[tuple[str, str]] = []
        for table, first_err in retry:
            ok, err = _delete_text_rows(table)
            if not ok:
                still.append((table, first_err if attempt == 1 else err))
        retry = still
        if not retry:
            break
    for table, err in retry:
        result.failures.append(
            f"pg.{table}: delete refused even after cascade repair: {err[:200]}"
        )
    if result.failures:
        result.status = STATUS_FAILED
        return result

    # entities die last (their children were repaired above), then orphans.
    if "entities" in present:
        ok, err = _delete_text_rows("entities")
        if not ok:
            result.failures.append(f"pg.entities: delete failed: {err}")
            result.status = STATUS_FAILED
            return result
        run_repairs()  # entity deletes can orphan unit_children rows

    if dry_run:
        result.status = STATUS_UNVERIFIED
        result.note(f"dry-run: nothing deleted (matched={bool(result.deleted)})")
        return result

    ok, out = _run_sql(
        target,
        "WITH d AS (DELETE FROM entities e WHERE NOT EXISTS "
        "(SELECT 1 FROM unit_children uc WHERE uc.entity_id = e.id) RETURNING 1) SELECT COUNT(*) FROM d",
        run,
    )
    if ok and out.isdigit() and int(out):
        result.deleted["pg.entities.orphans"] = int(out)
    elif not ok:
        result.unverified.append(f"entity orphan cleanup failed: {out}")

    # WAL / slot honesty: the byte gate's claim depends on these.
    ok, out = _run_sql(target, "SHOW wal_recycle", run)
    if ok and out.strip().lower() == "on":
        result.unverified.append(
            "wal_recycle=on: superseded WAL segments are recycled, not dropped — old bytes may linger in pg_wal"
        )
    ok, out = _run_sql(target, "SELECT slot_name FROM pg_replication_slots", run)
    if ok and out.strip():
        result.unverified.append(f"replication slots hold WAL: {out.split()}")
    elif not ok:
        result.unverified.append("could not inspect pg_replication_slots")

    # Durability: VACUUM FULL touched tables so dead tuples stop being readable,
    # then CHECKPOINT so superseded WAL segments are dropped.
    touched = {
        t for k in result.deleted for t in [k[3:].split(".")[0]] if k.startswith("pg.")
    }
    for table in sorted(touched):
        if table in present:
            ok, out = _run_sql(
                target, f'VACUUM (FULL) "{target.schema}"."{table}"', run
            )
            if not ok:
                result.failures.append(f"VACUUM FULL {table} failed: {out}")
    ok, out = _run_sql(target, "CHECKPOINT", run)
    if not ok:
        result.unverified.append(f"CHECKPOINT failed (old WAL may hold text): {out}")

    # SQL-level absence gate: re-SELECT across every table.
    for table in ordered + (["entities"] if "entities" in present else []):
        cols = _text_columns(target, table, run)
        if not cols:
            continue
        pred = " OR ".join(_predicate(target, c, matcher.terms, dt) for c, dt in cols)
        ok, out = _run_sql(
            target,
            f'SELECT COUNT(*) FROM "{target.schema}"."{table}" WHERE {pred}',
            run,
        )
        if not ok:
            result.unverified.append(f"absence check {table} failed: {out}")
            result.sql_absence = False
            break
        if out.isdigit() and int(out):
            result.failures.append(f"pg.{table}: {out} rows survive the sweep")
            result.sql_absence = False
            break
    else:
        result.sql_absence = not result.unverified or all(
            "wal" in u.lower() or "slot" in u.lower() for u in result.unverified
        )

    if result.sql_absence and not result.failures:
        result.status = STATUS_UNVERIFIED if result.unverified else STATUS_GONE
    else:
        result.status = STATUS_FAILED
    return result


def hindsight_pgdata_files(pgdata: Path) -> list[Path]:
    """Every regular file under PGDATA (base/, pg_wal/ included) for the byte gate."""
    pgdata = Path(pgdata)
    return [p for p in pgdata.rglob("*") if p.is_file() and p.stat().st_size > 0]


def build_upstream_request_body(topic_example: str, deleted_summary: str) -> str:
    """Body for the upstream hindsight feature request (see README for where to file)."""
    return f"""# Feature request: native topic/text forget for memory banks

## Why
Hindsight {"<="}0.10.3 has entity-scoped deletes (`delete_document`, `delete_memories`,
HTTP `DELETE /v1/default/banks/{{bank}}/memories`, `delete_where`) but nothing that
answers "this TEXT must be gone from every table, everywhere, now". `delete_where`
matches type/metadata/tags only — not fact text. A user-facing "forget X" (privacy
right-to-erasure) therefore requires customers to replicate the engine's cascade in
raw SQL, which is version-fragile and, worse, misses retention the engine does not
cascade over (`audit_log`, `llm_requests`, `async_operations`, `file_storage.data`).

## What we had to build instead
A store-level sweep that introspects every user table and deletes rows whose
text/jsonb/bytea columns match a term (case-insensitive substring), in the engine's
own cascade order: memory_links -> observation_history -> memory_units -> orphan
entities -> leak tables; then VACUUM FULL + CHECKPOINT so the bytes leave the data
files and superseded WAL segments; then a raw-byte grep of PGDATA + pg_wal as proof.
Example outcome from our test sweep: {deleted_summary}

## Ask
1. `POST /v1/default/banks/{{bank}}/forget` {{query|terms[]}} -> deletes facts,
   documents, chunks, entities, AND the retention copies (audit/request/operation
   logs, stored files), server-side, transactionally.
2. A documented guarantee that engine deletes cover ALL text retention (or a
   `vacuum=full`-style byte hygiene option).
3. `wal_hygiene=on` for single-node privacy deployments (slot-less WAL drop).
"""
