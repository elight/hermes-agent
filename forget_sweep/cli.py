"""CLI: ``python -m forget_sweep sweep --topic "X"`` — the per-store proof sweep.

Layout is config-driven (JSON) so the same code runs on any box; sensible defaults
resolve against $HERMES_HOME. Exit codes: sweep 0 = all gates passed, 2 = not clean
(cron should alert on 2); curator-check 0 = promotion allowed, 1 = denied.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import (
    ProofReport,
    STATUS_GONE,
    STATUS_SKIPPED,
    STATUS_UNVERIFIED,
    StoreResult,
    byte_grep,
    unreadable_paths,
)
from forget_sweep.snapshots import SnapshotSide, assert_snapshot_horizon
from forget_sweep.store_files import sweep_files_store
from forget_sweep.store_lcmx import sweep_lcm_store
from forget_sweep.store_sessions import sweep_sessions_store
from forget_sweep.tombstones import TombstoneList, promotion_verdict


def _load_config(path: Path | None) -> dict:
    if path and Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return {}


def _home(cfg: dict) -> Path:
    return Path(
        cfg.get("hermes_home")
        or os.environ.get("HERMES_HOME")
        or Path.home() / ".hermes"
    ).expanduser()


def _run_sweep(args: argparse.Namespace) -> int:
    # Guard (born from an accident on 2026-11-29: a demo sweep with NO --config
    # silently resolved $HERMES_HOME and deleted real sessions from a live store).
    # A sweep is destructive by contract: it refuses to guess which box's stores
    # it means. Point --config at them explicitly, or say so loudly.
    if args.config is None and not args.allow_default_home:
        print(
            "ERROR: no --config given. A sweep deletes real data; it will not "
            "silently target $HERMES_HOME. Pass --config <file>, or "
            "--allow-default-home if you consciously mean this box's live stores.",
            file=sys.stderr,
        )
        return 2
    cfg = _load_config(args.config)
    home = _home(cfg)
    matcher = TermMatcher(tuple([args.topic, *args.alias]))
    report = ProofReport(topic=args.topic)
    report.allow_skip = args.allow_skip

    state_db = Path(cfg.get("session_db") or home / "state.db")
    sessions_dir = Path(cfg.get("sessions_dir") or home / "sessions")
    lcm_db = Path(cfg.get("lcm_db") or home / "lcm.db")
    tombstone_dir = Path(cfg.get("tombstone_dir") or home / "forget")

    # 1. session store
    res1 = sweep_sessions_store(
        state_db,
        matcher,
        sessions_dir=sessions_dir,
        use_repo_delete=not args.no_repo_delete,
        dry_run=args.dry_run,
    )
    _byte_gate(
        res1,
        [state_db, Path(str(state_db) + "-wal"), Path(str(state_db) + "-shm")],
        matcher,
        skipped=args.dry_run,
    )
    report.add(res1)

    # 2. lcm-X
    res2, lcm_files = sweep_lcm_store(
        lcm_db,
        matcher,
        payload_dir=Path(cfg["lcm_payload_dir"])
        if cfg.get("lcm_payload_dir")
        else home / "lcm-large-outputs",
        dry_run=args.dry_run,
    )
    _byte_gate(res2, lcm_files, matcher, skipped=args.dry_run)
    report.add(res2)

    # 3. hindsight (skipped unless configured — it is Postgres, not a fixed path)
    pg = cfg.get("hindsight")
    if pg:
        from forget_sweep.store_hindsight import (
            PgTarget,
            hindsight_pgdata_files,
            sweep_hindsight_store,
        )

        target = PgTarget(
            psql_bin=pg["psql_bin"],
            db=pg["db"],
            user=pg["user"],
            host=pg.get("host"),
            port=pg.get("port"),
            password_env=pg.get("password_env", "HINDSIGHT_FORGET_PGPASSWORD"),
            pgdata=pg.get("pgdata"),
            schema=pg.get("schema", "public"),
        )
        res3 = sweep_hindsight_store(target, matcher, dry_run=args.dry_run)
        if target.pgdata and not args.dry_run:
            files = hindsight_pgdata_files(Path(target.pgdata))
            _byte_gate(
                res3,
                files,
                matcher,
                skipped=False,
                label_note=f"{len(files)} PGDATA files",
            )
        elif not args.dry_run:
            res3.unverified.append("pgdata path not configured: raw-byte gate not run")
        report.add(res3)
    else:
        res3 = StoreResult(store="3.hindsight", status=STATUS_SKIPPED)
        res3.note("no 'hindsight' block in config — not configured for this box")
        report.add(res3)

    # 4. clips + tombstone, and 5. wiki pages — TWO numbered stores (Levi round-4
    # #1: clips and wiki are separate stores). The tombstone is written EXACTLY
    # ONCE per sweep, by the clips row. A store class absent from the config is
    # SKIPPED — which fails the overall result unless --allow-skip acknowledges
    # it — and is never silently reported as swept-and-gone.
    tombstones = TombstoneList(tombstone_dir)
    clips_dirs = [Path(p).expanduser() for p in (cfg.get("clips_dirs") or [])]
    wiki_dirs = [Path(p).expanduser() for p in (cfg.get("wiki_pages_dirs") or [])]
    extra_roots = [Path(p).expanduser() for p in (cfg.get("extra_roots") or [])]

    def _file_row(
        store: str,
        dirs: list[Path],
        *,
        configured: bool,
        tombstone_topic: bool,
        wiki_meta: Path | None = None,
    ) -> StoreResult:
        res = sweep_files_store(
            dirs,
            matcher,
            tombstones,
            topic=args.topic,
            aliases=tuple(args.alias),
            wiki_meta=wiki_meta,
            dry_run=args.dry_run,
            store=store,
            tombstone_topic=tombstone_topic,
            configured=configured,
        )
        if not args.dry_run and res.status == STATUS_GONE:
            res.byte_absence = (
                True  # deleted files are unlinked; remaining text verified clean
            )
        return res

    res4 = _file_row(
        "4.clips",
        clips_dirs + extra_roots,
        configured=bool(clips_dirs or extra_roots),
        tombstone_topic=True,
    )
    report.add(res4)
    res5 = _file_row(
        "5.wiki-pages",
        wiki_dirs,
        configured=bool(wiki_dirs),
        tombstone_topic=False,
        wiki_meta=Path(cfg["wiki_meta"]).expanduser() if cfg.get("wiki_meta") else None,
    )
    report.add(res5)
    # The tombstone is the future-guard: it must exist after any real sweep, even
    # on a box whose file stores aren't configured (curator may run later).
    if not args.dry_run and not any(
        r.deleted.get("tombstones.appended") for r in (res4, res5)
    ):
        stone = tombstones.append(
            args.topic,
            aliases=tuple(args.alias),
            note="forget-x sweep (stores skipped)",
        )
        res4.deleted["tombstones.appended"] = 1
        res4.notes.append(f"tombstone (file stores skipped): {stone.to_line()}")

    # Snapshot assertion (separate — not a store; you cannot plant a fact in a snapshot)
    snap = cfg.get("snapshots")
    if snap and snap.get("sides"):
        sides = [
            SnapshotSide(
                side=s["side"],
                dataset=s["dataset"],
                horizon_property=s["horizon_property"],
            )
            for s in snap["sides"]
        ]
        report.snapshot_assertion = assert_snapshot_horizon(
            sides, max_age_days=float(snap.get("max_age_days", 14.0))
        )
    else:
        report.snapshot_assertion = None

    print(report.render())
    if args.proof_out:
        report.write(Path(args.proof_out))
        print(f"proof json: {args.proof_out}")
    return 0 if report.ok else 2


def _byte_gate(
    result: StoreResult,
    files: list[Path],
    matcher: TermMatcher,
    *,
    skipped: bool,
    label_note: str = "",
) -> None:
    """Raw-byte absence gate over a store's files: SQL-clean + bytes-clean or not gone.

    Vacuity guard (t_38e5e21d): zero readable files proves NOTHING. A wrong pgdata
    path once printed BYTES=clean over "0 PGDATA files". Nothing-to-read reports as
    not-run + UNVERIFIED — mirroring store_files' "root missing (not swept)" policy —
    and never as a clean.
    """
    if skipped:
        return
    existing = [f for f in files if Path(f).exists()]
    scope = f" ({label_note})" if label_note else ""
    if not existing:
        result.unverified.append(f"raw-byte gate: no files to read{scope} (not swept)")
        result.notes.append(f"byte-gate scope: 0 files{scope}")
    else:
        unreadable = unreadable_paths(existing)
        hits = byte_grep(existing, matcher.terms[0])
        for extra in matcher.terms[1:]:
            hits.extend(byte_grep(existing, extra))
        # WAL/side files legitimately absent after checkpoint — missing is not unreadable.
        result.byte_absence = not hits and not unreadable
        if hits:
            result.unverified.append(f"raw-byte gate: {len(hits)} hit(s): {hits[:5]}")
        if unreadable:
            result.unverified.append(f"raw-byte gate: unreadable {unreadable}")
        if label_note:
            result.notes.append(f"byte-gate scope: {label_note}, {len(existing)} files")
    if result.status == STATUS_GONE and not result.byte_absence:
        result.status = STATUS_UNVERIFIED


def _run_curator_check(args: argparse.Namespace) -> int:
    cfg = _load_config(args.config)
    home = _home(cfg)
    stones = TombstoneList(Path(cfg.get("tombstone_dir") or home / "forget"))
    verdict = promotion_verdict(
        stones,
        candidate_path=Path(args.candidate) if args.candidate else None,
        candidate_text=args.text,
    )
    print(json.dumps(verdict.to_dict(), indent=2))
    return 0 if verdict.allowed else 1


def _run_snapshots(args: argparse.Namespace) -> int:
    cfg = _load_config(args.config)
    snap = cfg.get("snapshots") or {}
    if not snap.get("sides"):
        print("no snapshots.sides in config", file=sys.stderr)
        return 2
    sides = [
        SnapshotSide(
            side=s["side"], dataset=s["dataset"], horizon_property=s["horizon_property"]
        )
        for s in snap["sides"]
    ]
    out = assert_snapshot_horizon(
        sides, max_age_days=float(snap.get("max_age_days", 14.0))
    )
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="forget_sweep",
        description="forget X: five-store privacy sweep + proof table",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sweep = sub.add_parser(
        "sweep", help="delete a topic everywhere, print the proof table"
    )
    p_sweep.add_argument("--topic", required=True)
    p_sweep.add_argument(
        "--alias",
        action="append",
        default=[],
        help="extra term (also tombstoned); repeatable",
    )
    p_sweep.add_argument(
        "--config",
        type=Path,
        default=None,
        help="layout JSON; REQUIRED unless --allow-default-home is set",
    )
    p_sweep.add_argument(
        "--allow-default-home",
        action="store_true",
        help="consciously run against $HERMES_HOME stores (destructive!)",
    )
    p_sweep.add_argument(
        "--proof-out", type=Path, default=None, help="write proof JSON here"
    )
    p_sweep.add_argument("--dry-run", action="store_true")
    p_sweep.add_argument(
        "--allow-skip",
        action="store_true",
        help="acknowledge that stores/snapshot-assertion unconfigured on this box "
        "are acceptable; the proof table prints the acknowledgment loudly. Without "
        "it, any skipped surface FAILS the result (an unproven store is not a "
        "passing store).",
    )
    p_sweep.add_argument(
        "--no-repo-delete",
        action="store_true",
        help="test hook: raw SQL cascade instead of the repo session delete",
    )
    p_sweep.set_defaults(fn=_run_sweep)

    p_check = sub.add_parser(
        "curator-check", help="tombstone gate for a promotion candidate"
    )
    p_check.add_argument(
        "--candidate", help="path to the clip/page the curator wants to promote"
    )
    p_check.add_argument("--text", help="candidate text instead of a file")
    p_check.add_argument("--config", type=Path, default=None)
    p_check.set_defaults(fn=_run_curator_check)

    p_snap = sub.add_parser("snapshots", help="run only the snapshot horizon assertion")
    p_snap.add_argument("--config", type=Path, default=None)
    p_snap.set_defaults(fn=_run_snapshots)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
