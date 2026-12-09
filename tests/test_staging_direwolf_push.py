"""Unit tests for the staging->direwolf report builder (card t_0f0c3c1c).

Covers the two contract-critical behaviours that would otherwise rot quietly:
per-test junit translation, and the fail-closed synthetic test when the
harness produced nothing (absence must never archive as green).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy" / "staging"))

import direwolf_push

GOOD_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="3">
  <testcase classname="smoke" name="test_a" time="1.25"/>
  <testcase classname="smoke" name="test_b" time="0.5"><failure message="boom">trace</failure></testcase>
  <testcase classname="smoke" name="test_c" time="0"><skipped message="later"/></testcase>
</testsuite></testsuites>
"""


def test_tests_from_junit_maps_all_three_statuses(tmp_path):
    j = tmp_path / "junit.xml"
    j.write_text(GOOD_JUNIT)
    tests = direwolf_push.tests_from_junit(str(j))
    by_name = {t["name"]: t for t in tests}
    assert by_name["test_a"]["status"] == "passed"
    assert by_name["test_a"]["duration_ms"] == 1250
    assert by_name["test_b"]["status"] == "failed"
    assert by_name["test_b"]["error"] == "boom"
    assert by_name["test_c"]["status"] == "skipped"


def test_missing_junit_yields_one_failed_synthetic(tmp_path):
    tests = direwolf_push.tests_or_synthetic(str(tmp_path / "absent.xml"))
    assert len(tests) == 1
    assert tests[0]["name"] == "suite-harness"
    assert tests[0]["status"] == "failed"


def test_truncated_junit_yields_one_failed_synthetic(tmp_path):
    j = tmp_path / "junit.xml"
    j.write_text('<testsuites><testsuite name="pytest" tests="1">')  # half-written
    tests = direwolf_push.tests_or_synthetic(str(j))
    assert len(tests) == 1
    assert tests[0]["status"] == "failed"


def test_empty_junit_never_reports_green(tmp_path):
    j = tmp_path / "junit.xml"
    j.write_text('<?xml version="1.0"?><testsuites/>')
    tests = direwolf_push.tests_or_synthetic(str(j))
    assert len(tests) == 1 and tests[0]["status"] == "failed"


def test_unreachable_service_reports_not_tracebacks(monkeypatch):
    # Round-1 review nit: a refused connection must surface as a clean
    # (code 0, transport-error) pair so main() returns 1 fail-closed —
    # not escape as an URLError traceback.
    def refused(*a, **k):
        raise direwolf_push.urllib.error.URLError("connection refused")

    monkeypatch.setattr(direwolf_push.urllib.request, "urlopen", refused)
    code, body = direwolf_push.post_json(
        "http://127.0.0.1:1/api/v1/reports", "tok", {"x": 1})
    assert code == 0
    assert "transport error" in body
