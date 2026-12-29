"""CLI end-to-end: plant in every configured store, sweep once, proof JSON clean.

Round-1 review policy is pinned here: a skipped store or a missing snapshot
assertion FAILS the result; ``--allow-skip`` is the only way to acknowledge the
gap, and the proof table must print that acknowledgment loudly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from forget_sweep.cli import main
from forget_sweep.proof import byte_grep

from .test_stores import _mk_lcm_db, _mk_state_db

TOPIC = "Aurora"

_ZFS_SH = """#!/bin/sh
# fake zfs: 7-day horizon property; two snapshots, 1d and 2d old.
case "$1" in
  get)  echo "7" ;;
  list) now=$(date +%s)
        echo "tank/marisa@auto-1 $((now - 86400))"
        echo "tank/marisa@auto-2 $((now - 172800))" ;;
esac
"""


def _fake_zfs(tmp_path: Path, monkeypatch) -> None:
    zfs = tmp_path / "zfs"
    zfs.write_text(_ZFS_SH)
    zfs.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def _plant_home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    home.mkdir()
    _mk_state_db(home / "state.db")
    _mk_lcm_db(home / "lcm.db")
    clips = home / "clips"
    clips.mkdir()
    (clips / "aurora-note.md").write_text(f"clip about {TOPIC}\n")
    wiki = home / "wiki-pages"
    wiki.mkdir()
    (wiki / "aurora-project.md").write_text(f"promoted page about {TOPIC}\n")
    meta = home / "wiki-meta"
    meta.mkdir()
    (meta / "index.md").write_text("- [[aurora-project]]\n- [[groceries]]\n")
    (meta / "log.md").write_text("")
    (home / "sessions").mkdir()
    (home / "sessions" / "s-aurora.md").write_text(f"transcript: talk about {TOPIC}\n")
    return home


def _cfg(tmp_path: Path, home: Path, *, snapshots: bool, wiki: bool) -> Path:
    cfg: dict = {
        "hermes_home": str(home),
        "clips_dirs": [str(home / "clips")],
        "extra_roots": [str(home / "sessions")],
        "wiki_meta": str(home / "wiki-meta"),
    }
    if wiki:
        cfg["wiki_pages_dirs"] = [str(home / "wiki-pages")]
    if snapshots:
        cfg["snapshots"] = {
            "max_age_days": 14,
            "sides": [
                {
                    "side": "primary",
                    "dataset": "tank/marisa",
                    "horizon_property": "org.elight:snapshot-horizon-days",
                },
                {
                    "side": "replica",
                    "dataset": "gozer/marisa-replica",
                    "horizon_property": "org.elight:snapshot-horizon-days",
                },
            ],
        }
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps(cfg))
    return path


def test_cli_sweep_refuses_to_guess_at_live_stores(tmp_path: Path, monkeypatch, capsys):
    """Incident guard: no --config means NO sweep, ever (2026-11-29 lesson)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "definitely-live"))
    rc = main(["sweep", "--topic", "Aurora"])
    assert rc == 2
    assert "will not silently target" in capsys.readouterr().err


