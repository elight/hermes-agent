"""Product-only seams for the Docker preview CLI.

The workflow-rendered integration tests are omitted with GitHub Actions. The
login grammar and final-comment/report contract are product behavior and stay.
"""

from __future__ import annotations

import itertools

import pytest

from scripts.ci.docker_preview import comments, gate, report
from tests.ci.docker_preview import comment_fakes as fakes

PR = 1234
BASE = "0.23.3"
RUN_ID = 4242
OUTCOME_GRID = ("published", "existing", "conflict", "stale-head", "closed", "missing", "error", "not-attempted",
                "unknown")


def test_it2_gate_and_comments_share_one_login_grammar():
    assert gate.LOGIN_PATTERN.pattern == comments.LOGIN_PATTERN.pattern
    assert gate.LOGIN_PATTERN.flags == comments.LOGIN_PATTERN.flags


def report_status(slim: str, desktop: str) -> tuple[str, dict]:
    env = {
        "AUTH_RESULT": "success", "ADMIT_RESULT": "success", "DECISION": "proceed", "ACK_RESULT": "success",
        "PLAN_RESULT": "success", "BUILD_RESULT": "success", "PUBLISH_RESULT": "success",
        "PR": str(PR), "HEAD_SHA": fakes.HEAD_SHA, "BASE": BASE, "VARIANTS": '["slim","desktop"]',
        "SLIM_OUTCOME": slim, "SLIM_DIGEST": fakes.SLIM_DIGEST,
        "DESKTOP_OUTCOME": desktop, "DESKTOP_DIGEST": fakes.DESKTOP_DIGEST,
        "GITHUB_REPOSITORY": fakes.REPOSITORY, "GITHUB_RUN_ID": str(RUN_ID), "GITHUB_RUN_ATTEMPT": "1",
    }
    data = report.build_result(env)
    return data["status"], data["variants"]


@pytest.mark.parametrize(("slim", "desktop"), list(itertools.product(OUTCOME_GRID, repeat=2)))
def test_it3_the_final_comment_is_success_or_half_exactly_when_the_report_is(slim, desktop):
    status, variants = report_status(slim, desktop)
    checked = comments.check_variants(
        comments.Reported(variants["slim"]["tag"], slim, fakes.SLIM_DIGEST),
        comments.Reported(variants["desktop"]["tag"], desktop, fakes.DESKTOP_DIGEST),
        pr=PR, sha7=fakes.SHA7)
    state = comments.final_state(*checked, {name: "success" for name in comments.RESULT_JOBS})
    assert (state is comments.State.SUCCESS) == (status in report.GREEN), (state, status)
    assert (state is comments.State.HALF) == (status == "partial"), (state, status)
