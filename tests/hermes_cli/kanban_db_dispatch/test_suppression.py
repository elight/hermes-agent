"""Unit tests for ``describe_suppression`` and the per-board attribution.

Covers t_69607cbc: a dispatcher tick where the binding constraint is the
per-profile cap must say so (assignee + count + board), not print the
reasonless "check profile health" line. Also pins the older buckets
(respawn guard, rate limit, dispatch lock, memory pressure — t_b13a4839),
the nonspawnable lane, in-tick cap overrides by plugins, and the honest
cap-source lines for diagnostics/boot log.
"""

from hermes_cli.kanban_db_dispatch import DispatchResult
from hermes_cli.kanban_db_dispatch.suppression import (
    attribute_held,
    describe_suppression,
    dispatch_cap_summary,
    format_suppression_block,
    record_cap_override,
)


def _result(**kw):
    return DispatchResult(**kw)


# ── legacy buckets (t_b13a4839 behaviour must not regress) ──────────────

def test_legacy_respawn_guard_ids_and_counts():
    res = _result(board="island", respawn_guarded=[
        ("t_a", "blocker_auth"), ("t_b", "blocker_auth"), ("t_c", "recent_success"),
    ], rate_limited=[("t_d", 120)], skipped_locked=True,
        memory_pressure={"level": "warning", "available_mb": 512, "used_pct": 91.0, "min_available_mb": 2048})
    clause = describe_suppression([res])
    assert "blocker_auth=2[t_a,t_b]" in clause
    assert "recent_success=1[t_c]" in clause
    assert "rate_limited=1" in clause
    assert "skipped_locked=1" in clause
    assert "memory_pressure=" in clause
    # Board attribution rides when a board is known (host-wide counter).
    assert "respawn_guard_on=island" in clause


def test_empty_when_nothing_held_back():
    assert describe_suppression([_result(spawned=[("t_x", "alpha", "/tmp/ws")])]) == ""
    assert describe_suppression([None]) == ""
    assert format_suppression_block([_result()]) == ""


# ── t_69607cbc: per-profile cap, the blind spot ──────────────────────────

def test_capped_names_assignees_count_and_board():
    res = _result(board="island", skipped_per_profile_capped=[
        ("t_1", "ops", 1), ("t_2", "ops", 1), ("t_3", "code-monkey", 6),
    ])
    clause = describe_suppression([res])
    # Acceptance: the warning line on a cap-bound queue names assignee+count.
    assert "per_profile_capped=3" in clause
    assert "ops=2" in clause
    assert "code-monkey=1" in clause
    assert "on island" in clause


def test_capped_per_board_attribution_lines():
    island = _result(board="island", skipped_per_profile_capped=[
        ("t_1", "ops", 1), ("t_2", "ops", 1), ("t_3", "code-monkey", 6),
    ])
    gpud = _result(board="gpud", skipped_per_profile_capped=[("t_9", "ops", 1)])
    lines = attribute_held([island, gpud])
    assert len(lines) == 2
    island_line = next(line for line in lines if "island" in line)
    assert "held 3 on island" in island_line
    assert "ops=2[t_1,t_2]" in island_line
    assert "code-monkey=1[t_3]" in island_line
    assert any("held 1 on gpud" in line for line in lines)


def test_capped_id_collapse():
    res = _result(board="b", skipped_per_profile_capped=[
        (f"t_{i}", "ops", 1) for i in range(5)
    ])
    clause = describe_suppression([res])
    assert "per_profile_capped=5 (ops=5" in clause
    attr = attribute_held([res])
    assert ",+2]" in attr[0]  # first 3 ids named, tail collapsed


def test_capped_without_board_falls_back():
    res = _result(skipped_per_profile_capped=[("t_1", "ops", 1)])
    assert describe_suppression([res]) == "per_profile_capped=1 (ops=1)"
    assert attribute_held([res])[0].startswith("held 1 on this board")


# ── nonspawnable lane + cap override ────────────────────────────────────

def test_nonspawnable_clause():
    res = _result(board="b", skipped_nonspawnable=["t_n1", "t_n2"])
    assert describe_suppression([res]) == "nonspawnable=2"


def test_capped_and_nonspawnable_together():
    res = _result(board="b",
                  skipped_per_profile_capped=[("t_1", "ops", 1)],
                  skipped_nonspawnable=["t_n1"])
    clause = describe_suppression([res])
    assert "per_profile_capped=1 (ops=1 on b)" in clause
    assert "nonspawnable=1" in clause


def test_cap_override_clause():
    res = _result(board="island", cap_overrides=[("ops", 1, 2), ("ghost", None, 1)])
    clause = describe_suppression([res])
    assert "cap_overridden=ghost:unset->1, ops:1->2" in clause
    assert "plugin" in clause


# ── the multi-line warning block ─────────────────────────────────────────

def test_format_block_shape():
    res = _result(board="island", skipped_per_profile_capped=[("t_1", "ops", 1)])
    block = format_suppression_block([res])
    assert block.startswith(" Last tick held back: per_profile_capped=1 (ops=1 on island).")
    assert "\n  held 1 on island: ops=1[t_1]" in block
    # No doubled board slug (review smoke 2026-12-04): the slug appears once
    # per line, never "island: island:".
    assert "island: island:" not in block


# ── diagnostics honesty: effective cap + config source ───────────────────

def test_cap_summary_names_value_and_source():
    lines = dispatch_cap_summary(
        {"max_in_progress_per_profile": 1},
        home_config_path="/home/u/.hermes/config.yaml", lane_wrapped=False)
    assert "cap=1" in lines[0]
    assert "/home/u/.hermes/config.yaml" in lines[0]
    assert "NEVER consulted" in lines[0]
    # Without the wrapper, max_in_flight_per_profile is declared core-dead.
    assert any("max_in_flight_per_profile" in line and "no reader in core" in line
               for line in lines)


def test_cap_summary_unset_and_wrapped():
    lines = dispatch_cap_summary({}, home_config_path="p", lane_wrapped=True)
    assert "unset (no per-profile cap)" in lines[0]
    assert any("kanban-one-card" in line and "EFFECTIVE" in line for line in lines)


# ── compatibility facade (callers import from kanban_db_dispatch) ────────

def test_kanban_db_dispatch_reexports():
    from hermes_cli import kanban_db_dispatch as kbd
    res = _result(board="b", skipped_per_profile_capped=[("t_1", "ops", 1)])
    assert kbd.describe_suppression([res]) == "per_profile_capped=1 (ops=1 on b)"
    assert kbd.format_suppression_block([_result()]) == ""
    assert kbd.dispatch_cap_summary(
        {"max_in_progress_per_profile": 2},
        home_config_path="p", lane_wrapped=False)
