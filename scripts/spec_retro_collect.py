#!/usr/bin/env python3
"""Collect the week's major-or-worse PM spec-check failures for the Monday retro.

The PM spec-check seat (docs/pipeline-prompts/pm-check.md) records its verdict
on a card as a line alone: ``spec_check severity=<pass|minor|moderate|major|critical>``.
``major`` and ``critical`` mean the pipeline as a whole failed Evan, so they are
gathered every Monday morning into the weekly retro (card t_0f322c6f). This
script is the capture layer: deterministic collection from every board's
kanban.db (the SQLite file holding that board's cards and comments) plus the
root board database ``~/.hermes/kanban.db`` (reported as board ``root``), no
model in the loop. It prints one JSON document to stdout — always, even for an
empty week, because the Monday cron job treats empty script output as "nothing
to report" and would skip the retro line that proves the job is alive.

Alarm design (review round 1, card t_0f322c6f): steady state must never page,
and a benign diagnostic must never silence the payload. A database that opens
but holds ZERO tables is a legacy stub — a permanent benign condition — so it
is listed in ``stubs`` and never in ``errors``. Only genuinely damaged
databases (corrupt bytes, unreadable, partial schema) land in ``errors``, the
one field the PM prompt treats as a job-health incident.

Stdlib only. Read-only against the databases. Exit codes:
  0  scan completed (zero failures is a normal result; damaged databases are
     reported in ``errors`` and still exit 0 — the prompt's degraded rule
     reads that field, the exit code does not have to carry it)
  2  no boards root / not one board database FILE found (the job-dead signal:
     there is nothing on disk to scan at all)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 2
TIMEZONE = "America/New_York"
RETRO_SEVERITIES = ("major", "critical")
SEVERITY_RANK = {"pass": 0, "minor": 1, "moderate": 2, "major": 3, "critical": 4}
SPEC_WRONG_LINE = "spec_check spec_wrong=yes"
# A spec-check seat told to rehearse (dry run) or rehearse a page (drill /
# TEST PAGE) writes the same verdict shape as a real seat. Those lines are
# exercise data and must never enter the retro or page anyone (wiki law:
# never act on drill data). Markers are deliberately blunt and documented.
DRILL_MARKERS = ("dry run", "test page", "drill")
FIELD_LABELS = {
    "missed_requirement": "Missed requirement (spec words):",
    "shipped_instead": "What shipped instead:",
    "evidence": "Evidence:",
    "pipeline_step": "Pipeline step that missed it:",
}


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_eastern(value: str) -> datetime:
    """ISO datetime; a naive one means Eastern wall-clock time (Evan's zone)."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo(TIMEZONE))


def default_window(now: datetime) -> tuple[datetime, datetime]:
    """The last completed Monday 00:00 -> Monday 00:00 week, Eastern.

    The Monday 07:00 Eastern cron run therefore reports the week that just
    ended. Both ends are built from calendar dates resolved to Eastern
    midnight (not absolute-time subtraction), so a window spanning the DST
    shift carries each end's true offset — the shift week is 7 days plus the
    repeated hour in real time.
    """
    tz = ZoneInfo(TIMEZONE)
    local = now.astimezone(tz)
    this_monday = local.date() - timedelta(days=local.weekday())
    start_date = this_monday - timedelta(days=7)
    return (datetime.combine(start_date, datetime.min.time(), tzinfo=tz),
            datetime.combine(this_monday, datetime.min.time(), tzinfo=tz))


def _parse_comment(body: str) -> dict:
    """Verdict lines, spec_wrong flag, drill flag and labeled fields of one comment."""
    lines = (body or "").splitlines()
    stripped = [line.strip() for line in lines]
    verdicts = [s.removeprefix("spec_check severity=")
                for s in stripped if s.startswith("spec_check severity=")]
    verdicts = [v for v in verdicts if v in SEVERITY_RANK]
    fields = {key: None for key in FIELD_LABELS}
    for line in stripped:
        for key, label in FIELD_LABELS.items():
            if line.startswith(label):
                value = line[len(label):].strip()
                if value:
                    fields[key] = value
    lowered = (body or "").lower()
    return {
        "verdicts": verdicts,
        "spec_wrong": SPEC_WRONG_LINE in stripped,
        "is_drill": any(marker in lowered for marker in DRILL_MARKERS),
        **fields,
    }


class _ZeroTableDatabase(Exception):
    """The file opens as SQLite but holds no tables at all.

    A legacy stub database (zero-byte or schemaless leftover): permanently
    benign, never a job-health incident. collect() files these under `stubs`,
    never under `errors`, so the Monday page keeps meaning "something broke".
    """


def _scan_board(board_name: str, db_path: Path, since_s: float, until_s: float) -> tuple[list[dict], list[dict], int, int]:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        tables = con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        if not tables:
            raise _ZeroTableDatabase(str(db_path))
        rows = con.execute(
            "SELECT tc.id, tc.task_id, t.title, tc.author, tc.created_at, tc.body "
            "FROM task_comments tc LEFT JOIN tasks t ON t.id = tc.task_id"
        ).fetchall()
    finally:
        con.close()

    failures: list[dict] = []
    spec_wrong_flags: list[dict] = []
    drills = 0
    malformed = 0
    for comment_id, card_id, card_title, author, created_at, body in rows:
        parsed = _parse_comment(body)
        if not parsed["verdicts"]:
            continue
        try:
            created_at = float(created_at)
        except (TypeError, ValueError):
            malformed += 1
            continue
        if not (since_s <= created_at < until_s):
            continue
        if parsed["is_drill"]:
            drills += 1
            continue
        top = max(parsed["verdicts"], key=SEVERITY_RANK.__getitem__)
        if top not in RETRO_SEVERITIES and not parsed["spec_wrong"]:
            continue
        when = datetime.fromtimestamp(created_at, ZoneInfo(TIMEZONE))
        entry = {
            "board": board_name,
            "card_id": card_id,
            "card_title": card_title,
            "comment_id": comment_id,
            "author": author,
            "created_at": _iso(when),
            "severity": top,
            "multiple_verdict_lines": len(parsed["verdicts"]) > 1,
            "spec_wrong": parsed["spec_wrong"],
            "missed_requirement": parsed["missed_requirement"],
            "shipped_instead": parsed["shipped_instead"],
            "evidence": parsed["evidence"],
            "pipeline_step": parsed["pipeline_step"],
        }
        (failures if top in RETRO_SEVERITIES else spec_wrong_flags).append(entry)
    return failures, spec_wrong_flags, drills, malformed


def collect(boards_root: Path, *, since: datetime, until: datetime,
            root_db: Path | None = None) -> dict:
    """Return the retro payload for [since, until) across every board.

    `root_db` is the root board database kept outside the boards folders
    (~/.hermes/kanban.db — the SQLite file the default `root` board uses);
    when the file exists it is scanned as board `root`, when absent it is
    skipped silently (its absence is normal on any install without one).
    """
    # Boundaries are compared as POSIX timestamps, never as aware datetimes:
    # this fleet's interpreters (Debian 13 python3.13 and the repo venv 3.14,
    # tzdata 2026f) give inconsistent aware-datetime arithmetic across DST
    # weeks (wiki: python-datetime-anomaly-on-hermes-box.md). Integer epoch
    # comparison sidesteps the whole class.
    since_s, until_s = since.timestamp(), until.timestamp()
    failures: list[dict] = []
    spec_wrong_flags: list[dict] = []
    drills = 0
    scanned = 0
    malformed_total = 0
    errors: list[dict] = []
    stubs: list[dict] = []
    db_targets: list[tuple[str, Path]] = []
    for db_path in sorted(boards_root.glob("*/kanban.db")):
        board_dir = db_path.parent
        if board_dir.name.startswith("_"):
            continue
        db_targets.append((board_dir.name, db_path))
    if root_db is not None and root_db.is_file():
        if root_db.resolve() not in {p.resolve() for _, p in db_targets}:
            db_targets.append(("root", root_db))
    for board_name, db_path in db_targets:
        scanned += 1
        try:
            board_failures, board_flags, board_drills, board_malformed = _scan_board(
                board_name, db_path, since_s, until_s)
        except _ZeroTableDatabase:
            # Legacy zero-table stub: benign forever, so a diagnostic only.
            # It must never reach `errors` — that field pages Evan via the
            # PM prompt's degraded rule, and a benign weekly page is worse
            # than no page (review round 1, card t_0f322c6f).
            stubs.append({"board": board_name, "path": str(db_path)})
            continue
        except sqlite3.Error as exc:
            errors.append({"board": board_name, "path": str(db_path), "error": str(exc)})
            continue
        failures.extend(board_failures)
        spec_wrong_flags.extend(board_flags)
        drills += board_drills
        malformed_total += board_malformed
    sort_key = lambda e: (e["board"], e["comment_id"])
    failures.sort(key=sort_key)
    spec_wrong_flags.sort(key=sort_key)
    return {
        "schema_version": SCHEMA_VERSION,
        "window": {
            "since": _iso(since),
            "until": _iso(until),
            "timezone": TIMEZONE,
        },
        "boards_scanned": scanned,
        "failures": failures,
        "spec_wrong_flags": spec_wrong_flags,
        "drills_skipped": drills,
        "malformed_comments": malformed_total,
        "stubs": stubs,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spec_retro_collect",
        description="Collect the week's major-or-worse PM spec-check failures "
                    "as one JSON document for the Monday retro.",
    )
    parser.add_argument("--boards-root", default=str(Path.home() / ".hermes" / "kanban" / "boards"),
                        help="folder holding one subfolder per kanban board (default: ~/.hermes/kanban/boards)")
    parser.add_argument("--root-db", default=str(Path.home() / ".hermes" / "kanban.db"),
                        help="root board database kept outside the boards folders, "
                             "scanned as board 'root' when present "
                             "(default: ~/.hermes/kanban.db)")
    parser.add_argument("--since", help="window start, ISO datetime; naive = Eastern time")
    parser.add_argument("--until", help="window end (exclusive), ISO datetime; naive = Eastern time")
    parser.add_argument("--now", help="fix 'now' for the default window (testing)")
    args = parser.parse_args(argv)

    if bool(args.since) != bool(args.until):
        print("--since and --until must be given together", file=sys.stderr)
        return 2
    if args.since:
        since, until = _parse_eastern(args.since), _parse_eastern(args.until)
    else:
        now = _parse_eastern(args.now) if args.now else datetime.now(ZoneInfo(TIMEZONE))
        since, until = default_window(now)

    root = Path(args.boards_root).expanduser()
    if not root.is_dir():
        print(f"boards root not found: {root}", file=sys.stderr)
        return 2
    payload = collect(root, since=since, until=until,
                      root_db=Path(args.root_db).expanduser())
    if payload["boards_scanned"] == 0:
        print(f"no board database files found under: {root}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
