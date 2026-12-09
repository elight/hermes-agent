"""End-to-end proof against a REAL Postgres (pg0's own binaries, PG18):
plant the token in the heap AND force WAL, sweep, and grep PGDATA bytes.

This is the completeness Levi round-4 demanded: SQL absence + VACUUM FULL +
CHECKPOINT + raw-byte grep over database files AND pg_wal. Skips cleanly where no
pg0 installation exists (CI), which is why it lives apart from the unit tests.
"""

from __future__ import annotations

import glob
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import byte_grep
from forget_sweep.store_hindsight import (
    PgTarget,
    hindsight_pgdata_files,
    sweep_hindsight_store,
)

PG_BIN = next(
    iter(sorted(glob.glob(str(Path.home() / ".pg0/installation/*/bin")), reverse=True)),
    "",
)
pytestmark = pytest.mark.skipif(
    not (PG_BIN and (Path(PG_BIN) / "initdb").exists()),
    reason="no pg0 postgres binaries",
)

TOPIC = "Aurora"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_pg(tmp_path_factory):
    root = tmp_path_factory.mktemp("pglive")
    pgdata, sock = root / "data", root / "sock"
    sock.mkdir()
    port = _free_port()
    user = os.environ.get("USER", "postgres")
    initdb = subprocess.run(
        [f"{PG_BIN}/initdb", "-D", str(pgdata), "-U", user, "--auth=trust", "-N"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert initdb.returncode == 0, initdb.stderr
    start = subprocess.run(
        [
            f"{PG_BIN}/pg_ctl",
            "-D",
            str(pgdata),
            "-o",
            f"-p {port} -k {sock} -c fsync=off -c max_wal_size=64MB",
            "-l",
            str(root / "log"),
            "-w",
            "start",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert start.returncode == 0, (
        start.stdout + start.stderr + (root / "log").read_text()
    )
    yield {
        "pg_bin": PG_BIN,
        "port": port,
        "sock": str(sock),
        "db": "postgres",
        "user": user,
        "pgdata": pgdata,
    }
    subprocess.run(
        [f"{PG_BIN}/pg_ctl", "-D", str(pgdata), "-m", "fast", "stop"],
        capture_output=True,
        timeout=60,
        check=False,
    )


def _psql(env: dict, sql: str, db: str | None = None) -> str:
    out = subprocess.run(
        [
            f"{env['pg_bin']}/psql",
            "-X",
            "-qtA",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            env["sock"],
            "-p",
            str(env["port"]),
            "-U",
            env["user"],
            "-d",
            db or env["db"],
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_real_postgres_sweep_leaves_no_bytes(live_pg):
    env = live_pg
    _psql(
        env,
        """
        CREATE TABLE documents(id text PRIMARY KEY, original_text text);
        CREATE TABLE memory_units(id text PRIMARY KEY, text text, unit_type text);
        CREATE TABLE entities(id INTEGER PRIMARY KEY, canonical_name text);
        CREATE TABLE unit_children(unit_id text REFERENCES memory_units(id),
                                   entity_id integer REFERENCES entities(id));
        CREATE TABLE memory_links(source_id text REFERENCES memory_units(id),
                                  target_id text REFERENCES memory_units(id),
                                  note text);
        CREATE TABLE audit_log(id INTEGER PRIMARY KEY, details text);
    """,
    )
    _psql(
        env,
        f"""
        INSERT INTO entities VALUES (1,'{TOPIC}'), (2,'lunch');
        INSERT INTO documents VALUES ('doc-1','notes about {TOPIC} launch');
        INSERT INTO memory_units VALUES
          ('u-1','fact: {TOPIC} ships friday','fact'),
          ('u-2','obs: team prefers {TOPIC}','observation'),
          ('u-3','innocent fact about lunch','fact');
        INSERT INTO unit_children VALUES ('u-1',1), ('u-2',1), ('u-3',2);
        INSERT INTO memory_links VALUES ('u-1','u-2','links the {TOPIC} pair');
        INSERT INTO audit_log VALUES (1,'user retained {TOPIC} fact'), (2,'lunch audit');
    """,
    )
    # force WAL churn so the INSERT bytes sit in superseded-but-not-yet-dropped
    # segments (this is exactly the state the byte gate must survive)
    _psql(env, "SELECT pg_switch_wal(); SELECT pg_switch_wal();")

    target = PgTarget(
        psql_bin=f"{env['pg_bin']}/psql",
        db=env["db"],
        user=env["user"],
        host=env["sock"],
        port=env["port"],
        pgdata=env["pgdata"],
    )
    res = sweep_hindsight_store(target, TermMatcher((TOPIC,)))
    assert res.sql_absence and res.deleted.get("pg.memory_units") == 2, res.to_dict()
    assert res.deleted.get("pg.documents") == 1 and res.deleted.get("pg.audit_log") == 1
    assert res.deleted.get("pg.entities") == 1  # children predel'd by join
    uc_dead = res.deleted.get("pg.unit_children.cascade_unit_id", 0) + res.deleted.get(
        "pg.unit_children.dangling_unit_id", 0
    )
    assert uc_dead == 2  # children of the two dead facts, by join or repair
    links_dead = (
        res.deleted.get("pg.memory_links", 0)
        + res.deleted.get("pg.memory_links.cascade_source_id", 0)
        + res.deleted.get("pg.memory_links.cascade_target_id", 0)
    )
    assert links_dead == 1  # died once: text match or join-to-dead-unit
    assert res.status == "gone", f"unverified={res.unverified} failures={res.failures}"

    # innocent data intact
    assert "lunch audit" in _psql(env, "SELECT details FROM audit_log WHERE id=2")
    assert "innocent" in _psql(env, "SELECT text FROM memory_units WHERE id='u-3'")

    # THE gate: raw bytes of every data file and WAL segment, both case variants.
    files = hindsight_pgdata_files(Path(env["pgdata"]))
    assert files, "PGDATA walk found nothing — wrong path?"
    hits = byte_grep(files, TOPIC)
    assert not hits, f"raw-byte gate failed: {hits[:6]}"

    # and the token is provably absent at SQL level too
    for tbl, col in (
        ("memory_units", "text"),
        ("documents", "original_text"),
        ("entities", "canonical_name"),
        ("audit_log", "details"),
    ):
        n = _psql(env, f"SELECT COUNT(*) FROM {tbl} WHERE \"{col}\" ILIKE '%{TOPIC}%'")
        assert int(n) == 0, f"{tbl} still has {n} rows"
