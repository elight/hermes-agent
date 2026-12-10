# house: t_c5701324 — pre-merge deploy gate: no go verdict / no green CI at head = no merge
"""Pre-merge gate for the deployer seat (card t_c5701324, docs/ops/deploy-runbook.md).

The board hand-off (reviewer posts ``[<profile>] VERDICT: go`` then reassigns the card to
``ops``) makes the ops worker the merge authority. Before it touches the merge button it runs
this command, which refuses — in writing, with evidence — unless all three hold:

1. the card's latest verdict line, authored by the reviewer profile, is ``go``;
2. CI is green at the PR's CURRENT head commit — both GitHub CI sources are read
   and the worse wins: commit statuses (Woodpecker) AND Actions check-runs
   (Evan's standing rule: green CI on the PR's final head; a stale green does not
   survive a pushed fix; silence in both sources is never green);
3. the PR body carries a ``## Rollback`` section with concrete steps — or, for an irreversible
   data migration, the ``IRREVERSIBLE DATA MIGRATION`` marker plus the four labelled fields
   (data store, backup command, backup lands, restore command).

Usage (any machine that can reach GitHub and the board's sqlite file)::

    python -m hermes_cli.deploy_gate --repo elight/hermes-agent --pr 134 --task t_c5701324

Exit codes: ``0`` merge-go, ``2`` refused (do not merge; post the reasons on the card),
``3`` cannot decide (GitHub or board unreadable — treat exactly like a refusal, fail closed).

The command mutates nothing: it reads the board database through the same ``kanban_db`` seam
the board CLI uses, and GitHub over HTTPS. Every printed evidence line belongs in the card
comment, so the deploy is auditable after the fact.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from hermes_cli import pr_pipeline

EXIT_GO = 0
EXIT_REFUSED = 2
EXIT_UNDECIDED = 3


@dataclass
class Report:
    """Outcome of one gate run: a verdict plus the evidence/reasons to post on the card."""

    ok: bool
    undecided: bool
    reasons: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)


def evaluate(
    *,
    repo: str,
    pr_number: int,
    task_id: str,
    profile: str,
    gh: Any,
    comments: Iterable[Any],
) -> Report:
    """Pure gate logic; ``gh`` is a ``pr_pipeline.GitHub`` (or test stand-in) and
    ``comments`` the card's comments in ascending time order (``kanban_db.list_comments``)."""
    report = Report(ok=False, undecided=False)
    verdict = pr_pipeline.verdict_from_comments(comments, profile)
    report.evidence.append(f"card {task_id}: latest {profile} verdict = {verdict!r}")
    if verdict is None:
        report.reasons.append(
            f"no `[...] VERDICT: go` line authored by `{profile}` on card {task_id}: the "
            f"reviewer hand-off has not happened, so there is nothing to deploy"
        )
    elif verdict != "go":
        report.reasons.append(
            f"the card's latest verdict is {verdict!r}, not go: the reviewer said stop"
        )

    try:
        pr = gh.pull_request(repo, pr_number)
    except pr_pipeline.PipelineError as exc:
        report.undecided = True
        report.reasons.append(f"cannot read PR {repo}#{pr_number}: {exc}")
        return report

    head = (pr.get("head") or {}).get("sha") or ""
    report.evidence.append(pr_pipeline.summarize_pull(pr))
    if pr.get("state") != "open":
        report.reasons.append(
            f"PR #{pr_number} is {pr.get('state')}, not open: the deployer merges open "
            f"reviewed PRs; if it already merged, deploy main directly per the runbook"
        )
    if not head:
        report.reasons.append(f"PR #{pr_number} carries no head sha: cannot verify CI or merge")
        return _finalize(report)

    try:
        ci_state, non_green, ci_sources = gh.ci_state_at_head(repo, head)
    except pr_pipeline.PipelineError as exc:
        report.undecided = True
        report.reasons.append(f"cannot read CI status at {head[:10]}: {exc}")
        return report
    report.evidence.append(
        f"CI at {head}: {ci_state}"
        + (f" [{'; '.join(ci_sources)}]" if ci_sources else "")
        + (f" (non-green: {', '.join(non_green)})" if non_green else "")
    )
    if ci_state != "success":
        report.reasons.append(
            f"CI is not green at the PR's final head {head[:10]} (state={ci_state}"
            + (f", non-green: {', '.join(non_green)})" if non_green else ")")
            + " — Evan's standing rule: never merge without green CI on the final head"
        )

    report.reasons.extend(pr_pipeline.check_rollback_section(pr.get("body") or ""))
    return _finalize(report)


def _finalize(report: Report) -> Report:
    report.ok = bool(not report.reasons and not report.undecided)
    return report


def _board_comments(board: str | None, task_id: str) -> list[Any]:
    """The card's comments via the board's own DB seam (ascending time order)."""
    from hermes_cli import kanban_db, kanban_db_connect  # late: keeps --help/tests DB-free

    with kanban_db_connect.connect_closing(board=board) as conn:
        return list(kanban_db.list_comments(conn, task_id))


def main(argv: list[str] | None = None, *, gh: Any = None,
         comments_fn: Callable[[str | None, str], Iterable[Any]] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_cli.deploy_gate",
        description="Refuse a merge unless the card says go, CI is green at the PR head, and "
                    "the PR body carries a concrete ## Rollback plan.",
    )
    parser.add_argument("--repo", help="owner/name (default: resolve from CI env or origin)")
    parser.add_argument("--pr", type=int, required=True, help="pull request number to merge")
    parser.add_argument("--task", required=True, help="kanban card id carrying the go verdict")
    parser.add_argument("--board", help="kanban board slug (default: this profile's pinned board)")
    parser.add_argument("--reviewer-profile", default="principal-engineer",
                        help="profile whose VERDICT lines count (default: principal-engineer)")
    args = parser.parse_args(argv)

    try:
        repo = pr_pipeline.resolve_repo(args.repo)
    except pr_pipeline.PipelineError as exc:
        print(f"[gate] UNDECIDED: {exc}")
        return EXIT_UNDECIDED

    github = gh if gh is not None else pr_pipeline.GitHub()
    read_comments = comments_fn if comments_fn is not None else _board_comments
    try:
        comments = list(read_comments(args.board, args.task))
    except Exception as exc:  # health: allow BLE001 -- fail-closed seam: ANY board read failure must land on UNDECIDED (exit 3), never a traceback that an operator might read as "just rerun it"
        print(f"[gate] UNDECIDED: cannot read card {args.task} comments: {exc}")
        return EXIT_UNDECIDED

    report = evaluate(
        repo=repo, pr_number=args.pr, task_id=args.task,
        profile=args.reviewer_profile, gh=github, comments=comments,
    )
    for line in report.evidence:
        print(f"[gate] {line}")
    if report.undecided:
        for reason in report.reasons:
            print(f"[gate] cannot decide: {reason}")
        print("[gate] DO NOT MERGE (fail closed): make GitHub and the board readable, rerun.")
        return EXIT_UNDECIDED
    if not report.ok:
        for reason in report.reasons:
            print(f"[gate] refuse: {reason}")
        print("[gate] REFUSED: do not merge; post these reasons on the card.")
        return EXIT_REFUSED
    print(f"[gate] MERGE GO: {repo}#{args.pr} may be merged and deployed by ops; "
          f"post this run's evidence lines on card {args.task}.")
    return EXIT_GO


if __name__ == "__main__":
    sys.exit(main())
