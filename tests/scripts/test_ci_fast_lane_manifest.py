"""The Woodpecker fast-gate test lane: a runnable manifest inside a measured budget.

The lane is a committed list (`scripts/ci/fast_lane_tests.txt`) because the
10-minute gate only fits two minutes of tests; `scripts/ci/fast_lane_select.py`
regenerates it from measured durations. These guards catch the ways a
committed list silently rots: a test file renamed or deleted under it, an
entry duplicated, or a regeneration that quietly overspent the budget.
"""
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "scripts" / "ci" / "fast_lane_tests.txt"
SNAPSHOT = REPO_ROOT / "scripts" / "ci" / "fast_lane_durations.json"

# Worker-seconds of measured green duration. The lane runs -j 10 on a 12-cpu
# agent with a ~1.44 contention factor, so this budget predicts ~75 s wall.
# Raising it is a gate-budget decision (see .woodpecker/gate.yaml), not a
# convenience: raise it here only together with the calibration note there.
LANE_BUDGET_S = 520.0


def _manifest_lines() -> list[str]:
    return MANIFEST.read_text(encoding="utf-8-sig").splitlines()


def _snapshot() -> dict[str, float]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8-sig"))


def test_the_lane_is_nonempty_sorted_and_unique():
    lines = _manifest_lines()
    assert lines, "the fast lane manifest is empty"
    assert lines == sorted(lines), "manifest must stay sorted so lane diffs are readable"
    assert len(lines) == len(set(lines)), "manifest has duplicate entries"


def test_every_lane_entry_is_a_real_test_file():
    missing = [line for line in _manifest_lines()
               if not line.startswith("tests/") or not line.endswith(".py")]
    assert not missing, f"malformed manifest entries: {missing}"
    gone = [line for line in _manifest_lines() if not (REPO_ROOT / line).is_file()]
    assert not gone, (
        f"lane names files that no longer exist: {gone} — "
        "regenerate with scripts/ci/fast_lane_select.py --update"
    )


def test_the_snapshot_covers_the_manifest_and_fits_the_budget():
    snapshot = _snapshot()
    entries = _manifest_lines()
    unmeasured = [line for line in entries if line not in snapshot]
    assert not unmeasured, f"entries with no recorded calibration duration: {unmeasured}"
    assert set(snapshot) == set(entries), "manifest and duration snapshot disagree"
    total = sum(snapshot.values())
    assert total <= LANE_BUDGET_S, (
        f"lane budgets {total:.0f} worker-s, over the {LANE_BUDGET_S:.0f} s gate allowance"
    )
