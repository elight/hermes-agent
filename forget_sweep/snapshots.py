"""Assertion 5 — the snapshot horizon (NOT a store; you cannot plant a fact in a snapshot).

The disclosure promises: delete is instant on her box, gone from every snapshot and
the gozer replica within 14 days. This module machine-checks that promise from both
sides and feeds the proof output the numbers the disclosure quotes:

  * the dataset's horizon PROPERTY (retention config) <= max_age_days, and
  * every EXISTING snapshot's age <= max_age_days,
  * on BOTH the primary dataset and the replica target — the replica keeps its own
    retention and can lag the source's horizon (Levi round-4 #4).

``zfs`` is injected so the logic is unit-testable with canned table output; on her
box the sweep shells out for real. Unreadable side = assertion FAILS with a reason;
an unproven horizon is never a passing one.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Callable

DAY = 86400.0

RunZfs = Callable[[list[str]], tuple[int, str, str]]


def _default_run_zfs(argv: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    return proc.returncode, proc.stdout, proc.stderr


@dataclass
class SnapshotSide:
    side: str  # "primary" | "replica"
    dataset: str  # e.g. Media2/marisa
    horizon_property: (
        str  # e.g. org.elight:snapshot-horizon-days (TrueNAS user property)
    )


def _check_side(
    side: SnapshotSide, max_age_days: float, now: float, run: RunZfs
) -> dict:
    out: dict = {"side": side.side, "dataset": side.dataset, "ok": False}
    rc, prop, err = run(
        ["zfs", "get", "-H", "-o", "value", side.horizon_property, side.dataset]
    )
    if rc != 0:
        out["reason"] = (
            f"horizon property unreadable: {err.strip() or 'zfs get failed'}"
        )
        return out
    try:
        horizon = float(prop.strip())
    except ValueError:
        out["reason"] = f"horizon property not numeric: {prop.strip()!r}"
        return out
    out["horizon_property"] = horizon

    rc, listing, err = run(
        [
            "zfs",
            "list",
            "-t",
            "snapshot",
            "-H",
            "-o",
            "name,creation@%s",
            "-d",
            "1",
            side.dataset,
        ]
    )
    if rc != 0:
        out["reason"] = f"zfs list failed: {err.strip()}"
        return out
    ages: list[float] = []
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            created = float(parts[-1])
        except ValueError:
            out.setdefault("bad_lines", []).append(line)
            continue
        ages.append((now - created) / DAY)
    out["snapshot_count"] = len(ages)
    out["oldest_snapshot_age_days"] = round(max(ages), 3) if ages else 0.0
    worst = max([horizon] + ages, default=0.0)
    out["ok"] = worst <= max_age_days
    if not out["ok"]:
        out["reason"] = (
            f"worst age {worst:.1f}d exceeds {max_age_days}d "
            f"(horizon prop {horizon}, oldest snapshot {out['oldest_snapshot_age_days']}d)"
        )
    return out


def assert_snapshot_horizon(
    sides: list[SnapshotSide],
    *,
    max_age_days: float = 14.0,
    now: float | None = None,
    run: RunZfs = _default_run_zfs,
) -> dict:
    now = time.time() if now is None else now
    checked = [_check_side(s, max_age_days, now, run) for s in sides]
    return {
        "ok": bool(checked) and all(c["ok"] for c in checked),
        "max_age_days": max_age_days,
        "sides": checked,
    }
