#!/usr/bin/env python3
"""Select the Woodpecker fast-gate test lane from measured per-file durations.

The house fast gate (`.woodpecker/gate.yaml`, elight/llmbox ADR-222) has a
10-minute budget and the clone alone is ~6.5 min, so the test step gets
roughly two minutes. The full suite is hours of work at that agent size, so
the fast lane is a MEASURED SUBSET, never a slice: `--slice` splits the whole
suite by time and each slice still carries the suite's slow tail.

Selection reads the durations `scripts/run_tests.sh` itself records in
`test_durations.json` — only first-attempt green passes are written there,
so a file enters the lane only after it has been observed healthy (and
fast) in the gate's own container shape. Files that fail or flake in a
fresh python:3.14-bookworm container are not lane material; they belong to
the nightly full-suite lane (`.woodpecker/tests-nightly.yaml`).

Cost model, calibrated 2026-11-29 on llmbox (python:3.14-bookworm,
--cpus=12, -j 10): wall = sum(durations) / jobs * 1.44 (contention factor),
runner start-up (import check, compileall when the `.testenv-ready` marker
is absent) ~10-20 s. The default budget of 520 worker-seconds predicts
~75 s of wall time.

Usage:
    python scripts/ci/fast_lane_select.py test_durations.json ...       # show
    python scripts/ci/fast_lane_select.py --update test_durations.json  # rewrite

Regenerate after refactors that move or retime many test files; the lane
then re-earns its budget from fresh measurements.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[2]
MANIFEST = REPO / "scripts" / "ci" / "fast_lane_tests.txt"
SNAPSHOT = REPO / "scripts" / "ci" / "fast_lane_durations.json"

DEFAULT_BUDGET_S = 520.0
DEFAULT_MAX_FILE_S = 10.0


def select(durations: dict[str, float], budget_s: float, max_file_s: float) -> dict[str, float]:
    """Fastest-first greedy over files at most *max_file_s* slow, up to *budget_s*.

    Ascending by duration then name, so the selection is deterministic and a
    regrow of the lane from a bigger measurement never evicts a file that was
    already affordable. Only repo-relative ``tests/**.py`` entries are
    admitted: tests that run pytest inside pytest (the runner's own meta
    tests) write their temp dirs' paths into ``test_durations.json``, and
    those are lane poison, not lane material.
    """
    runnable = {f: t for f, t in durations.items()
                if 0.0 < t <= max_file_s
                and not f.startswith(("/", "\\")) and ":" not in f[:2]
                and PurePosixPath(f).as_posix().startswith("tests/") and f.endswith(".py")}
    chosen: dict[str, float] = {}
    total = 0.0
    for path, dur in sorted(runnable.items(), key=lambda kv: (kv[1], kv[0])):
        if total + dur > budget_s:
            continue
        chosen[path] = dur
        total += dur
    return chosen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("durations", nargs="+", type=Path,
                        help="test_durations.json files from calibration runs (merged)")
    parser.add_argument("--budget-s", type=float, default=DEFAULT_BUDGET_S)
    parser.add_argument("--max-file-s", type=float, default=DEFAULT_MAX_FILE_S)
    parser.add_argument("--update", action="store_true",
                        help=f"rewrite {MANIFEST.relative_to(REPO)} and {SNAPSHOT.relative_to(REPO)}")
    args = parser.parse_args(argv)

    durations: dict[str, float] = {}
    for path in args.durations:
        for file, dur in json.loads(path.read_text(encoding="utf-8-sig")).items():
            # Worst observed duration wins: merge order must not launder a
            # cold-clone measurement into an earlier warm one. The gate
            # always runs on a fresh clone, so the pessimistic figure is the
            # honest budget input.
            if isinstance(dur, (int, float)) and dur > durations.get(file, 0.0):
                durations[file] = float(dur)
    lane = select(durations, args.budget_s, args.max_file_s)
    total = sum(lane.values())
    print(f"{len(lane)} files, {total:.0f} worker-s, "
          f"~{total / 10 * 1.44:.0f} s wall at -j 10 (12-cpu fast agent)")
    if not args.update:
        return 0
    MANIFEST.write_text("".join(f"{f}\n" for f in sorted(lane)), encoding="utf-8")
    SNAPSHOT.write_text(json.dumps(dict(sorted(lane.items())), indent=1, sort_keys=True) + "\n",
                        encoding="utf-8")
    print(f"wrote {MANIFEST.relative_to(REPO)} and {SNAPSHOT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
