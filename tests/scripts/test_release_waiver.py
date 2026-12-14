"""Publication notes end with the waived jobs, once, at the bottom.

The waiver-leg coverage of this suite (auto-waive, plan, gate and sequencer rulings that
classify jobs against the checkout's workflow graph in scripts/releases/workflow_jobs.py)
was excised under the deleted-CI-platform doctrine (aced3394535): ``.github/workflows/``
is not tracked in this fork, so no workflow-graph oracle can run here. What remains pins
the product seam that renders waiver notes into the draft release body.
"""
import json

from scripts.releases import stable

LEG = "Install and update E2E / windows: installer-script -> hermes-update (v0.22.0 -> HEAD) / e2e"
CI_JOB = "Full CI pipeline / Python tests / Run tests (1/6)"
COMMIT = "c" * 40
RUN_ID = 777


def _waiver(**overrides) -> dict:
    return {"schema": 1, "version": "0.22.1", "attempt": 1, "attemptRef": "rc.1-v0.22.1", "runId": RUN_ID,
            "runAttempt": 1, "jobs": {"install-e2e": [LEG]}, "reason": "runner disk blip", "waivedBy": "maint",
            **overrides}


def test_the_published_notes_end_with_each_waived_job_once():
    body = {"id": 42, "tag_name": "rc.1-v0.22.1", "draft": True, "prerelease": False, "body": "## Notes"}

    def run(argv):
        if argv[:3] == ["gh", "api", "--method"]:
            body.update({key: value for key, _, value in (field.partition("=") for field in argv[6::2])
                         if key in {"tag_name", "body"}})
            return "{}"
        return json.dumps(body)

    for _pass in range(2):  # a publication pass that is retried edits the same draft again
        stable.edit_draft_release("example/hermes-agent", 42, "v0.22.1", COMMIT, waivers=[_waiver()],
                                  auto_waived=[CI_JOB], run_url="https://example.test/runs/777", run=run)
    # Owner rule: the waiver note goes at the BOTTOM of the notes, never the top.
    assert body["body"] == ("## Notes\n\n"
                            f"> [!NOTE]\n> Published with waived test: `{LEG}` (runner disk blip, waived by @maint)\n"
                            f"> Published with auto-waived test: `{CI_JOB}` (failed in "
                            "[the release run](https://example.test/runs/777); accepted at publish)")
