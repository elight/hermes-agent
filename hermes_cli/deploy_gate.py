# house: t_c5701324 — pre-merge deploy gate: no go verdict / no green CI at head = no merge
# house: t_7c616cfd — no-CI repos satisfy the CI leg only by reviewer attestation at head, never by silence
# house: t_02d5f3a3 — that attestation is read from the BOARD (profile-bound authorship); the GitHub marker is supplementary only
"""Pre-merge gate for the deployer seat (card t_c5701324, docs/ops/deploy-runbook.md).

The board hand-off (reviewer posts ``[<profile>] VERDICT: go`` then reassigns the card to
``ops``) makes the ops worker the merge authority. Before it touches the merge button it runs
this command, which refuses — in writing, with evidence — unless all four hold:

1. the card's latest verdict, authored by the reviewer profile, is ``go``. BOTH sanctioned
   transports are read: ``[<profile>] VERDICT: go`` comments, and the decider seat's
   ``kanban_complete`` summary — the card's ``result`` field or the latest CLOSED run row
   whose ``profile`` is the reviewer profile (card t_23b58d2f stalled when the GO lived
   only in the completion summary). The evidence line names which lane carried the
   verdict; two lanes that disagree refuse, citing both (card t_fd733cdd);
2. CI is green at the PR's CURRENT head commit — both GitHub CI sources are read
   and the worse wins: commit statuses (Woodpecker) AND Actions check-runs
   (Evan's standing rule: green CI on the PR's final head; a stale green does not
   survive a pushed fix; silence in both sources is never green). For a repo on
   ``kanban.pr_hold.no_ci_repos`` (t_7c616cfd — ``elight/hermes-agent`` left
   per-PR CI) this leg is the reviewer's BOARD attestation instead (t_02d5f3a3):
   a comment on THIS card authored by the reviewer profile carrying the
   attestation marker and naming the CURRENT head sha — board authorship is
   profile-bound, GitHub authorship is not (every fleet actor posts as ``elight``
   under the shared login). The GitHub comment/review marker prints as
   supplementary evidence and never satisfies the leg alone; absence and silence
   refuse exactly like a missing green check;
3. the PR body carries a ``## Rollback`` section with concrete steps — or, for an irreversible
   data migration, the ``IRREVERSIBLE DATA MIGRATION`` marker plus the four labelled fields
   (data store, backup command, backup lands, restore command);
4. origin's base branch still sits INSIDE the reviewed branch: the gate fetches the PR's base
   branch in a checkout of the PR's repo (``--repo-dir``, default: the current directory) and
   requires the fetched tip to be an ANCESTOR of the PR head. Ancestor means the merge product
   equals the reviewed bytes (a branch that already folded current main passes); anything else
   means main moved since review and the merge would ship a product nobody reviewed — refuse
   with ``[gate] main drifted <base>..<tip> since review`` (card t_a4978d29, receipts
   hermes-reconciler#27 and ops-scripts#23). Pure ancestry, no overlap heuristic.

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
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from hermes_cli import pr_pipeline

EXIT_GO = 0
EXIT_REFUSED = 2
EXIT_UNDECIDED = 3

# A merge re-merges: if origin/<base> moved past the point the PR branch contains, GitHub
# merges a base+head product that nobody reviewed. Two review chains were voided this way
# (hermes-reconciler#27: 22 commits of main landed under a stale verdict; ops-scripts#23:
# 14 commits with zero file overlap — STILL an unreviewed product). The rule is therefore
# pure ancestry, never an overlap heuristic: overlap predicts conflict, not review status.
GIT_FETCH_TIMEOUT_S = 120
GIT_LOCAL_TIMEOUT_S = 30
# GitHub branch names accepted as a fetch refspec; anything else is a malformed payload.
_BASE_REF_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_HEAD_SHA_OK = re.compile(r"^[0-9a-fA-F]{7,40}$")


@dataclass
class Report:
    """Outcome of one gate run: a verdict plus the evidence/reasons to post on the card."""

    ok: bool
    undecided: bool
    reasons: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TaskVerdictSources:
    """The task-row facts the completion-summary verdict lane parses (card t_fd733cdd).

    ``result`` is ``tasks.result``; ``runs`` are the card's CLOSED runs in start order
    (``kanban_db.list_runs(include_active=False)``) — an open run's summary is not a
    hand-off yet. Built by ``_board_task_verdicts``; tests pass a stand-in.
    """

    result: str | None = None
    runs: tuple[Any, ...] = ()


@dataclass(frozen=True)
class VerdictSource:
    """One verdict record found on the card: the value plus where it lives.

    ``lane`` labels the evidence line (``comment 6137`` / ``completion summary``);
    ``location`` is the finer place named in a conflict refusal (``the card's
    `result` field`` / ``run 42 summary``); ``line`` is the source's first line,
    quoted verbatim in the refusal so the decider sees exactly what was parsed.
    """

    verdict: str
    lane: str
    location: str
    line: str


# Legacy refusal wording, kept byte-identical (operators and card comments quote it).
_NO_VERDICT_REASON = ("no `[...] VERDICT: go` line authored by `{profile}` on card "
                      "{task_id}: the reviewer hand-off has not happened, so there is "
                      "nothing to deploy")
_NOT_GO_REASON = "the card's latest verdict is {verdict!r}, not go: the reviewer said stop"


@dataclass(frozen=True)
class DriftVerdict:
    """One main-drift probe answer.

    ``main_tip`` is the freshly fetched tip of the PR's base branch;
    ``reviewed_base`` is ``merge-base(main_tip, pr_head)`` — the last main content the
    branch already contains, i.e. the base the reviewed bytes were reviewed against.
    """

    ancestor: bool
    main_tip: str
    reviewed_base: str


# house: t_a4978d29 — merge-time main-drift probe: refuse to merge a base+head product
# nobody reviewed (ledger row: hermes_cli/deploy_gate.py, .upstream/divergence.yaml)
class MainDriftProbe:
    """Read-only git probe for the main-drift rule.

    Mutates nothing beyond the checkout's refs under ``refs/gate/``: one ``git fetch``
    pulls the PR's base branch tip and the exact PR head (``refs/pull/<n>/head`` — the
    canonical GitHub spelling, which also carries forked heads), then local reads answer
    the ancestry. Every git runs with ``stdin=DEVNULL`` and a timeout, and any git that
    cannot run, or any fact it cannot establish, raises ``PipelineError`` so the gate
    lands on UNDECIDED (exit 3) — a drift check that skips on trouble gates nothing.

    ``run`` is the seam the offline tests script; production uses ``subprocess.run``.
    """

    def __init__(self, *, repo_dir: str = ".", run: Callable[..., Any] = subprocess.run) -> None:
        self._dir = repo_dir
        self._run = run

    def probe(self, *, repo: str, pr_number: int, base_ref: str, head: str) -> DriftVerdict:
        """Is the freshly fetched ``origin/<base_ref>`` tip an ancestor of ``head``?

        ``head`` is the sha GitHub just reported; if ``refs/pull/<n>/head`` disagrees,
        the branch moved mid-run and no read-based verdict about the reviewed head holds
        — that is ``PipelineError`` (cannot decide, rerun), never a guess.
        """
        if not base_ref or not _BASE_REF_OK.match(base_ref) or ".." in base_ref:
            raise pr_pipeline.PipelineError(
                f"PR base ref {base_ref!r} is not a usable branch name: cannot choose the "
                f"branch to compare {repo} against"
            )
        if not _HEAD_SHA_OK.match(head or ""):
            raise pr_pipeline.PipelineError(f"PR head {head!r} is not a commit sha")
        self._assert_checkout_of(repo)
        # _git raises PipelineError on any non-zero exit, so a failed fetch is
        # cannot-decide with git's own stderr in the reason — never a silent pass.
        self._git(
            "fetch", "--quiet", "origin",
            f"+refs/heads/{base_ref}:refs/gate/base",
            f"+refs/pull/{pr_number}/head:refs/gate/pr-head",
            timeout=GIT_FETCH_TIMEOUT_S,
        )
        main_tip = self._rev_parse("refs/gate/base")
        fetched_head = self._rev_parse("refs/gate/pr-head")
        if fetched_head.lower() != head.lower():
            raise pr_pipeline.PipelineError(
                f"PR head moved during the gate run: GitHub reported {head[:10]}, origin "
                f"has {fetched_head[:10]} at refs/pull/{pr_number}/head — rerun the gate "
                f"against the new head (CI must be green on the head that merges)"
            )
        ancestor = self._git("merge-base", "--is-ancestor", main_tip, fetched_head,
                             ok_rc=(0, 1))
        reviewed_base = self._git("merge-base", main_tip, fetched_head).stdout.strip()
        if not _HEAD_SHA_OK.match(reviewed_base):
            raise pr_pipeline.PipelineError(
                f"merge-base of {main_tip[:10]} and {fetched_head[:10]} answered "
                f"{reviewed_base!r}: unrelated histories cannot be merge-gated"
            )
        return DriftVerdict(
            ancestor=ancestor.returncode == 0, main_tip=main_tip, reviewed_base=reviewed_base
        )

    def _assert_checkout_of(self, repo: str) -> None:
        """The probe must run over a clone of the PR's repo — the wrong origin would
        judge the wrong main, and a wrong GO is the exact failure this gate exists to
        prevent. The URL comes from plumbing ``git config --get`` — the CONFIGURED value,
        immune to local ``url.<base>.insteadOf`` rewrites that ``git remote get-url``
        applies and reports back mangled (measured, card t_a4978d29 test scene). The slug
        is parsed by the same helper ``pr_pipeline.resolve_repo`` uses, so both answers
        speak ``owner/name``. All through the ``run`` seam: hermetic for offline tests."""
        proc = self._git("config", "--get", "remote.origin.url")
        slug = pr_pipeline._slug_from_url(proc.stdout or "")
        if slug is None:
            raise pr_pipeline.PipelineError(
                f"the checkout at {self._dir!r} has no GitHub origin to vouch for {repo} "
                f"(remote.origin.url {proc.stdout.strip()!r}) — run the gate from a "
                f"checkout of the PR's repo (--repo-dir)"
            )
        if slug.lower() != repo.lower():
            raise pr_pipeline.PipelineError(
                f"{self._dir!r} is a clone of {slug}, not {repo}: its origin's main is the "
                f"wrong main — run the gate from a checkout of the PR's repo (--repo-dir)"
            )

    def _rev_parse(self, ref: str) -> str:
        sha = self._git("rev-parse", "--verify", ref).stdout.strip()
        if not sha:
            raise pr_pipeline.PipelineError(f"git rev-parse --verify {ref} answered empty")
        return sha

    def _git(self, *args: str, timeout: float = GIT_LOCAL_TIMEOUT_S,
             ok_rc: tuple[int, ...] = (0,)) -> Any:
        proc: Any
        try:
            proc = self._run(
                ["git", "-C", self._dir, *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, timeout=timeout, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise pr_pipeline.PipelineError(
                f"git {args[0] if args else ''} failed to run in {self._dir!r}: {exc}"
            ) from exc
        if proc.returncode not in ok_rc:
            raise pr_pipeline.PipelineError(
                f"git {' '.join(args)} exited {proc.returncode} in {self._dir!r}: "
                f"{(proc.stderr or proc.stdout or '').strip()[:300]}"
            )
        return proc


def _first_line(text: Any) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0] if lines else ""


def _comment_verdict(comments: Iterable[Any], profile: str) -> VerdictSource | None:
    """The latest matching comment as a verdict source, or ``None`` when absent.

    Parsing delegates to ``pr_pipeline.verdict_from_comments`` one comment at a time
    so the tag==author contract keeps exactly one implementation; the LAST match wins,
    mirroring the full-list scan where a later verdict line overwrites earlier ones.
    """
    latest: tuple[str, Any] | None = None
    for comment in comments:
        verdict = pr_pipeline.verdict_from_comments((comment,), profile)
        if verdict is not None:
            latest = (verdict, comment)
    if latest is None:
        return None
    verdict, comment = latest
    where = f"comment {getattr(comment, 'id', '?')}"
    return VerdictSource(verdict=verdict, lane=where, location=where,
                         line=_first_line(getattr(comment, "body", "")))


def _summary_verdicts(task_sources: Any, profile: str) -> list[VerdictSource]:
    """Verdict lines on the task row — the decider seat's sanctioned transport.

    Two places (card t_fd733cdd): the card's ``result`` field, and the LATEST closed
    run whose ``profile`` equals the verdict profile — profile attribution on the run
    row is the author test, mirroring the comment-author check. Only the latest
    matching run is parsed: a reviewer's newer hand-off replaces their older one.
    """
    found: list[VerdictSource] = []
    result = getattr(task_sources, "result", None)
    verdict = pr_pipeline.verdict_from_first_line(result, profile)
    if verdict is not None:
        found.append(VerdictSource(verdict=verdict, lane="completion summary",
                                   location="the card's `result` field",
                                   line=_first_line(result)))
    latest: Any = None
    for run in getattr(task_sources, "runs", None) or ():
        if getattr(run, "profile", None) == profile:
            latest = run
    if latest is None:
        return found
    summary = getattr(latest, "summary", None)
    verdict = pr_pipeline.verdict_from_first_line(summary, profile)
    if verdict is not None:
        found.append(VerdictSource(verdict=verdict, lane="completion summary",
                                   location=f"run {getattr(latest, 'id', '?')} summary",
                                   line=_first_line(summary)))
    return found


def _conflict_reason(task_id: str, sources: list[VerdictSource]) -> str:
    detail = " but ".join(f"{s.location} says {s.verdict!r} (first line {s.line!r})"
                          for s in sources)
    return (f"verdict conflict on card {task_id}: {detail} — the verdict records "
            f"disagree: ops does not merge until the decider reconciles them so every "
            f"lane carries the same call")


def _verdict_lane(task_id: str, profile: str, comments: Iterable[Any],
                  task_sources: Any) -> tuple[list[str], list[str]]:
    """Evidence lines + 0-or-1 refusal reason for rule 1 (the verdict lane).

    A ``go`` from either lane is a go; two records that DISAGREE refuse (card
    t_fd733cdd). With no verdict anywhere the legacy evidence line and refusal print
    byte-identically — the no-verdict message is quoted in ops runbooks.
    """
    comment_src = _comment_verdict(comments, profile)
    found = ([comment_src] if comment_src else []) + _summary_verdicts(task_sources, profile)
    if not found:
        return ([f"card {task_id}: latest {profile} verdict = None"],
                [_NO_VERDICT_REASON.format(task_id=task_id, profile=profile)])
    evidence: list[str] = []
    seen: set[tuple[str, str]] = set()
    for src in found:
        if (src.lane, src.verdict) not in seen:
            seen.add((src.lane, src.verdict))
            evidence.append(f"card {task_id}: latest {profile} verdict = {src.verdict} "
                            f"(source: {src.lane})")
    values = {src.verdict for src in found}
    if len(values) > 1:
        return evidence, [_conflict_reason(task_id, found)]
    if "go" not in values:
        return evidence, [_NOT_GO_REASON.format(verdict=found[0].verdict)]
    return evidence, []


def evaluate(
    *,
    repo: str,
    pr_number: int,
    task_id: str,
    profile: str,
    gh: Any,
    comments: Iterable[Any],
    task_sources: Any = None,
    drift: Any,
    no_ci: bool = False,
) -> Report:
    """Pure gate logic; ``gh`` is a ``pr_pipeline.GitHub`` (or test stand-in),
    ``comments`` the card's comments in ascending time order
    (``kanban_db.list_comments``), ``task_sources`` a ``TaskVerdictSources`` carrying
    the task-row hand-off facts (``None`` = not read: comment lane only), and
    ``drift`` a ``MainDriftProbe`` (or test stand-in) answering the merge-time
    main-drift rule — there is no default for ``drift`` on purpose: a gate that
    silently skips the drift probe would be the hole this closed. ``no_ci``
    marks the repo as listed in ``kanban.pr_hold.no_ci_repos`` (t_7c616cfd):
    the CI leg is then satisfied ONLY by the reviewer's BOARD attestation — a
    comment on this card authored by ``profile`` naming the head (t_02d5f3a3);
    the GitHub marker leg is read for the report but never sufficient, and
    never by the silence that replaced CI."""
    report = Report(ok=False, undecided=False)
    verdict_evidence, verdict_reasons = _verdict_lane(
        task_id, profile, comments, task_sources)
    report.evidence.extend(verdict_evidence)
    report.reasons.extend(verdict_reasons)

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

    if no_ci:
        # t_7c616cfd + t_02d5f3a3: the repo left per-PR CI. The CI leg is the
        # reviewer's BOARD attestation — a comment on THIS card authored by the
        # reviewer profile naming this head. Board authorship is profile-bound;
        # GitHub authorship is not (every fleet actor posts as elight under the
        # shared login), so the GitHub comment/review marker is printed here as
        # supplementary evidence and NEVER decides — alone it certifies nothing
        # about WHO attested. Silence on the board NEVER satisfies the leg; the
        # fail-closed posture is unchanged; only the fact being read changes.
        report.evidence.append(
            f"repo {repo} is on kanban.pr_hold.no_ci_repos: no per-PR CI — the "
            f"CI leg is the reviewer board attestation on card {task_id} at head "
            f"{head[:10]}"
        )
        attested, board_evidence = pr_pipeline.board_attestation_at_head(
            comments, head, profile)
        report.evidence.extend(board_evidence)
        try:
            gh_attested, att_evidence = gh.attestation_at_head(repo, pr_number, head)
        except pr_pipeline.PipelineError as exc:
            report.evidence.append(
                f"attestation: github marker leg UNREADABLE (supplementary only; "
                f"the board leg decides): {exc}")
        else:
            report.evidence.append(
                f"attestation: github marker leg {'PRESENT' if gh_attested else 'ABSENT'} "
                f"(supplementary only — authorship is identity-blind under the shared "
                f"elight login, never sufficient alone)")
            report.evidence.extend(f"attestation: {line}" for line in att_evidence)
        if not attested:
            report.reasons.append(
                f"no board attestation on card {task_id} for the PR's final head "
                f"{head[:10]}: this repo has no per-PR CI, and silence never "
                f"substitutes for the gate — the reviewer profile '{profile}' must "
                f"post a comment ON THIS CARD carrying the attestation marker and "
                f"naming this head sha (the evidence tails stay on the PR; the "
                f"GitHub comment/review marker alone never gates: shared-auth "
                f"authorship proves nothing), then rerun the gate"
            )
    else:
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

    _check_main_drift(report, pr=pr, repo=repo, pr_number=pr_number, probe=drift)
    if report.undecided:
        return report

    report.reasons.extend(pr_pipeline.check_rollback_section(pr.get("body") or ""))
    return _finalize(report)


def _check_main_drift(report: Report, *, pr: dict, repo: str, pr_number: int,
                      probe: Any) -> None:
    """Append the merge-time main-drift verdict (rule 4; card t_a4978d29).

    Fresh ancestry of the fetched base tip to the PR head is the only pass condition:
    only then does GitHub's merge product equal the reviewed bytes. A probe that cannot
    answer marks the report undecided — the caller returns early — because a drift check
    that skips on trouble gates nothing, exactly the doctrine this whole gate exists.
    """
    base_ref = str((pr.get("base") or {}).get("ref") or "")
    head = str((pr.get("head") or {}).get("sha") or "")
    try:
        verdict = probe.probe(repo=repo, pr_number=pr_number, base_ref=base_ref, head=head)
    except pr_pipeline.PipelineError as exc:
        report.undecided = True
        report.reasons.append(f"cannot probe main drift for {repo}#{pr_number}: {exc}")
        return
    if verdict.ancestor:
        report.evidence.append(
            f"origin/{base_ref} tip {verdict.main_tip} is an ancestor of head {head}: "
            f"the merge product equals the reviewed bytes"
        )
        return
    report.evidence.append(
        f"main drifted {verdict.reviewed_base}..{verdict.main_tip} since review"
    )
    report.reasons.append(
        f"origin/{base_ref} moved {verdict.reviewed_base}..{verdict.main_tip} past the "
        f"reviewed base, so the merge product is a base+head re-merge nobody reviewed "
        f"(receipts: hermes-reconciler#27, ops-scripts#23): fold current origin/"
        f"{base_ref} into the branch, get CI green at the new head, and get a fresh "
        f"review — pure ancestry, an overlap between the ranges never rescues a stale base"
    )


def _finalize(report: Report) -> Report:
    report.ok = bool(not report.reasons and not report.undecided)
    return report


def _board_comments(board: str | None, task_id: str) -> list[Any]:
    """The card's comments via the board's own DB seam (ascending time order)."""
    from hermes_cli import kanban_db, kanban_db_connect  # late: keeps --help/tests DB-free

    with kanban_db_connect.connect_closing(board=board) as conn:
        return list(kanban_db.list_comments(conn, task_id))


def _board_task_verdicts(board: str | None, task_id: str) -> TaskVerdictSources:
    """The card's ``result`` field and its CLOSED runs via the board's own DB seam —
    the same ``connect_closing`` + ``kanban_db`` read path as :func:`_board_comments`
    (one more read through the same door, no new I/O path; card t_fd733cdd)."""
    from hermes_cli import kanban_db, kanban_db_connect  # late: keeps --help/tests DB-free

    with kanban_db_connect.connect_closing(board=board) as conn:
        task = kanban_db.get_task(conn, task_id)
        runs = tuple(kanban_db.list_runs(conn, task_id, include_active=False))
    return TaskVerdictSources(result=task.result if task is not None else None, runs=runs)


def main(argv: list[str] | None = None, *, gh: Any = None,
         comments_fn: Callable[[str | None, str], Iterable[Any]] | None = None,
         task_fn: Callable[[str | None, str], Any] | None = None,
         drift_probe: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_cli.deploy_gate",
        description="Refuse a merge unless the card says go, CI is green at the PR head "
                    "(or, for a repo on kanban.pr_hold.no_ci_repos, the reviewer's "
                    "board attestation on this card naming the head), the PR body "
                    "carries a concrete ## Rollback "
                    "plan, and origin's base branch is still an ancestor of the PR head "
                    "(no unreviewed merge product).",
    )
    parser.add_argument("--repo", help="owner/name (default: resolve from CI env or origin)")
    parser.add_argument("--pr", type=int, required=True, help="pull request number to merge")
    parser.add_argument("--task", required=True, help="kanban card id carrying the go verdict")
    parser.add_argument("--board", help="kanban board slug (default: this profile's pinned board)")
    parser.add_argument("--repo-dir", default=".",
                        help="checkout of the PR's repo used to fetch origin and probe main "
                             "drift (default: the current directory — cd into the checkout)")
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
    read_task = task_fn if task_fn is not None else _board_task_verdicts
    probe = drift_probe if drift_probe is not None else MainDriftProbe(repo_dir=args.repo_dir)
    try:
        comments = list(read_comments(args.board, args.task))
        task_sources = read_task(args.board, args.task)
    except Exception as exc:  # health: allow BLE001 -- fail-closed seam: ANY board read failure must land on UNDECIDED (exit 3), never a traceback that an operator might read as "just rerun it"
        print(f"[gate] UNDECIDED: cannot read card {args.task} verdict sources: {exc}")
        return EXIT_UNDECIDED

    report = evaluate(
        repo=repo, pr_number=args.pr, task_id=args.task,
        profile=args.reviewer_profile, gh=github, comments=comments,
        task_sources=task_sources, drift=probe,
        no_ci=pr_pipeline.is_no_ci_repo(repo),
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
