"""``release.py waive`` lets a maintainer publish past a flaky TEST red once the run finished.

The waiver is a permanent annotated tag on the attempt; the acceptance and final gates of
the rerun read it and treat only the named red test jobs as passed. Builds, signing,
staging, Docker and publication jobs, and jobs that are green or absent, are refused.

Fork copy (t_0c040c71, roll-forward step 2/9): the nine workflow-wiring tests that rode
this file in from the 86099dd301 cut were dropped. They assert GHA job-graph semantics read
from the checkout through ``scripts/releases/workflow_jobs.py``, whose graph closes over
the fork-deleted ``.github/workflows/`` set (stable-release.yml and every ``uses:`` callee:
install-e2e, ci, pm-bundle, ...). On a fork tree every one is a ``FileNotFoundError``.
Same class as the disclosed ``test_signature_cache.py`` trim and the
``test_install_e2e_leg_retry.py`` drop in this merge. What stays is the product-behaviour
test that needs no workflow: the publication note naming each waived job.
"""
import json

from scripts.releases import stable

LEG = "Install and update E2E / windows: installer-script -> hermes-update (v0.22.0 -> HEAD) / e2e"
COMMIT = "c" * 40
RUN_ID = 777


def _waiver(**overrides) -> dict:
    return {"schema": 1, "version": "0.22.1", "attempt": 1, "attemptRef": "rc.1-v0.22.1", "runId": RUN_ID,
            "runAttempt": 1, "jobs": {"install-e2e": [LEG]}, "reason": "runner disk blip", "waivedBy": "maint",
            **overrides}


def test_the_published_notes_open_with_each_waived_job_once(tmp_path):
    body = {"id": 42, "tag_name": "rc.1-v0.22.1", "draft": True, "prerelease": False, "body": "## Notes"}

    def run(argv):
        if argv[:3] == ["gh", "api", "--method"]:
            body.update({key: value for key, _, value in (field.partition("=") for field in argv[6::2])
                         if key in {"tag_name", "body"}})
            return "{}"
        return json.dumps(body)

    for _pass in range(2):  # a publication pass that is retried edits the same draft again
        stable.edit_draft_release("example/hermes-agent", 42, "v0.22.1", COMMIT, waivers=[_waiver()], run=run)
    assert body["body"] == (f"> [!NOTE]\n> Published with waived test: `{LEG}` (runner disk blip, waived by @maint)"
                            "\n\n## Notes")