def test_cli_full_sweep_five_stores_and_snapshot_pass(
    tmp_path: Path, monkeypatch, capsys
):
    """All five stores + fake-zfs snapshot assertion: clean pass, five rows."""
    _fake_zfs(tmp_path, monkeypatch)
    home = _plant_home(tmp_path)
    cfg = _cfg(tmp_path, home, snapshots=True, wiki=True)
    proof = tmp_path / "proof.json"

    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--proof-out",
            str(proof),
            "--no-repo-delete",  # synthetic fixture db, not the repo's live schema
            "--allow-skip",  # hindsight Postgres is not configured on a unit-test box
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    report = json.loads(proof.read_text())
    assert report["ok"] is True
    assert report["allow_skip"] is True
    by_store = {s["store"]: s for s in report["stores"]}
    assert [s["store"] for s in report["stores"]] == [
        "1.session-store",
        "2.lcm-x",
        "3.hindsight",
        "4.clips",
        "5.wiki-pages",
    ], "five numbered stores, clips and wiki separate (Levi round-4 #1)"
    assert by_store["1.session-store"]["status"] == "gone"
    assert by_store["2.lcm-x"]["status"] == "gone"
    assert by_store["3.hindsight"]["status"] == "skipped"
    assert by_store["4.clips"]["status"] == "gone"
    assert by_store["5.wiki-pages"]["status"] == "gone"
    # snapshot assertion: fake zfs, both sides inside the 14-day horizon
    assert report["snapshot_assertion"]["ok"] is True
    assert {s["side"] for s in report["snapshot_assertion"]["sides"]} == {
        "primary",
        "replica",
    }
    # raw-byte truth, independent of the report
    for f in (home / "state.db", home / "lcm.db"):
        assert not byte_grep([f, Path(str(f) + "-wal")], TOPIC), f
    assert not list((home / "clips").glob("aurora*"))
    assert not list((home / "wiki-pages").glob("aurora*"))
    # the acknowledgment is printed, not hidden
    assert "SKIPS ACKNOWLEDGED" in out and "3.hindsight" in out
    assert "ALL GATES PASSED" in out

    # tombstone survived the sweep; curator gate denies a fresh clip on the topic
    (home / "clips" / "aurora-2.md").write_text(f"another {TOPIC} clip\n")
    rc = main(
        [
            "curator-check",
            "--candidate",
            str(home / "clips" / "aurora-2.md"),
            "--config",
            str(cfg),
        ]
    )
    assert rc == 1
    capsys.readouterr()
    assert (home / "forget" / "tombstones.jsonl").exists()
    # and a clean candidate sails through
    (home / "clips" / "groceries.md").write_text("milk\n")
    assert (
        main(
            [
                "curator-check",
                "--candidate",
                str(home / "clips" / "groceries.md"),
                "--config",
                str(cfg),
            ]
        )
        == 0
    )


def test_cli_skipped_surfaces_fail_the_result(tmp_path: Path, monkeypatch, capsys):
    """Review round 1 #3: skipped stores / missing snapshot NEVER print a pass."""
    home = _plant_home(tmp_path)
    cfg = _cfg(tmp_path, home, snapshots=False, wiki=False)
    proof = tmp_path / "proof.json"

    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--proof-out",
            str(proof),
            "--no-repo-delete",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2, out
    assert "NOT CLEAN" in out
    assert "ALL GATES PASSED" not in out
    report = json.loads(proof.read_text())
    assert report["ok"] is False
    assert set(report["skipped"]) == {
        "3.hindsight",
        "5.wiki-pages",
        "snapshot-assertion",
    }
    assert any("3.hindsight" in b for b in report["blockers"])
    assert any("snapshot-assertion" in b for b in report["blockers"])

    # --allow-skip flips the result, but the table still names every unproven surface
    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--proof-out",
            str(proof),
            "--no-repo-delete",
            "--allow-skip",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    report = json.loads(proof.read_text())
    assert report["ok"] is True and report["allow_skip"] is True
    assert "SKIPS ACKNOWLEDGED" in out
    for name in ("3.hindsight", "5.wiki-pages", "snapshot-assertion"):
        assert name in out


def test_cli_snapshot_assertion_failure_blocks_pass(
    tmp_path: Path, monkeypatch, capsys
):
    """A snapshot older than the horizon is a FAIL, not a footnote."""
    stale = tmp_path / "zfs"
    stale.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  get)  echo "7" ;;\n'
        '  list) now=$(date +%s); echo "tank/marisa@ancient $((now - 40*86400))" ;;\n'
        "esac\n"
    )
    stale.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    home = _plant_home(tmp_path)
    cfg = _cfg(tmp_path, home, snapshots=True, wiki=True)
    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--allow-skip",
            "--no-repo-delete",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "SNAPSHOT ASSERTION (separate, not a store): FAIL" in out
    assert "NOT CLEAN" in out


