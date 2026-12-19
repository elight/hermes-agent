"""Unit tests: matcher, tombstones/gate, snapshot assertion."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from forget_sweep.matcher import TermMatcher
from forget_sweep.snapshots import SnapshotSide, assert_snapshot_horizon
from forget_sweep.tombstones import TombstoneList, promotion_verdict

# --------------------------------------------------------------- matcher


def test_matcher_case_insensitive_substring():
    m = TermMatcher(("Aurora",))
    assert m.matches("we use aurora for deploys")
    assert m.matches("AURORA-X cluster")  # substring: hyphenated compound still caught
    assert not m.matches("auran something")


def test_matcher_phrase_and_multi_term():
    m = TermMatcher(("secret project", "aurora"))
    assert m.matched_terms("Secret Project and Aurora and secret project") == [
        "secret project",
        "aurora",
    ]
    assert not m.matches("a secret kept quietly")  # phrase must be whole


def test_matcher_rejects_empty():
    with pytest.raises(ValueError):
        TermMatcher(("", "  "))


# -------------------------------------------------------------- tombstones


def test_tombstone_append_load_render(tmp_path: Path):
    stones = TombstoneList(tmp_path / "forget")
    stones.append("Aurora", aliases=("project dawn",), note="right to forget")
    loaded = stones.load()
    assert loaded[0].topic == "Aurora"
    assert loaded[0].aliases == ("project dawn",)
    md = (tmp_path / "forget" / "tombstones.md").read_text()
    assert "Aurora" in md and "project dawn" in md
    stones.append("Aurora")  # idempotent: no duplicate line
    assert len(stones.load()) == 1


def test_promotion_gate_denies_topic_and_alias(tmp_path: Path):
    stones = TombstoneList(tmp_path / "forget")
    stones.append("Aurora", aliases=("dawn",))
    (tmp_path / "clip.md").write_text("Notes about the AURORA rollout\n")
    v = promotion_verdict(stones, candidate_path=tmp_path / "clip.md")
    assert not v.allowed and "Aurora" in v.matched
    # alias in filename also denies
    (tmp_path / "dawn-plans.md").write_text("unrelated body\n")
    assert not promotion_verdict(
        stones, candidate_path=tmp_path / "dawn-plans.md"
    ).allowed
    # clean candidate passes
    (tmp_path / "groceries.md").write_text("milk\n")
    assert promotion_verdict(stones, candidate_path=tmp_path / "groceries.md").allowed


def test_promotion_gate_fail_closed_on_unreadable(tmp_path: Path):
    stones = TombstoneList(tmp_path / "forget")
    stones.append("Aurora")
    v = promotion_verdict(stones, candidate_path=tmp_path / "does-not-exist.md")
    assert not v.allowed and "unreadable" in v.reason


def test_corrupt_tombstone_line_blinds_nothing(tmp_path: Path):
    d = tmp_path / "forget"
    d.mkdir(parents=True)
    (d / "tombstones.jsonl").write_text('{"topic": "x", broken\n')
    with pytest.raises(ValueError):
        TombstoneList(d).load()  # fail closed: gate refuses to run on corrupt truth


# ------------------------------------------------------------- snapshots


NOW = 1_700_000_000.0


def _fake_zfs(overrides: dict | None = None):
    cfg = {
        "prop:Media2/marisa": "14",
        "prop:Media2/gozer-replica": "14",
        "list:Media2/marisa": "Media2/marisa@nightly-1 1699900000\nMedia2/marisa@nightly-2 1699800000\n",
        "list:Media2/gozer-replica": "Media2/gozer-replica@repl-1 1699900000\n",
    }
    cfg.update(overrides or {})

    def run(argv):
        if argv[1] == "get":
            key = f"prop:{argv[-1]}"
            if key not in cfg:
                return 1, "", "dataset not found"
            return 0, cfg[key], ""
        key = f"list:{argv[-1]}"
        if key not in cfg:
            return 1, "", "nothing to list"
        return 0, cfg[key], ""

    return run


def _sides():
    return [
        SnapshotSide("primary", "Media2/marisa", "org.elight:forget-horizon-days"),
        SnapshotSide(
            "replica", "Media2/gozer-replica", "org.elight:forget-horizon-days"
        ),
    ]


def test_snapshot_assertion_passes_within_14_days():
    out = assert_snapshot_horizon(_sides(), max_age_days=14.0, now=NOW, run=_fake_zfs())
    assert out["ok"] is True
    ages = [s["oldest_snapshot_age_days"] for s in out["sides"]]
    assert all(a <= 14 for a in ages) and max(ages) == pytest.approx(
        (NOW - 1699800000) / 86400, abs=0.01
    )


def test_snapshot_assertion_fails_on_replica_lag():
    # replica keeps its OWN retention: one 20-day-old snapshot there must fail the pair
    run = _fake_zfs(
        {"list:Media2/gozer-replica": "Media2/gozer-replica@old 1698100000\n"}
    )
    out = assert_snapshot_horizon(_sides(), max_age_days=14.0, now=NOW, run=run)
    assert out["ok"] is False
    bad = [s for s in out["sides"] if not s["ok"]]
    assert len(bad) == 1 and bad[0]["side"] == "replica"


def test_snapshot_assertion_fails_on_horizon_property_and_missing_side():
    out = assert_snapshot_horizon(
        _sides(),
        max_age_days=14.0,
        now=NOW,
        run=_fake_zfs({"prop:Media2/marisa": "30"}),
    )
    assert out["ok"] is False and "exceeds" in out["sides"][0]["reason"]
    out = assert_snapshot_horizon(
        _sides(),
        max_age_days=14.0,
        now=NOW,
        run=_fake_zfs({"prop:Media2/gozer-replica": "x"}),
    )
    # non-numeric property -> that side fails
    assert out["ok"] is False
