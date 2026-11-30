#!/usr/bin/env python3
"""Write the fast gate's test list: the committed lane plus this change's own tests.

The committed lane (``scripts/ci/fast_lane_tests.txt``) is a fixed list, so a
PR that ADDS a test file — or edits one of the ~465 files outside the lane —
would otherwise pass the merge gate green with zero coverage of its own
tests. The nightly full-suite lane closes that gap only after its
server-side legs land (cron, repo timeout, role:slow agent), so until then
the gate runs the changed tests itself, additively:

* the changed list is ``git diff --name-only <merge-base>...HEAD`` filtered
  to repo-relative ``tests/**.py`` that exist at HEAD (deleted files are
  nothing to run); the gate's ``clone`` step (depth 0, no partial filter)
  is what makes a merge-base findable at all — see .woodpecker/gate.yaml;
* lane and additions are written as ONE deduped ``--files-from`` file, and
  the two lists are printed SEPARATELY in the step output, so a reader can
  always see what the budgeted lane was versus what rode along for free;
* only the additions are exempt from the 520 worker-s lane budget — a PR
  touching slow test files legitimately costs more wall. The lane portion
  is still checked against the committed durations snapshot here, so a real
  lane overspend fails this step and cannot hide behind the exemption;
* additions beyond ``--max-changed`` (default 20) fall back to lane-only
  with a printed note, so one enormous test-touching PR cannot turn the
  fast gate into a nightly in disguise.

If the git plumbing cannot derive a list (no origin/main to compare
against, git unavailable), this is NOT a red gate: the fast lane still
runs — today's coverage, degraded from the intended extra — and the step
output says so with a WARNING. The lane budget failure above is the only
non-zero exit.

Usage (from the repo root, as the gate step does):
    python -m scripts.ci.changed_tests_select --out .gate_test_files.txt
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[2]
# Direct `python scripts/ci/changed_tests_select.py` runs put scripts/ci —
# not the repo root — on sys.path; make the `scripts.ci` package importable
# either way so the budget constant below has one source of truth.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

_GIT_TIMEOUT_S = 120
_FETCH_TIMEOUT_S = 180


def read_manifest(path: Path) -> list[str]:
    """One path per line; blank lines ignored (same rule as --files-from)."""
    return [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip()]


def select_changed(diff_paths: Iterable[str], exists: Callable[[str], bool]) -> list[str]:
    """Admit changed paths that are runnable repo-relative test files.

    ``git diff --name-only`` lists deletions too; ``exists`` (a file check at
    HEAD) drops them. The path-shape guards mirror the lane selector's:
    absolute paths, drive letters and anything outside ``tests/**.py`` are
    not runnable test files, whatever the diff says.
    """
    admitted = set()
    for raw in diff_paths:
        path = raw.strip().replace("\\", "/")
        if (not path
                or path.startswith(("/", "\\")) or ":" in path[:2]
                or ".." in PurePosixPath(path).parts):
            continue
        if not path.startswith("tests/") or not path.endswith(".py"):
            continue
        if path not in admitted and exists(path):
            admitted.add(path)
    return sorted(admitted)


def _git(repo: Path, *args: str, timeout: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                              check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def changed_test_paths(repo: Path, base_ref: str) -> list[str] | None:
    """Changed test files from the merge-base with *base_ref* to HEAD, or None.

    None means the plumbing failed (unreachable base, no common ancestor,
    git missing): the caller must degrade to lane-only loudly, not red.
    The fetch is best effort — a full gate clone already carries main, and
    a flaky fetch must not lose coverage the local refs could provide.
    """
    if "/" in base_ref and not base_ref.startswith("refs/"):
        remote, branch = base_ref.split("/", 1)
        _git(repo, "fetch", "--no-tags", remote, branch, timeout=_FETCH_TIMEOUT_S)
    merged = _git(repo, "merge-base", base_ref, "HEAD")
    if merged is None or merged.returncode != 0 or not merged.stdout.strip():
        return None
    merge_base = merged.stdout.strip()
    # Three-dot against the merge-base is the base...HEAD diff the card
    # pinned; core.quotepath=off keeps non-ASCII paths raw, not octal-quoted.
    diff = _git(repo, "-c", "core.quotepath=off", "diff", "--name-only",
                f"{merge_base}...HEAD")
    if diff is None or diff.returncode != 0:
        return None
    return select_changed(diff.stdout.splitlines(), lambda p: (repo / p).is_file())


def pick_additions(lane: list[str], changed: list[str],
                   max_changed: int) -> tuple[list[str], int, str | None]:
    """Changed files beyond the lane, capped. Returns (taken, beyond, note).

    The cap counts ADDITIONS (files the lane would not have run anyway):
    lane overlap is free. Over the cap, fall back to lane-only with a note —
    an enormous test-touching PR must not turn the fast gate into a nightly
    in disguise; the nightly full suite covers it. ``beyond`` is the honest
    pre-cap count, so the step output never contradicts the fallback note.
    """
    lane_set = set(lane)
    beyond = [p for p in changed if p not in lane_set]
    if len(beyond) > max_changed:
        return [], len(beyond), (f"{len(beyond)} changed test files exceed the "
                                 f"cap of {max_changed}; running the lane only "
                                 "— this PR's changed tests go untested by "
                                 "the fast gate (nightly covers).")
    return beyond, len(beyond), None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lane", type=Path,
                        default=REPO / "scripts" / "ci" / "fast_lane_tests.txt")
    parser.add_argument("--snapshot", type=Path,
                        default=REPO / "scripts" / "ci" / "fast_lane_durations.json")
    parser.add_argument("--out", type=Path, required=True,
                        help="write the deduped combined --files-from list here")
    parser.add_argument("--base-ref", default="origin/main",
                        help="what to take the merge-base with (the gate's main)")
    parser.add_argument("--max-changed", type=int, default=20,
                        help="cap on changed-test additions; more falls back to lane-only")
    parser.add_argument("--repo", type=Path, default=REPO)
    args = parser.parse_args(argv)

    # One source of truth for the lane budget (the guard test pins the same).
    from scripts.ci.fast_lane_select import DEFAULT_BUDGET_S

    lane = read_manifest(args.lane)

    # The lane keeps its own budget accounting, checked HERE with only lane
    # files, so the changed-test exemption can never mask a real lane
    # overspend. (The committed-snapshot guard in tests/scripts/
    # test_ci_fast_lane_manifest.py is the static twin of this check.)
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
    unmeasured = [f for f in lane if f not in snapshot]
    lane_total = sum(snapshot[f] for f in lane if f in snapshot)
    print(f"lane ({args.lane.name}): {len(lane)} files, "
          f"{lane_total:.1f} worker-s, budget {DEFAULT_BUDGET_S:.0f} s")
    for path in lane:
        print(f"  lane  {path}")
    if unmeasured:
        print(f"ERROR: lane entries without a recorded duration: {unmeasured} "
              "— regenerate with scripts/ci/fast_lane_select.py --update")
        return 1
    if lane_total > DEFAULT_BUDGET_S:
        print(f"ERROR: lane budgets {lane_total:.0f} worker-s, over the "
              f"{DEFAULT_BUDGET_S:.0f} s allowance — this is a real lane "
              "overspend, not changed-test additions")
        return 1

    additions: list[str] = []
    changed = changed_test_paths(args.repo, args.base_ref)
    if changed is None:
        print(f"WARNING: could not derive changed tests against {args.base_ref} "
              "(no merge-base or git failure); running the lane only — "
              "this PR's own test changes are NOT covered by this step.")
    else:
        additions, beyond, note = pick_additions(lane, changed, args.max_changed)
        print(f"changed tests vs {args.base_ref}: {len(changed)} changed, "
              f"{beyond} beyond the lane")
        for path in additions:
            print(f"  +add  {path}")
        if note:
            print(f"NOTE: {note}")

    combined = sorted(set(lane) | set(additions))
    args.out.write_text("".join(f"{p}\n" for p in combined), encoding="utf-8")
    print(f"wrote {args.out}: {len(lane)} lane + {len(additions)} changed "
          f"= {len(combined)} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