# ------------------------------------------------- pgdata byte gate (t_38e5e21d)


def _fake_hindsight_gone(monkeypatch) -> None:
    """Store-3 SQL sweep is not the subject here (test_pg_integration covers the
    live PG path); fake it as SQL-clean so the raw-byte gate alone decides the
    row — exactly the situation the 2026-12-09 demo hit with a wrong pgdata."""
    import forget_sweep.store_hindsight as sh
    from forget_sweep.proof import STATUS_GONE, StoreResult

    def fake_sweep(target, matcher, *, dry_run=False):
        res = StoreResult(store="3.hindsight", status=STATUS_GONE)
        res.sql_absence = True
        res.deleted["pg.memory_units"] = 2
        return res

    monkeypatch.setattr(sh, "sweep_hindsight_store", fake_sweep)


def _cfg_with_pgdata(tmp_path: Path, home: Path, pgdata: Path) -> Path:
    cfg = json.loads(_cfg(tmp_path, home, snapshots=False, wiki=True).read_text())
    cfg["hindsight"] = {
        "psql_bin": "/bin/true",  # never executed: sweep_hindsight_store is faked
        "db": "hindsight",
        "user": "hindsight",
        "pgdata": str(pgdata),
    }
    path = tmp_path / "cfg-hs.json"
    path.write_text(json.dumps(cfg))
    return path


@pytest.mark.parametrize("kind", ["empty", "missing"], ids=("empty-dir", "missing-dir"))
def test_cli_pgdata_without_files_is_unverified_not_clean(
    tmp_path: Path, monkeypatch, capsys, kind: str
):
    """Defect 2 regression: a configured pgdata path whose files we cannot read
    (wrong mount, typo'd/rotated path) proves NOTHING. The pre-fix run printed
    'byte-gate scope: 0 PGDATA files, 0 files', BYTES=clean, status gone, rc=0."""
    home = _plant_home(tmp_path)
    pgdata = tmp_path / "pgdata"
    if kind == "empty":
        pgdata.mkdir()  # configured, but zero files inside
    cfg = _cfg_with_pgdata(tmp_path, home, pgdata)
    _fake_hindsight_gone(monkeypatch)

    proof = tmp_path / "proof.json"
    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--proof-out",
            str(proof),
            "--no-repo-delete",
            "--allow-skip",
        ]
    )
    out = capsys.readouterr().out
    report = json.loads(proof.read_text())
    row = {s["store"]: s for s in report["stores"]}["3.hindsight"]
    assert row["byte_absence"] is None, f"0 files must NOT claim byte-clean: {row}"
    assert row["status"] == "unverified", out
    assert any("not swept" in u for u in row["unverified"]), row
    assert rc == 2 and "NOT CLEAN" in out, (
        "an unverified byte gate is a blocker, --allow-skip does not excuse it"
    )


def test_cli_pgdata_populated_clean_still_passes(tmp_path: Path, monkeypatch, capsys):
    """Over-correction guard: a REAL populated PGDATA with no topic bytes still
    byte-gates clean and the row stays gone."""
    home = _plant_home(tmp_path)
    pgdata = tmp_path / "pgdata"
    (pgdata / "base").mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("17\n")
    (pgdata / "base" / "1").write_bytes(b"\x00\x01postgres-ish\n")
    cfg = _cfg_with_pgdata(tmp_path, home, pgdata)
    _fake_hindsight_gone(monkeypatch)

    proof = tmp_path / "proof.json"
    rc = main(
        [
            "sweep",
            "--topic",
            TOPIC,
            "--config",
            str(cfg),
            "--proof-out",
            str(proof),
            "--no-repo-delete",
            "--allow-skip",
        ]
    )
    out = capsys.readouterr().out
    report = json.loads(proof.read_text())
    row = {s["store"]: s for s in report["stores"]}["3.hindsight"]
    assert rc == 0, out
    assert row["status"] == "gone" and row["byte_absence"] is True, row
    assert any("2 PGDATA files" in n for n in row["notes"]), row
