"""Behaviour tests for scripts/ci/check_ci_budgets.py and scripts/ci/ci_budgets.json."""

from __future__ import annotations

import json

import pytest

from scripts.ci import check_ci_budgets


def test_real_budget_config_is_valid_and_passes_recent_main_timings(tmp_path):
    budgets = check_ci_budgets.load_budgets(check_ci_budgets.DEFAULT_BUDGETS)
    # Representative successful job execution times from live main run 47334292046 (queue excluded),
    # including GitHub's caller-prefixed reusable-workflow job names.
    timings = {
        "jobs": [
            {"name": "Detect affected areas", "workflow_name": "", "conclusion": "success", "duration_s": 5.0},
            {"name": "Python lints / Python lints", "workflow_name": "Lint (ruff + ty)", "conclusion": "success", "duration_s": 25.0},
            {"name": "Repository guards / Repository guards", "workflow_name": "Repository guards", "conclusion": "success", "duration_s": 65.0},
            {"name": "JS & TS checks / JS & TS checks (1/2)", "workflow_name": "JS Tests", "conclusion": "success", "duration_s": 81.0},
            {"name": "JS & TS checks (2/2)", "workflow_name": "JS Tests", "conclusion": "success", "duration_s": 103.0},
            {"name": "Python tests / Run tests (5/6)", "workflow_name": "Tests", "conclusion": "success", "duration_s": 273.0},
            {"name": "OS-specific tests / Windows-only tests (arm64)", "workflow_name": "OS-specific tests", "conclusion": "success", "duration_s": 333.0, "queue_s": 600.0},
            {"name": "OS-specific tests / macOS-only tests", "workflow_name": "OS-specific tests", "conclusion": "skipped", "duration_s": 9999.0},
            {"name": "Python lints / Python lints", "workflow_name": "Lint (ruff + ty)", "conclusion": "failure", "duration_s": 999.0},
        ]
    }
    timings_path = tmp_path / "ci-timings.json"
    timings_path.write_text(json.dumps(timings), encoding="utf-8")
    status_path = tmp_path / "review-status.json"
    summary_path = tmp_path / "summary.md"

    rc = check_ci_budgets.main([
        "--timings", str(timings_path),
        "--summary-out", str(summary_path),
        "--review-status-out", str(status_path),
        "--strict",
    ])
    assert rc == 0
    assert len(budgets) >= 10
    assert "All 7 budgeted job(s) within execution budget." in summary_path.read_text(encoding="utf-8")
    raw_status = status_path.read_text(encoding="utf-8")
    assert raw_status.startswith("review_status=")
    parsed = json.loads(raw_status.removeprefix("review_status="))
    assert parsed[0]["source"] == "ci budgets"
    assert parsed[0]["results"][0]["kind"] == "debug"


def test_budget_breach_emits_warning_and_fails_in_strict_mode(tmp_path):
    timings = {
        "jobs": [
            {"name": "Python lints / Python lints", "workflow_name": "Lint (ruff + ty)", "conclusion": "success", "duration_s": 145.0},
            {"name": "JS & TS checks / JS & TS checks (1/2)", "workflow_name": "JS Tests", "conclusion": "success", "duration_s": 320.0},
            {"name": "Repository guards / Repository guards", "workflow_name": "Repository guards", "conclusion": "success", "duration_s": 60.0},
            {"name": "Desktop core E2E / Desktop core E2E (Linux)", "workflow_name": "Desktop E2E", "conclusion": "success", "duration_s": 412.0},
        ]
    }
    timings_path = tmp_path / "ci-timings.json"
    timings_path.write_text(json.dumps(timings), encoding="utf-8")
    status_path = tmp_path / "review-status.json"
    summary_path = tmp_path / "summary.md"

    # Advisory mode exits 0 while publishing a warning status, OVER BUDGET rows, and coverage gaps.
    assert check_ci_budgets.main([
        "--timings", str(timings_path),
        "--summary-out", str(summary_path),
        "--review-status-out", str(status_path),
    ]) == 0
    summary = summary_path.read_text(encoding="utf-8")
    assert "2 of 3 budgeted job(s) exceeded execution budget." in summary
    assert "OVER BUDGET" in summary
    assert "Unbudgeted successful lanes (1):" in summary
    assert "`Desktop core E2E / Desktop core E2E (Linux)` (6m52s)" in summary
    assert "Unmatched budget patterns (" in summary
    assert "`Catalog tests`" in summary
    parsed = json.loads(status_path.read_text(encoding="utf-8").removeprefix("review_status="))
    assert parsed[0]["results"][0]["kind"] == "warning"
    assert "Python lints" in parsed[0]["results"][0]["detail"]
    assert "JS & TS checks (1/2)" in parsed[0]["results"][0]["detail"]

    # Strict mode exits 1 on the same breach.
    assert check_ci_budgets.main(["--timings", str(timings_path), "--strict"]) == 1


