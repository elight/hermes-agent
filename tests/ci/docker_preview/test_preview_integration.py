"""The preview CLI and its modules agree with one another.

The workflow-seam halves of this suite (job names, step env, job outputs, auth
wiring) were excised under the house-deleted CI platform doctrine (card
t_f19ab9cf): ``.github/workflows/`` is not tracked in this fork and the
Actions-expression evaluator was removed by excision aced3394535. What remains
pins product seams only: one login grammar across gate and comments, the final
comment state against the report, and the artifact-layout model of the pinned
download action.
"""
from __future__ import annotations

import fnmatch
import itertools
from pathlib import Path

import pytest

from scripts.ci.docker_preview import comments, gate, oci, report
from tests.ci.docker_preview import comment_fakes as fakes
from tests.ci.docker_preview import test_oci as oci_fixtures
from tests.ci.docker_preview.comment_fakes import Canned

PR = 1234
BASE = "0.23.3"
RUN_ID = 4242


OUTCOME_GRID = ("published", "existing", "conflict", "stale-head", "closed", "missing", "error", "not-attempted",
                "unknown")


@pytest.fixture(autouse=True)
def _no_unexpected_requests():
    Canned.instances.clear()
    yield
    assert [call for fetch in Canned.instances for call in fetch.unexpected] == []


# ── IT-2: login grammar ──────────────────────────────────────────────────────


def test_it2_gate_and_comments_share_one_login_grammar():
    assert gate.LOGIN_PATTERN.pattern == comments.LOGIN_PATTERN.pattern
    assert gate.LOGIN_PATTERN.flags == comments.LOGIN_PATTERN.flags


# ── IT-3: the final comment against the report ───────────────────────────────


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


# ── IT-7: the downloaded artifacts are the layout validate accepts ───────────

# actions/download-artifact at the pinned 3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c, from
# src/download-artifact.ts: `name` selects that one artifact and fails when it is absent (L85-95);
# `pattern` keeps the run's artifacts whose name matches (L157-160); each selected artifact is
# extracted into `path` itself for a `name` download, with merge-multiple, or when exactly one
# was selected, else into `path/<artifact name>` (L185-196).
def download_artifact(inputs: dict[str, str], uploaded: dict[str, str]) -> dict[str, Path]:
    """Artifact name -> the directory the pinned action extracts it into."""
    if "name" in inputs:
        assert inputs["name"] in uploaded, f"artifact {inputs['name']} not found: the step fails"
        selected = [inputs["name"]]
    else:
        selected = [name for name in uploaded if fnmatch.fnmatchcase(name, inputs.get("pattern", "*"))]
    into_path = "name" in inputs or inputs.get("merge-multiple") == "true" or len(selected) == 1
    return {name: Path(inputs["path"]) if into_path else Path(inputs["path"]) / name for name in selected}


def test_it7_the_model_reproduces_the_single_pattern_match_of_the_pinned_action(tmp_path):
    # The layout a `pattern: preview-image-*` download leaves for one planned variant.
    dirs = download_artifact({"pattern": "preview-image-*", "path": str(tmp_path / "in")},
                             {"preview-image-desktop": "desktop"})
    assert dirs == {"preview-image-desktop": tmp_path / "in"}
    oci_fixtures.build(tmp_path / "in" / "desktop.oci.tar", "desktop")
    with pytest.raises(oci.ArchiveRefused, match="not exactly the planned variants"):
        oci.validate_artifacts(tmp_path / "in", ["desktop"], oci_fixtures.EXPECTED)
