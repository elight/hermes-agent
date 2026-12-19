"""CLI end-to-end: plant in every configured store, sweep once, proof JSON clean.

Round-1 review policy is pinned here: a skipped store or a missing snapshot
assertion FAILS the result; ``--allow-skip`` is the only way to acknowledge the
gap, and the proof table must print that acknowledgment loudly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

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