def test_load_budgets_rejects_malformed_entries(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "budgets": [{"pattern": "Python lints", "max_s": -5}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="positive max_s"):
        check_ci_budgets.load_budgets(bad)

    for bad_version in (None, 2, True, "1"):
        payload = {"budgets": [{"pattern": "Python lints", "max_s": 100}]}
        if bad_version is not None:
            payload["version"] = bad_version
        bad.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError, match="unsupported budget schema version"):
            check_ci_budgets.load_budgets(bad)


def test_fmt_s_rounds_before_splitting_minutes():
    assert check_ci_budgets._fmt_s(5.0) == "5.0s"
    assert check_ci_budgets._fmt_s(59.96) == "1m00s"
    assert check_ci_budgets._fmt_s(119.7) == "2m00s"
    assert check_ci_budgets._fmt_s(179.6) == "3m00s"
    assert check_ci_budgets._fmt_s(419.6) == "7m00s"
    assert check_ci_budgets._fmt_s(125.2) == "2m05s"


def test_nested_reusable_workflow_job_names_match_budgets(tmp_path):
    """Stable/release runs nest reusable callers (e.g. 'Full CI pipeline / Python lints / Python lints')."""
    timings = {
        "jobs": [
            {
                "name": "Full CI pipeline / Python lints / Python lints",
                "workflow_name": "Stable Release",
                "conclusion": "success",
                "duration_s": 145.0,
            },
            {
                "name": "Release / Full CI pipeline / Python tests / Run tests (1/6)",
                "workflow_name": "Stable Release",
                "conclusion": "success",
                "duration_s": 450.0,
            },
            {
                "name": "Full CI pipeline / Repository guards / Repository guards",
                "workflow_name": "Stable Release",
                "conclusion": "success",
                "duration_s": 70.0,
            },
        ]
    }
    timings_path = tmp_path / "ci-timings.json"
    timings_path.write_text(json.dumps(timings), encoding="utf-8")
    status_path = tmp_path / "review-status.json"
    summary_path = tmp_path / "summary.md"

    assert check_ci_budgets.main([
        "--timings", str(timings_path),
        "--summary-out", str(summary_path),
        "--review-status-out", str(status_path),
    ]) == 0
    summary = summary_path.read_text(encoding="utf-8")
    assert "2 of 3 budgeted job(s) exceeded execution budget." in summary
    assert "OVER BUDGET" in summary

    parsed = json.loads(status_path.read_text(encoding="utf-8").removeprefix("review_status="))
    assert parsed[0]["results"][0]["kind"] == "warning"
    detail = parsed[0]["results"][0]["detail"]
    assert "Full CI pipeline / Python lints / Python lints" in detail
    assert "Release / Full CI pipeline / Python tests / Run tests (1/6)" in detail

    # Strict mode exits 1 when the nested lane exceeds its ceiling.
    assert check_ci_budgets.main(["--timings", str(timings_path), "--strict"]) == 1

    # Full-name patterns remain supported alongside final-segment matching.
    specific = [check_ci_budgets.BudgetEntry(pattern="Full CI pipeline / Python lints / Python lints", max_s=100.0)]
    evals = check_ci_budgets.evaluate_budgets(timings, specific)
    assert len(evals) == 1
    assert evals[0].breached
    assert evals[0].budget_s == 100.0
