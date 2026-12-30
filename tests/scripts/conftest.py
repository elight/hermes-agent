"""Inert release-workflow fixtures for product tests.

The fork intentionally has no ``.github/workflows`` tree. Release product tests
still need the job graph to classify test legs, planners, aggregators and
reusable-workflow calls. These tests read the cut's definitions from an inert
fixture directory instead of resurrecting Actions files or executing them.
"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _release_workflow_graph(monkeypatch, request):
    name = request.path.name
    if not (name.startswith("test_release_") or name in {
            "test_stable_release.py", "test_canary_release_pipeline.py"}):
        yield
        return

    from scripts.releases import workflow_jobs

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "release-workflows"
    original = workflow_jobs.jobs_of
    original.cache_clear()
    workflow_jobs.root.cache_clear()
    workflow_jobs._ran.cache_clear()
    monkeypatch.setattr(workflow_jobs, "WORKFLOWS", fixture)
    # One test imports the constant directly; keep that import alias in sync too.
    if hasattr(request.module, "WORKFLOWS"):
        monkeypatch.setattr(request.module, "WORKFLOWS", fixture)
    yield
    original.cache_clear()
    workflow_jobs.root.cache_clear()
    workflow_jobs._ran.cache_clear()
