"""Behaviour tests for the weekly spec-failure collector.

The collector (scripts/spec_retro_collect.py) scans every board's kanban.db —
the per-board SQLite file holding cards and their comments — for the PM
spec-check verdict lines the pipeline records on cards, and returns the ones
that fall inside the retro week. The pm profile's Monday cron job feeds this
JSON to the product manager to draft the weekly retro for Evan.
"""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from scripts import spec_retro_collect as src

ET = ZoneInfo("America/New_York")


def make_board(root: Path, slug: str) -> Path:
    """Create boards/<slug>/kanban.db with the two tables the collector reads."""
    board_dir = root / slug
    board_dir.mkdir(parents=True)
    db = board_dir / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,
            author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        """
    )
    con.close()
    return db


def make_stub_board(root: Path, slug: str) -> Path:
    """Create boards/<slug>/kanban.db as a legacy stub: opens as SQLite, zero tables.

    This is exactly the shape of the three leftover board databases on the live
    box (default/hermes/main) that review round 1 caught being filed as errors.
    """
    board_dir = root / slug
    board_dir.mkdir(parents=True)
    db = board_dir / "kanban.db"
    sqlite3.connect(db).close()  # an empty file SQLite still opens
    return db


def seed_card(db: Path, card_id: str, title: str) -> None:
    import sqlite3

    sqlite3.connect(db).execute(
        "INSERT INTO tasks (id, title) VALUES (?, ?)", (card_id, title)
    ).connection.commit()


def seed_comment(db: Path, card_id: str, author: str, body: str, when: datetime) -> int:
    import sqlite3

    con = sqlite3.connect(db)
    cur = con.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
        (card_id, author, body, int(when.timestamp())),
    )
    con.commit()
    cid = cur.lastrowid
    con.close()
    return cid


def et(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=ET)


# Week under test: Mon 2026-11-23 -> Mon 2026-11-30, America/New_York.
WEEK_START = et(2026, 11, 23, 0, 0)
WEEK_END = et(2026, 11, 30, 0, 0)


def collect_default(boards_root: Path) -> dict:
    return src.collect(boards_root, since=WEEK_START, until=WEEK_END)


def test_collects_major_and_critical_across_boards(tmp_path):
    agent_db = make_board(tmp_path, "hermes-agent")
    gpud_db = make_board(tmp_path, "gpud")
    seed_card(agent_db, "t_aaa1", "Widget exporter")
    seed_card(gpud_db, "t_bbb2", "Cache eviction")

    seed_comment(agent_db, "t_aaa1", "pm",
                 "spec_check severity=major\nMissed requirement (spec words): x",
                 et(2026, 11, 24, 9))
    seed_comment(gpud_db, "t_bbb2", "pm",
                 "spec_check severity=critical", et(2026, 11, 27, 15))
    # Not retro material: below-threshold severities and an out-of-week major.
    seed_comment(agent_db, "t_aaa1", "pm",
                 "spec_check severity=minor", et(2026, 11, 25, 9))
    seed_comment(agent_db, "t_aaa1", "pm",
                 "spec_check severity=pass", et(2026, 11, 25, 10))
    seed_comment(agent_db, "t_aaa1", "pm",
                 "spec_check severity=major", et(2026, 11, 16, 12))

    payload = collect_default(tmp_path)

    assert payload["boards_scanned"] == 2
    assert [(f["board"], f["card_id"], f["severity"]) for f in payload["failures"]] == [
        ("gpud", "t_bbb2", "critical"),
        ("hermes-agent", "t_aaa1", "major"),
    ]
    first = payload["failures"][1]
    assert first["card_title"] == "Widget exporter"
    assert first["author"] == "pm"
    assert isinstance(first["comment_id"], int)
    assert first["spec_wrong"] is False
    assert payload["window"]["since"].startswith("2026-11-23")
    assert payload["window"]["until"].startswith("2026-11-30")


def test_prose_mention_is_not_a_failure(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    # Quoting the verdict word in prose must not fabricate a retro entry:
    # the comment's own verdict is pass.
    seed_comment(
        db, "t_aaa1", "pm",
        "Review discussion mentioned `spec_check severity=major` as the level "
        "we narrowly avoided.\n\nspec_check severity=pass",
        et(2026, 11, 24, 9),
    )
    payload = collect_default(tmp_path)
    assert payload["failures"] == []


def test_multiple_verdict_lines_take_the_higher_and_flag(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(
        db, "t_aaa1", "pm",
        "Two-subagent verdict note, both levels recorded:\n"
        "spec_check severity=major\nspec_check severity=critical",
        et(2026, 11, 24, 9),
    )
    payload = collect_default(tmp_path)
    assert len(payload["failures"]) == 1
    entry = payload["failures"][0]
    assert entry["severity"] == "critical"
    assert entry["multiple_verdict_lines"] is True


def test_window_bounds_include_since_exclude_until(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=major", WEEK_START)
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=major", WEEK_END)
    payload = collect_default(tmp_path)
    assert len(payload["failures"]) == 1


def test_labeled_fields_extracted_and_missing_ones_are_none(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(
        db, "t_aaa1", "pm",
        "Verdict below.\n\n"
        "spec_check severity=major\n"
        'Missed requirement (spec words): "export must finish under 5s"\n'
        "What shipped instead: exports hang until the client times out.\n"
        "Evidence: repro at the deployed head, see run log 4411.\n"
        "Pipeline step that missed it: the correctness review seat.",
        et(2026, 11, 24, 9),
    )
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=critical", et(2026, 11, 25, 9))
    payload = collect_default(tmp_path)
    rich, bare = payload["failures"]
    assert rich["missed_requirement"] == '"export must finish under 5s"'
    assert rich["shipped_instead"] == "exports hang until the client times out."
    assert rich["evidence"] == "repro at the deployed head, see run log 4411."
    assert rich["pipeline_step"] == "the correctness review seat."
    assert all(bare[k] is None for k in
               ("missed_requirement", "shipped_instead", "evidence", "pipeline_step"))
    # Every failure entry carries the same field keys, drill-free.
    assert set(rich) == set(bare)


def test_spec_wrong_flag_major_and_pass_buckets(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_card(db, "t_ccc3", "Bad spec card")
    seed_comment(db, "t_aaa1", "pm",
                 "spec_check severity=major\nspec_check spec_wrong=yes",
                 et(2026, 11, 24, 9))
    seed_comment(db, "t_ccc3", "pm",
                 "spec_check severity=pass\nspec_check spec_wrong=yes",
                 et(2026, 11, 24, 10))
    payload = collect_default(tmp_path)
    assert [f["card_id"] for f in payload["failures"]] == ["t_aaa1"]
    assert payload["failures"][0]["spec_wrong"] is True
    assert [f["card_id"] for f in payload["spec_wrong_flags"]] == ["t_ccc3"]
    assert payload["spec_wrong_flags"][0]["severity"] == "pass"


def test_drill_and_dry_run_comments_excluded_and_counted(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(db, "t_aaa1", "pm",
                 "PM spec-check DRY RUN of the pm-check seat.\n\n"
                 "spec_check severity=major", et(2026, 11, 24, 9))
    seed_comment(db, "t_aaa1", "pm",
                 "TEST PAGE — drill, no incident. EXAMPLE VALUES follow.\n"
                 "spec_check severity=critical", et(2026, 11, 24, 10))
    seed_comment(db, "t_aaa1", "pm",
                 "spec_check severity=major", et(2026, 11, 24, 11))
    payload = collect_default(tmp_path)
    assert len(payload["failures"]) == 1
    assert payload["failures"][0]["created_at"].startswith("2026-11-24T11")
    assert payload["drills_skipped"] == 2


def test_moderate_with_spec_wrong_lands_in_flags(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_ccc3", "Bad spec card")
    seed_comment(db, "t_ccc3", "pm",
                 "spec_check severity=moderate\nspec_check spec_wrong=yes",
                 et(2026, 11, 24, 10))
    payload = collect_default(tmp_path)
    assert payload["failures"] == []
    assert [f["severity"] for f in payload["spec_wrong_flags"]] == ["moderate"]


def test_corrupt_and_partial_schema_dbs_are_errors_not_crashes(tmp_path):
    good_db = make_board(tmp_path, "hermes-agent")
    seed_card(good_db, "t_aaa1", "Widget exporter")
    seed_comment(good_db, "t_aaa1", "pm", "spec_check severity=major", et(2026, 11, 24, 9))
    make_board(tmp_path, "broken").write_bytes(b"not a database at all")
    stray = tmp_path / "not-a-board"
    stray.mkdir()
    sqlite3.connect(stray / "kanban.db").execute("CREATE TABLE unrelated (x)")
    payload = collect_default(tmp_path)
    assert len(payload["failures"]) == 1
    assert payload["boards_scanned"] == 3
    # Damaged databases keep landing in `errors`: corrupt bytes and a partial
    # schema both mean "something broke" and must page via the prompt's
    # degraded rule. Only the zero-table stub below is benign.
    assert sorted(e["board"] for e in payload["errors"]) == ["broken", "not-a-board"]
    assert payload["stubs"] == []


def test_zero_table_stub_boards_are_stubs_never_errors(tmp_path):
    """Review round 1 blocker: the zero-table legacy stubs on the live box
    (default/hermes/main) landed in `errors`, so every Monday would page
    @evan forever AND the prompt's degraded rule would suppress the retro in
    a week with a real failure. They are a permanent benign condition."""
    good_db = make_board(tmp_path, "hermes-agent")
    seed_card(good_db, "t_aaa1", "Widget exporter")
    seed_comment(good_db, "t_aaa1", "pm", "spec_check severity=major", et(2026, 11, 24, 9))
    stub_db = make_stub_board(tmp_path, "default")

    payload = collect_default(tmp_path)
    assert [f["card_id"] for f in payload["failures"]] == ["t_aaa1"]
    assert payload["errors"] == []
    assert payload["stubs"] == [{"board": "default", "path": str(stub_db)}]
    assert payload["boards_scanned"] == 2


def test_cli_stub_only_week_exits_zero(tmp_path, capsys):
    # Steady state on the live box: nothing but legacy stubs must still be a
    # healthy run (exit 0, JSON out) — the retro proceeds with zero failures.
    make_stub_board(tmp_path, "default")
    make_stub_board(tmp_path, "hermes")
    rc = src.main(week_args(tmp_path))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["errors"] == []
    assert sorted(s["board"] for s in payload["stubs"]) == ["default", "hermes"]


def test_root_board_db_is_scanned_as_root_and_absence_is_silent(tmp_path):
    # The root board database (board `root`) lives in the Hermes home, beside
    # the kanban/boards folder rather than inside it — review round 1 caught
    # the glob missing it entirely. Cards can be filed there, so it is part of
    # the board universe.
    make_board(tmp_path, "hermes-agent")
    home_db = tmp_path.parent / "kanban.db"
    con = sqlite3.connect(home_db)
    con.executescript(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL);"
        "CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,"
        " author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);"
    )
    con.close()
    seed_card(home_db, "t_root1", "Root board card")
    seed_comment(home_db, "t_root1", "pm", "spec_check severity=major", et(2026, 11, 24, 9))

    payload = src.collect(tmp_path, since=WEEK_START, until=WEEK_END, root_db=home_db)
    assert [(f["board"], f["card_id"], f["severity"]) for f in payload["failures"]] == [
        ("root", "t_root1", "major"),
    ]
    assert payload["boards_scanned"] == 2
    assert payload["errors"] == [] and payload["stubs"] == []

    # An install without that database skips it silently: no failure, no error.
    payload = src.collect(tmp_path, since=WEEK_START, until=WEEK_END,
                          root_db=tmp_path.parent / "absent.kanban.db")
    assert payload["boards_scanned"] == 1
    assert payload["failures"] == []
    assert payload["errors"] == [] and payload["stubs"] == []


def test_root_db_reachable_via_board_symlink_is_scanned_once(tmp_path):
    """Dedup regression (nit, round-2 review of t_0f322c6f): the root-db dedup
    branch (collect(): root_db.resolve() not in {p.resolve() ...}) must skip
    the root target when the boards glob already found the same file. On a
    box where ~/.hermes/kanban.db is also reachable inside the boards root
    (symlink boards/<x>/kanban.db -> it), scanning it twice would silently
    double-count that board's failures in the Monday retro."""
    # Stands in for ~/.hermes/kanban.db: a real root DB OUTSIDE the boards
    # root, reachable INSIDE it only through a symlinked board directory.
    home_db = tmp_path.parent / "dedup-home.kanban.db"
    con = sqlite3.connect(home_db)
    con.executescript(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL);"
        "CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,"
        " author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);"
    )
    con.close()
    seed_card(home_db, "t_root1", "Root board card")
    seed_comment(home_db, "t_root1", "pm",
                 "spec_check severity=major", et(2026, 11, 24, 9))
    mirror = tmp_path / "mirrored"
    mirror.mkdir()
    (mirror / "kanban.db").symlink_to(home_db)

    payload = src.collect(tmp_path, since=WEEK_START, until=WEEK_END,
                          root_db=home_db)

    # One file on disk is one scan, and its card is counted exactly once.
    assert payload["boards_scanned"] == 1
    assert len(payload["failures"]) == 1
    # The board appears under exactly one name: the boards-glob directory
    # name wins and the dedup drops the duplicate "root" target.
    assert {f["board"] for f in payload["failures"]} == {"mirrored"}
    assert payload["errors"] == [] and payload["stubs"] == []


