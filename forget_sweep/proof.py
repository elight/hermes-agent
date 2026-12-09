"""The per-store proof table, and the raw-byte absence gate.

SQL-level absence is not deletion: SQLite keeps freed pages until VACUUM, WAL files
hold frames after commit, Postgres leaves dead tuples until VACUUM FULL and WAL
segments until a checkpoint prunes them. A store may only claim ``gone`` when BOTH
gates pass: the SQL/SELECT-level check finds no match, AND a byte walk of the store's
files (databases, -wal/-shm, pg_wal included) finds no match. Anything else is
reported as ``unverified`` or ``failed`` with the reason — the sweep's contract is to
name what it could not verify, never to imply a cleaner world than it proved.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

STATUS_GONE = "gone"  # both gates passed
STATUS_UNVERIFIED = (
    "unverified"  # deleted, but a gate could not run (e.g. file unreadable)
)
STATUS_FAILED = "failed"  # deletion or a gate failed outright
STATUS_SKIPPED = "skipped"  # store not configured for this box


@dataclass
class StoreResult:
    store: str
    status: str = STATUS_UNVERIFIED
    deleted: dict[str, int] = field(default_factory=dict)  # scope -> count
    sql_absence: bool = False
    byte_absence: bool | None = None  # None = gate not run
    unverified: list[str] = field(default_factory=list)  # things we could not check
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.notes.append(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "status": self.status,
            "deleted": self.deleted,
            "sql_absence": self.sql_absence,
            "byte_absence": self.byte_absence,
            "unverified": self.unverified,
            "failures": self.failures,
            "notes": self.notes,
        }


@dataclass
class ProofReport:
    """Stores + the separate snapshot assertion, rendered for humans and cron logs.

    Skip policy (review round 1): an unproven store is NOT a passing store. A skipped
    store or an unconfigured snapshot assertion FAILS the overall result unless the
    operator explicitly acknowledges the gap with --allow-skip, which is echoed loudly
    in the table and the JSON. "ALL GATES PASSED" is only printed for gates that
    actually ran and passed — the false-negative bias the card demands cuts both ways.
    """

    topic: str
    results: list[StoreResult] = field(default_factory=list)
    snapshot_assertion: dict[str, Any] | None = None
    allow_skip: bool = False

    def add(self, result: StoreResult) -> StoreResult:
        self.results.append(result)
        return result

    @property
    def skipped_surfaces(self) -> list[str]:
        """Everything the run did not actually prove on this box."""
        out = [r.store for r in self.results if r.status == STATUS_SKIPPED]
        if self.snapshot_assertion is None:
            out.append("snapshot-assertion")
        return out

    @property
    def blockers(self) -> list[str]:
        """Every reason the overall result is not CLEAN, in row order."""
        out: list[str] = []
        for r in self.results:
            if r.status == STATUS_SKIPPED:
                if not self.allow_skip:
                    out.append(
                        f"{r.store}: skipped/unconfigured — an unproven store is not "
                        f"a passing store (acknowledge with --allow-skip)"
                    )
            elif r.status != STATUS_GONE:
                out.append(f"{r.store}: {r.status}")
        if self.snapshot_assertion is None:
            if not self.allow_skip:
                out.append(
                    "snapshot-assertion: not configured — the 14-day horizon was "
                    "never checked (acknowledge with --allow-skip)"
                )
        elif self.snapshot_assertion.get("ok") is not True:
            out.append("snapshot-assertion: FAIL")
        return out

    @property
    def ok(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "ok": self.ok,
            "allow_skip": self.allow_skip,
            "skipped": self.skipped_surfaces,
            "blockers": self.blockers,
            "stores": [r.to_dict() for r in self.results],
            "snapshot_assertion": self.snapshot_assertion,
        }

    def render(self) -> str:
        lines = [f"FORGET-X PROOF — topic: {self.topic!r}", ""]
        header = (
            f"{'#':>2}  {'STORE':<26} {'STATUS':<11} {'SQL':<4} {'BYTES':<6} DELETED"
        )
        lines += [header, "-" * len(header)]
        for i, r in enumerate(self.results, 1):
            deleted = ", ".join(f"{k}={v}" for k, v in r.deleted.items()) or "-"
            bytes_cell = {True: "clean", False: "HIT", None: "not-run"}[r.byte_absence]
            sql_cell = (
                "n/a"
                if r.status == STATUS_SKIPPED
                else ("ok" if r.sql_absence else "HIT")
            )
            lines.append(
                f"{i:>2}  {r.store:<26} {r.status:<11} {sql_cell:<4} "
                f"{bytes_cell:<6} {deleted}"
            )
            for bucket, label in ((r.failures, "FAILED"), (r.unverified, "unverified")):
                for msg in bucket:
                    lines.append(f"      - {label}: {msg}")
            for msg in r.notes:
                lines.append(f"      . {msg}")
        lines.append("")
        if self.snapshot_assertion is not None:
            s = self.snapshot_assertion
            lines.append(
                f"SNAPSHOT ASSERTION (separate, not a store): {'PASS' if s.get('ok') else 'FAIL'}"
            )
            for side in s.get("sides", []):
                lines.append(
                    f"  side={side['side']} dataset={side['dataset']} "
                    f"horizon_prop={side.get('horizon_property')} "
                    f"oldest_snapshot_age_days={side.get('oldest_snapshot_age_days')} "
                    f"snapshots={side.get('snapshot_count')} "
                    + ("" if side.get("ok") else f"-> {side.get('reason', 'failed')}")
                )
        else:
            lines.append("SNAPSHOT ASSERTION: not configured — nothing was proven")
        skipped = self.skipped_surfaces
        if skipped:
            lines.append("")
            if self.allow_skip:
                lines.append(
                    "SKIPS ACKNOWLEDGED (--allow-skip): "
                    + ", ".join(skipped)
                    + " — these surfaces were NOT proven on this box"
                )
            else:
                lines.append("SKIPPED (fails the result): " + ", ".join(skipped))
        lines.append("")
        if self.ok:
            if skipped:
                lines.append(
                    "RESULT: ALL GATES PASSED — with acknowledged skips "
                    "(see SKIPS ACKNOWLEDGED above)"
                )
            else:
                lines.append("RESULT: ALL GATES PASSED")
        else:
            head = self.blockers[0]
            more = (
                f" (+{len(self.blockers) - 1} more)" if len(self.blockers) > 1 else ""
            )
            lines.append(f"RESULT: NOT CLEAN — {head}{more}")
        return "\n".join(lines)

    def write(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")


def byte_grep(
    paths: Iterable[Path],
    needle: str,
    *,
    case_insensitive: bool = True,
    chunk: int = 1 << 20,
    overlap: int = 512,
) -> list[str]:
    """Walk raw bytes of *paths*; return ['<path>@<offset>', ...] for every hit.

    Missing/unreadable paths are NOT hits and NOT silently dropped — the caller gets
    them by calling :func:`missing_paths` on the same list. Streaming read with an
    overlap window so a needle spanning chunk borders is still found.
    """
    hits: list[str] = []
    hay = needle.encode("utf-8", "surrogatepass")
    hay_l = hay.lower()
    if not hay:
        return hits
    for path in paths:
        try:
            with open(path, "rb") as fh:
                base = 0
                tail = b""
                while True:
                    block = fh.read(chunk)
                    if not block:
                        break
                    buf = tail + block
                    scan = buf.lower() if case_insensitive else buf
                    target = hay_l if case_insensitive else hay
                    start = 0
                    while True:
                        idx = scan.find(target, start)
                        if idx < 0:
                            break
                        hits.append(f"{path}@{base + idx}")
                        start = idx + 1
                    kept = min(len(buf), overlap)
                    base += len(buf) - kept
                    tail = buf[-kept:] if kept else b""
        except OSError:
            continue  # reported via missing_paths, not as a hit
    return hits


def unreadable_paths(paths: Iterable[Path]) -> list[str]:
    out: list[str] = []
    for p in paths:
        try:
            with open(p, "rb"):
                pass
        except OSError:
            out.append(str(p))
    return out


def sql_absence_check(fetch_rows, needles: Sequence[str]) -> tuple[bool, list[str]]:
    """Run *fetch_rows*() -> iterable of text rows; True when no row contains a needle.

    fetch_rows raising means the gate could not run — caller reports unverified.
    """
    problems: list[str] = []
    lowered = [n.lower() for n in needles]
    for row in fetch_rows():
        text = str(row).lower()
        for needle, low in zip(needles, lowered):
            if low in text:
                problems.append(needle)
    return (not problems), sorted(set(problems))
