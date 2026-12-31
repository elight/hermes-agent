#!/usr/bin/env python3
# house: t_c5701324 — every PR body must carry a concrete ## Rollback (Evan ruling 2026-12-04)
"""CI gate: every pull request must ship a ``## Rollback`` plan (card t_c5701324).

Evan's ruling, 2026-12-04: "every PR needs a rollback plan — except for the rare case where
it's a data migration that is irreversible", and even then a backup+restore always exists.
A prompt telling the deployer to check for one gets skipped by cheaper models about a third
of the time, so the rule is mechanical: this step fails the build when the PR body lacks a
``## Rollback`` section with concrete steps (list items or a fenced code block). A section
carrying the ``IRREVERSIBLE DATA MIGRATION`` marker must instead name all four fields —
``Data store:``, ``Backup command:``, ``Backup lands:``, ``Restore command:`` — because a
backup counts as a rollback only once a restore from it has worked.

Wired as the ``rollback-plan`` step of the retired ``.woodpecker/gate.yaml``
(2026-12-15, t_7c616cfd), and deliberately NOT part
of ``scripts/check``'s guard list: a PR body does not exist at pre-commit time, so the git
hook cannot judge it. The pre-merge deployer gate (``python -m hermes_cli.deploy_gate``)
is the mechanical enforcement point, and the reviewer reads the plan during review for
repos that left per-PR CI. The parsing lives in ``hermes_cli/pr_pipeline.py`` so
the two cannot drift from each other.

Event handling: the house gate has no webhook (the llmbox poller triggers builds as ``manual``
events, where ``CI_PULL_REQUEST`` is empty), so the commit under build is mapped back to its
open PRs through the GitHub API. A commit with no open PR (a push to ``main``, a branch with
no PR yet) has nothing to gate and passes. A failed lookup FAILS the step: a gate that skips
on network trouble gates nothing.

Run locally: python scripts/check_pr_rollback.py [--repo owner/name] [--pr N] [--sha SHA]
Exit: 0 pass (or not a PR build), 1 fail.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# The path bootstrap above must precede this import: scripts/ is not a package.
from hermes_cli import pr_pipeline


def _pull_requests(gh: Any, repo: str, env: Mapping[str, str], sha: str,
                   pr_number: int | None) -> list[dict]:
    """The open PRs this build must gate, found by PR number when the event carries one and
    by commit otherwise (manual builds from the llmbox poller have no PR number)."""
    number = pr_number
    if number is None:
        raw = (env.get("CI_PULL_REQUEST") or "").strip()
        number = int(raw) if raw.isdigit() and int(raw) > 0 else None
    if number is not None:
        pr = gh.pull_request(repo, number)
        return [pr] if pr.get("state") == "open" else []
    return gh.open_prs_for_commit(repo, sha)


def main(argv: list[str] | None = None, *, gh: Any = None,
         env: Mapping[str, str] | None = None) -> int:
    env_map: Mapping[str, str] = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        prog="check_pr_rollback",
        description="Fail a pull request whose body carries no concrete ## Rollback plan.",
    )
    parser.add_argument("--repo", help="owner/name (default: CI_REPO or the origin remote)")
    parser.add_argument("--pr", type=int, help="pull request number (default: CI_PULL_REQUEST "
                                               "or the open PRs at --sha)")
    parser.add_argument("--sha", help="commit under judgment (default: CI_COMMIT_SHA or HEAD)")
    args = parser.parse_args(argv)

    github = gh if gh is not None else pr_pipeline.GitHub(env=env_map)
    try:
        repo = pr_pipeline.resolve_repo(args.repo, env=env_map, cwd=str(REPO))
        sha = pr_pipeline.commit_sha(args.sha, env=env_map, cwd=str(REPO))
        pulls = _pull_requests(github, repo, env_map, sha, args.pr)
    except pr_pipeline.PipelineError as exc:
        print(f"rollback-plan: FATAL (fail closed): {exc}")
        return 1

    if not pulls:
        print(f"rollback-plan: no open PR at {sha[:10]} of {repo} — not a PR build; passing.")
        return 0

    failures = 0
    for pr in pulls:
        reasons = pr_pipeline.check_rollback_section(pr.get("body") or "")
        print(f"rollback-plan: {pr_pipeline.summarize_pull(pr)} of {repo}")
        for reason in reasons:
            print(f"  FAIL: {reason}")
        failures += bool(reasons)
    if failures:
        print(f"rollback-plan: {failures} PR(s) without an adequate ## Rollback section; add "
              f"concrete steps to the PR body (docs/ops/deploy-runbook.md explains the shape).")
        return 1
    print("rollback-plan: every PR under build carries a concrete ## Rollback plan.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