def test_cli_scans_root_db_via_flag(tmp_path, capsys):
    make_board(tmp_path, "hermes-agent")
    home_db = tmp_path / "root-home.kanban.db"
    con = sqlite3.connect(home_db)
    con.executescript(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL);"
        "CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,"
        " author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);"
    )
    con.close()
    seed_card(home_db, "t_root1", "Root board card")
    seed_comment(home_db, "t_root1", "pm",
                 "spec_check severity=critical", et(2026, 11, 26, 9))
    rc = src.main(["--boards-root", str(tmp_path), "--root-db", str(home_db),
                   "--since", "2026-11-23T00:00", "--until", "2026-11-30T00:00"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [(f["board"], f["card_id"]) for f in payload["failures"]] == [("root", "t_root1")]


def test_underscore_prefixed_board_dirs_are_skipped(tmp_path):
    db = make_board(tmp_path, "_archived")
    seed_card(db, "t_aaa1", "Old card")
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=critical", et(2026, 11, 24, 9))
    payload = collect_default(tmp_path)
    assert payload["boards_scanned"] == 0
    assert payload["failures"] == []


def test_default_window_is_the_last_completed_monday_week(tmp_path):
    # Evan's Monday 07:00 Eastern run covers the week that just ended.
    since, until = src.default_window(et(2026, 11, 30, 7, 0))
    assert (since.isoformat(), until.isoformat()) == (
        "2026-11-23T00:00:00-05:00", "2026-11-30T00:00:00-05:00")
    # Sunday 20:00 covers the week ending the NEXT morning: the current week
    # is not complete yet, so a manual run must not report a week that is
    # still in progress (the just-ended week is what a Sunday run owes).
    sun_since, sun_until = src.default_window(et(2026, 11, 29, 20, 0))
    assert (sun_since, sun_until) == (since - timedelta(days=7), since)
    # DST is pinned with a window that crosses the shift (2026-11-01, EDT->EST):
    # it opens in -04:00 daylight time and closes in -05:00 standard time, so
    # its real-time length is 7 days plus the repeated hour.
    later_since, later_until = src.default_window(et(2026, 11, 2, 7, 0))
    assert (later_since.isoformat(), later_until.isoformat()) == (
        "2026-10-26T00:00:00-04:00", "2026-11-02T00:00:00-05:00")
    # Real-time length via epoch seconds: this box's aware-datetime subtraction
    # is unreliable (see module comment); .timestamp() is the sane path.
    assert later_until.timestamp() - later_since.timestamp() == 7 * 86400 + 3600


def test_orphan_comment_reports_without_card_row(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_comment(db, "t_gone9", "pm", "spec_check severity=major", et(2026, 11, 24, 9))
    payload = collect_default(tmp_path)
    entry = payload["failures"][0]
    assert entry["card_id"] == "t_gone9"
    assert entry["card_title"] is None


def test_malformed_created_at_is_counted_not_fatal(tmp_path):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=major", et(2026, 11, 24, 9))
    with sqlite3.connect(db) as con:  # a row no real writer would produce
        con.execute("INSERT INTO task_comments (task_id, author, body, created_at) "
                    "VALUES ('t_aaa1', 'pm', 'spec_check severity=critical', 'not-a-time')")
    payload = collect_default(tmp_path)
    assert [f["severity"] for f in payload["failures"]] == ["major"]
    assert payload["malformed_comments"] == 1


def week_args(root):
    # --root-db points at a deliberately absent file: these fixtures describe
    # a boards-universe only. Without it, main()'s default would read the
    # operator's real ~/.hermes/kanban.db and the suite would not be hermetic.
    return ["--boards-root", str(root),
            "--root-db", str(root.parent / "absent-root.kanban.db"),
            "--since", "2026-11-23T00:00", "--until", "2026-11-30T00:00"]


def test_cli_prints_json_exit_zero(tmp_path, capsys):
    db = make_board(tmp_path, "hermes-agent")
    seed_card(db, "t_aaa1", "Widget exporter")
    seed_comment(db, "t_aaa1", "pm", "spec_check severity=major", et(2026, 11, 24, 9))
    rc = src.main(week_args(tmp_path))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [f["card_id"] for f in payload["failures"]] == ["t_aaa1"]


def test_cli_zero_failure_week_still_prints_exit_zero(tmp_path, capsys):
    make_board(tmp_path, "hermes-agent")
    rc = src.main(week_args(tmp_path))
    assert rc == 0
    out = capsys.readouterr().out
    assert json.loads(out)["failures"] == []


def test_cli_missing_root_exits_two_quietly_on_stdout(tmp_path, capsys):
    rc = src.main(week_args(tmp_path / "nope"))
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "nope" in captured.err


def test_cli_root_without_readable_boards_exits_two(tmp_path, capsys):
    (tmp_path / "_archived").mkdir()
    rc = src.main(week_args(tmp_path))
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == "" and captured.err


def test_cli_naive_times_are_eastern_and_now_drives_default_window(tmp_path, capsys):
    make_board(tmp_path, "hermes-agent")  # healthy root, zero verdicts
    rc = src.main(["--boards-root", str(tmp_path),
                   "--root-db", str(tmp_path.parent / "absent-root.kanban.db"),
                   "--now", "2026-11-30T07:00"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window"]["since"] == "2026-11-23T00:00:00-05:00"
    assert payload["window"]["until"] == "2026-11-30T00:00:00-05:00"
