# house: t_c5701324 — pre-merge deploy gate: no go verdict / no green CI at head = no merge
# house: t_7c616cfd — no-CI repos satisfy the CI leg only by reviewer attestation at head, never by silence
# house: t_35134d0b — verdict signers include the card's recorded reviewer, never the card's own actor (Evan 2026-12-14: ops reviews changelog cards)
# house: t_35f5c36c — no-CI repos: drift leg proves the merge product (git merge-tree) instead of demanding main never moved (Evan ruling 2026-12-18 on t_0b3e437c)
"""Pre-merge gate for the deployer seat (card t_c5701324, docs/ops/deploy-runbook.md).

The board hand-off (reviewer posts ``[<profile>] VERDICT: go`` then reassigns the card to
``ops``) makes the ops worker the merge authority. Before it touches the merge button it runs
this command, which refuses — in writing, with evidence — unless all four hold:

1. the card's latest verdict, authored by a SIGNER profile, is ``go``. BOTH sanctioned
   transports are read: ``[<profile>] VERDICT: go`` comments, and the decider seat's
   ``kanban_complete`` summary — the card's ``result`` field or the latest CLOSED run
   row whose ``profile`` is the reviewer profile (card t_23b58d2f stalled when the GO
   lived only in the completion summary). The evidence line names which lane carried
   the verdict; two lanes that disagree refuse, citing both (card t_fd733cdd).
   The SIGNERS are ``--reviewer-profile`` when passed (a full operator override),
   else the default profile PLUS the card's RECORDED reviewer — the ``reviewer`` the
   kernel books on the card's latest ``review_requested`` hand-off. Evan's ruling
   2026-12-14 made ``ops`` the reviewer of changelog cards, and a gate that read only
   the decider seat refused ops's ``[ops] VERDICT: go`` on t_5f739470 for ~15 h while
   t_29cd7cd7 shipped only via an out-of-contract flag deviation (card t_35134d0b).
   The recorded reviewer is ADMISSIBLE only when the board corroborates it as NOT
   the card's actor: a profile that closed a ``review_requested`` run on the card,
   or is positively booked as the hand-off's implementer, is the change's author —
   an authority set must not be derivable from the hand-off field the implementer
   itself passes, and ``request_review`` nulls the payload implementer exactly when
   the actor named itself reviewer, so a hand-off attributing no actor corroborates
   no reviewer (fail closed to the default signer, printed as a rejection line —
   never silent). Signers whose verdicts disagree refuse exactly like disagreeing
   lanes do, citing each author; a card with no hand-off record keeps the legacy
   single-signer rule byte-for-byte;
2. CI is green at the PR's CURRENT head commit — both GitHub CI sources are read
   and the worse wins: commit statuses (Woodpecker) AND Actions check-runs
   (Evan's standing rule: green CI on the PR's final head; a stale green does not
   survive a pushed fix; silence in both sources is never green). For a repo on
   ``kanban.pr_hold.no_ci_repos`` (t_7c616cfd — ``elight/hermes-agent`` left
   per-PR CI) this leg is the reviewer attestation at head instead: review
   activity plus an attestation body naming the CURRENT head sha; absence and
   silence refuse exactly like a missing green check;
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
   EXCEPTION (Evan's ruling 2026-12-18, card t_0b3e437c; implementation t_35f5c36c): for a
   repo on ``kanban.pr_hold.no_ci_repos`` — where per-PR CI never runs and rule 2 is already
   the reviewer attestation pinned to the exact head sha — a drifted base is PROVEN, not
   presumed, instead of refused outright. ``git merge-tree`` computes the real merge product
   (no working tree is touched); the merge passes only when all three hold: (a) it merges
   with no conflicts; (b) the change the product lands versus the fresh base tip covers
   EXACTLY the reviewed PR's own files — if new main commits touch a file the PR also
   touches, refuse and force a re-fold, same as the ancestry rule; (c) those files in the
   product are byte-for-byte the blobs of the attested head the reviewer signed off on.
   A CI repo keeps the ancestry rule byte-for-byte; the no-CI list resolves through the
   same ``pr_pipeline.is_no_ci_repo`` seam the CI leg uses, so the drift leg routes
   identically from any HERMES_HOME (see t_92a20bb1's base-home reader).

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
DEFAULT_REVIEWER_PROFILE = "principal-engineer"  # the decider seat: the fallback signer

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
    (``kanban_db.list_runs(conn, task_id, include_active=False)``) — an open run's
    summary is not a hand-off yet. Built by ``_board_task_verdicts``; tests pass a
    stand-in. ``recorded_reviewer`` is the ``reviewer`` booked on the card's latest
    ``review_requested`` hand-off — the card's ACTUAL reviewer (card t_35134d0b:
    Evan's ruling 2026-12-14 moved changelog-card review to ``ops``), ``None`` when
    the card carries no readable hand-off record: legacy single-signer behaviour.
    ``recorded_implementer`` is the ``implementer`` booked on that SAME hand-off:
    positively present exactly when the kernel saw an actor distinct from the
    reviewer (``request_review`` nulls it when they are equal), so together with
    ``runs`` it is the admissibility evidence that the recorded reviewer is not
    the change's own author (round-2 finding 1, card t_35134d0b).
    """

    result: str | None = None
    runs: tuple[Any, ...] = ()
    recorded_reviewer: str | None = None
    recorded_implementer: str | None = None


@dataclass(frozen=True)
class VerdictSource:
    """One verdict record found on the card: the value plus where it lives.

    ``lane`` labels the evidence line (``comment 6137`` / ``completion summary``);
    ``location`` is the finer place named in a conflict refusal (``the card's
    `result` field`` / ``run 42 summary``); ``line`` is the source's first line,
    quoted verbatim in the refusal so the decider sees exactly what was parsed.
    ``profile`` is the signer whose authorship this verdict carries — cited in the
    conflict reason whenever the disagreeing records span more than one signer
    (card t_35134d0b).
    """

    verdict: str
    lane: str
    location: str
    line: str
    profile: str = ""


# Legacy refusal wording, kept byte-identical (operators and card comments quote it).
_NO_VERDICT_REASON = ("no `[...] VERDICT: go` line authored by `{profile}` on card "
                      "{task_id}: the reviewer hand-off has not happened, so there is "
                      "nothing to deploy")
_NOT_GO_REASON = "the card's latest verdict is {verdict!r}, not go: the reviewer said stop"


@dataclass(frozen=True)
class MergeProductVerdict:
    """One merge-product proof answer (card t_35f5c36c, Evan's ruling on t_0b3e437c).

    File lists are sorted tuples of repo-relative paths. ``clean`` is git's own
    three-way answer from ``merge-tree --write-tree``; ``product_tree`` is the oid of
    the tree that merge wrote — the exact tree a merge would ship. ``pr_files`` are
    the files the reviewed PR changes versus the reviewed base; ``main_moved_files``
    the files the new main commits change over that same base; ``landed_files`` what
    the product tree changes versus the fresh base tip; ``mismatched_files`` the
    PR-owned paths whose object differs between the reviewed head and the product
    tree (the byte-for-byte leg). ``conflict_detail`` quotes merge-tree's own report
    when ``clean`` is False. Built by ``MainDriftProbe._merge_product``; tests pass a
    stand-in.
    """

    clean: bool = True
    product_tree: str = ""
    conflict_detail: str = ""
    pr_files: tuple[str, ...] = ()
    main_moved_files: tuple[str, ...] = ()
    landed_files: tuple[str, ...] = ()
    mismatched_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class DriftVerdict:
    """One main-drift probe answer.

    ``main_tip`` is the freshly fetched tip of the PR's base branch;
    ``reviewed_base`` is ``merge-base(main_tip, pr_head)`` — the last main content the
    branch already contains, i.e. the base the reviewed bytes were reviewed against.
    ``merge`` is the merge-product proof, present exactly when the caller asked for it
    (``probe(merge_product=True)``) AND the ancestry leg did not already pass — a
    drifted no-CI merge is decided by that proof, never by the bare non-ancestry fact.
    """

    ancestor: bool
    main_tip: str
    reviewed_base: str
    merge: MergeProductVerdict | None = None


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

    def probe(self, *, repo: str, pr_number: int, base_ref: str, head: str,
              merge_product: bool = False) -> DriftVerdict:
        """Is the freshly fetched ``origin/<base_ref>`` tip an ancestor of ``head``?

        ``head`` is the sha GitHub just reported; if ``refs/pull/<n>/head`` disagrees,
        the branch moved mid-run and no read-based verdict about the reviewed head holds
        — that is ``PipelineError`` (cannot decide, rerun), never a guess.
        ``merge_product=True`` additionally answers the merge-product question (card
        t_35f5c36c) whenever the ancestry leg did NOT pass — the drifted no-CI merge is
        decided by that proof. An ancestor already equals the reviewed bytes, so the
        proof is not computed and the evidence stays byte-identical to the ancestry leg.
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
        merge: MergeProductVerdict | None = None
        if merge_product and ancestor.returncode != 0:
            merge = self._merge_product(main_tip=main_tip, reviewed_base=reviewed_base,
                                        reviewed_head=fetched_head)
        return DriftVerdict(
            ancestor=ancestor.returncode == 0, main_tip=main_tip,
            reviewed_base=reviewed_base, merge=merge,
        )

    def _merge_product(self, *, main_tip: str, reviewed_base: str,
                       reviewed_head: str) -> MergeProductVerdict:
        """What merging the reviewed head onto the fresh base tip would actually land
        (card t_35f5c36c, Evan's ruling on t_0b3e437c). ``git merge-tree --write-tree``
        performs the real three-way merge in the object store: no working tree and no
        index are touched; the only writes are the resulting unreachable tree objects,
        which gc reclaims. The facts gathered here feed the pure pass/refuse decision
        in :func:`_no_ci_merge_product_verdict`; any git that cannot answer raises
        ``PipelineError`` (undecided), never a guessed pass. A git too old for
        ``--write-tree`` exits non-zero here and lands on undecided — a proof that
        cannot run gates nothing, same doctrine as the fetch leg.
        """
        proc = self._git("merge-tree", "--write-tree", main_tip, reviewed_head,
                         ok_rc=(0, 1))
        head_, _, rest = proc.stdout.partition("\n")
        tree = head_.strip()
        if not _HEAD_SHA_OK.match(tree):
            raise pr_pipeline.PipelineError(
                f"git merge-tree --write-tree answered {tree!r} where the product tree "
                f"oid belongs: cannot prove the merge product for {main_tip[:10]} x "
                f"{reviewed_head[:10]} — rerun the gate"
            )
        pr_files = self._name_only_paths(reviewed_base, reviewed_head)
        return MergeProductVerdict(
            clean=proc.returncode == 0,
            product_tree=tree,
            conflict_detail=rest.strip()[:300],
            pr_files=pr_files,
            main_moved_files=self._name_only_paths(reviewed_base, main_tip),
            landed_files=self._name_only_paths(main_tip, tree),
            mismatched_files=self._blob_mismatches(reviewed_head, tree, pr_files),
        )

    def _name_only_paths(self, base: str, tip: str) -> tuple[str, ...]:
        """Repo-relative paths the diff between two revs touches. ``-z`` keeps any
        path byte-exact (no quoting to undo); ``--no-renames`` reports a rename as
        delete+add so a rename on main still appears under its OLD path — otherwise
        the overlap check could miss main touching a file the PR also edits."""
        proc = self._git("diff", "--name-only", "-z", "--no-renames", base, tip)
        return tuple(sorted(p for p in proc.stdout.split("\0") if p))

    def _blob_mismatches(self, reviewed_head: str, product_tree: str,
                         paths: tuple[str, ...]) -> tuple[str, ...]:
        """Paths whose object differs between the reviewed head and the product tree —
        the byte-for-byte leg, read as one ``ls-tree`` per side rather than one rev-parse
        per file. A path absent on both sides (the PR deleted it and main never touched
        it) matches; anything else is drift inside the reviewed scope."""
        if not paths:
            return ()
        at_head = self._ls_tree_paths(reviewed_head, paths)
        at_product = self._ls_tree_paths(product_tree, paths)
        return tuple(sorted(p for p in paths if at_head.get(p) != at_product.get(p)))

    def _ls_tree_paths(self, rev: str, paths: tuple[str, ...]) -> dict[str, str]:
        """``path -> "<type> <oid>"`` for the listed paths inside ``rev`` (blob for
        files, commit for gitlinks — either identity change counts as a difference).
        ``:(literal)`` pathspecs keep odd filenames out of glob semantics."""
        proc = self._git("-c", "core.quotePath=false", "ls-tree", "-r", rev, "--",
                         *(f":(literal){p}" for p in paths))
        found: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            meta, sep, path = line.partition("\t")
            bits = meta.split(" ")
            if sep and path and len(bits) == 3:
                found[path] = f"{bits[1]} {bits[2]}"
        return found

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
                         line=_first_line(getattr(comment, "body", "")), profile=profile)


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
                                   line=_first_line(result), profile=profile))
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
                                   line=_first_line(summary), profile=profile))
    return found


def _conflict_reason(task_id: str, sources: list[VerdictSource]) -> str:
    # Author attribution appears only when the disagreeing records span signers
    # (card t_35134d0b); a single signer's lane conflict keeps the t_fd733cdd
    # wording byte-identical.
    multi_author = len({s.profile for s in sources}) > 1

    def where(s: VerdictSource) -> str:
        return f"{s.location} by {s.profile}" if multi_author else s.location

    detail = " but ".join(f"{where(s)} says {s.verdict!r} (first line {s.line!r})"
                          for s in sources)
    return (f"verdict conflict on card {task_id}: {detail} — the verdict records "
            f"disagree: ops does not merge until the decider reconciles them so every "
            f"lane carries the same call")


def _verdict_lane(task_id: str, profile: str, comments: Iterable[Any],
                  task_sources: Any,
                  extra_profiles: Iterable[str] = (),
                  signer_notes: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """Evidence lines + 0-or-1 refusal reason for rule 1 (the verdict lane).

    A ``go`` from any signer over either lane is a go; records that DISAGREE refuse
    (card t_fd733cdd, extended across signers by card t_35134d0b). ``extra_profiles``
    carries the card's recorded reviewer — the profile the kernel booked on the
    ``review_requested`` hand-off — when it differs from the default signer (Evan's
    ruling 2026-12-14: ops reviews changelog cards). ``signer_notes`` are the
    admissibility rejections main() resolved (round-2 finding 1, card t_35134d0b):
    they print as evidence BEFORE the lane so a self-signing refusal never reads
    as "the reviewer forgot to post". With one signer and no verdict anywhere the
    legacy evidence line and refusal print byte-identically — the no-verdict
    message is quoted in ops runbooks.
    """
    signers = [profile] + [p for p in extra_profiles if p and p != profile]
    found: list[VerdictSource] = []
    for signer in signers:
        comment_src = _comment_verdict(comments, signer)
        if comment_src:
            found.append(comment_src)
        found.extend(_summary_verdicts(task_sources, signer))
    resolution: list[str] = list(signer_notes)
    if len(signers) > 1:
        resolution.append(
            f"card {task_id}: signer set = {', '.join(signers)} (recorded reviewer "
            f"{', '.join(repr(s) for s in signers[1:])} from the card's "
            f"review_requested hand-off)")
    if not found:
        evidence = resolution + [f"card {task_id}: latest {s} verdict = None"
                                 for s in signers]
        if len(signers) == 1:
            reason = _NO_VERDICT_REASON.format(task_id=task_id, profile=profile)
        else:
            names = " or ".join(f"`{s}`" for s in signers)
            reason = (f"no `[...] VERDICT: go` line authored by {names} on card "
                      f"{task_id}: the card's recorded reviewer is {signers[1]!r} "
                      f"and the default signer is {profile!r}; neither verdict lane "
                      f"carries a go")
        return evidence, [reason]
    evidence: list[str] = list(resolution)
    seen: set[tuple[str, str, str]] = set()
    for src in found:
        if (src.profile, src.lane, src.verdict) not in seen:
            seen.add((src.profile, src.lane, src.verdict))
            evidence.append(f"card {task_id}: latest {src.profile} verdict = {src.verdict} "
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
    extra_profiles: Iterable[str] = (),
    signer_notes: Iterable[str] = (),
) -> Report:
    """Pure gate logic; ``gh`` is a ``pr_pipeline.GitHub`` (or test stand-in),
    ``comments`` the card's comments in ascending time order
    (``kanban_db.list_comments``), ``task_sources`` a ``TaskVerdictSources`` carrying
    the task-row hand-off facts (``None`` = not read: comment lane only), and
    ``drift`` a ``MainDriftProbe`` (or test stand-in) answering the merge-time
    main-drift rule — there is no default for ``drift`` on purpose: a gate that
    silently skips the drift probe would be the hole this closed. ``no_ci``
    marks the repo as listed in ``kanban.pr_hold.no_ci_repos`` (t_7c616cfd):
    the CI leg is then satisfied ONLY by a reviewer attestation at head, never
    by the silence that replaced CI, and the drift leg proves the merge product
    on a drifted base instead of refusing it outright (t_35f5c36c, Evan's ruling
    on t_0b3e437c; every refusal cites card t_0b3e437c). ``extra_profiles`` adds
    signer profiles to
    the verdict lane beside ``profile`` — main() fills it with the card's recorded
    reviewer once it clears the admissibility guard, and ``signer_notes`` carries
    that guard's rejection lines when it did not (card t_35134d0b); empty
    iterables are the legacy single signer."""
    report = Report(ok=False, undecided=False)
    verdict_evidence, verdict_reasons = _verdict_lane(
        task_id, profile, comments, task_sources, extra_profiles, signer_notes)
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
        # t_7c616cfd: the repo left per-PR CI. The CI leg is the reviewer
        # attestation at head — silence NEVER satisfies it. The fail-closed
        # posture is unchanged; only the fact being read changes.
        report.evidence.append(
            f"repo {repo} is on kanban.pr_hold.no_ci_repos: no per-PR CI — the "
            f"CI leg is the reviewer attestation at head {head[:10]}"
        )
        try:
            attested, att_evidence = gh.attestation_at_head(repo, pr_number, head)
        except pr_pipeline.PipelineError as exc:
            report.undecided = True
            report.reasons.append(f"cannot read reviewer attestation at {head[:10]}: {exc}")
            return report
        report.evidence.extend(f"attestation: {line}" for line in att_evidence)
        if not attested:
            report.reasons.append(
                f"no reviewer attestation at the PR's final head {head[:10]}: this repo "
                "has no per-PR CI, and silence never substitutes for the gate — the "
                "reviewer must post the attestation (tests-built statement + reviewer-run "
                "targeted checks naming the head sha, software-lifecycle hermes-agent "
                "rule) AT THIS HEAD, then rerun the gate"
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

    _check_main_drift(report, pr=pr, repo=repo, pr_number=pr_number, probe=drift,
                      no_ci=no_ci)
    if report.undecided:
        return report

    report.reasons.extend(pr_pipeline.check_rollback_section(pr.get("body") or ""))
    return _finalize(report)


def _check_main_drift(report: Report, *, pr: dict, repo: str, pr_number: int,
                      probe: Any, no_ci: bool = False) -> None:
    """Append the merge-time main-drift verdict (rule 4; card t_a4978d29).

    Fresh ancestry of the fetched base tip to the PR head is the pass condition on a
    CI repo: only then does GitHub's merge product equal the reviewed bytes. On a repo
    from ``kanban.pr_hold.no_ci_repos`` a drifted base goes to the merge-product proof
    instead of an outright refusal (Evan's ruling 2026-12-18 on t_0b3e437c; see
    :func:`_no_ci_merge_product_verdict`). A probe that cannot answer marks the report
    undecided — the caller returns early — because a drift check that skips on trouble
    gates nothing, exactly the doctrine this whole gate exists.
    """
    base_ref = str((pr.get("base") or {}).get("ref") or "")
    head = str((pr.get("head") or {}).get("sha") or "")
    try:
        verdict = probe.probe(repo=repo, pr_number=pr_number, base_ref=base_ref,
                              head=head, merge_product=no_ci)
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
    if not no_ci:
        report.reasons.append(
            f"origin/{base_ref} moved {verdict.reviewed_base}..{verdict.main_tip} past the "
            f"reviewed base, so the merge product is a base+head re-merge nobody reviewed "
            f"(receipts: hermes-reconciler#27, ops-scripts#23): fold current origin/"
            f"{base_ref} into the branch, get CI green at the new head, and get a fresh "
            f"review — pure ancestry, an overlap between the ranges never rescues a stale base"
        )
        return
    merge = verdict.merge
    if merge is None:
        report.undecided = True
        report.reasons.append(
            f"cannot prove the merge product for {repo}#{pr_number}: the drift probe "
            f"returned no merge-product verdict for a drifted no-CI base — fail closed, "
            f"rerun the gate (card t_0b3e437c)"
        )
        return
    evidence, reasons = _no_ci_merge_product_verdict(
        merge, base_ref=base_ref, head=head, main_tip=verdict.main_tip,
        reviewed_base=verdict.reviewed_base)
    report.evidence.extend(evidence)
    report.reasons.extend(reasons)


# house: t_35f5c36c — the drifted-base decision on no-CI repos (ledger:
# .upstream/divergence.yaml): prove the merge product, never presume the merge product
def _no_ci_merge_product_verdict(merge: MergeProductVerdict, *, base_ref: str, head: str,
                                 main_tip: str, reviewed_base: str,
                                 ) -> tuple[list[str], list[str]]:
    """The drifted-base decision on a ``kanban.pr_hold.no_ci_repos`` repo
    (``(evidence, reasons)``, card t_35f5c36c carrying out Evan's 2026-12-18 ruling
    on t_0b3e437c).

    Four facts must all hold for the merge to ship what was reviewed: git merges the
    head onto the fresh base tip cleanly; no new main commit touches a file the PR
    owns (overlap still forces the fold + fresh review — the re-fold rule is NOT
    relaxed); versus the fresh tip the product changes exactly the PR's file set; and
    every landed object equals the attested head's object byte-for-byte. The CI leg of
    this gate already pins WHICH bytes the reviewer approved (attestation naming the
    head sha); this leg proves nothing else rides into the merge. All four hold: one
    evidence line, no reason. Any fails: reasons cite the exact files and the remedy.
    Every refusal names card t_0b3e437c so ops can trace the rule to its ruling.
    """
    overlap = sorted(set(merge.pr_files) & set(merge.main_moved_files))
    unexpected = sorted(set(merge.landed_files) - set(merge.pr_files))
    missing = sorted(set(merge.pr_files) - set(merge.landed_files))
    reasons: list[str] = []
    if not merge.clean:
        reasons.append(
            f"the reviewed head {head[:10]} does not merge cleanly into origin/"
            f"{base_ref} tip {main_tip[:10]}: git merge-tree reports conflicts "
            f"({merge.conflict_detail or 'no detail'}): fold current origin/{base_ref} "
            f"into the branch, resolve, and get a fresh review — a hand-resolved "
            f"product is bytes nobody reviewed (card t_0b3e437c)"
        )
    if overlap:
        reasons.append(
            f"origin/{base_ref} moved {reviewed_base}..{main_tip} and the new main "
            f"commits touch PR-owned files ({', '.join(overlap)}): the no-CI merge-"
            f"product exemption covers only drift that cannot alter the PR's files — "
            f"fold current origin/{base_ref} into the branch and get a fresh review "
            f"(card t_0b3e437c)"
        )
    if unexpected or missing:
        reasons.append(
            f"the merge product of {main_tip[:10]} x {head[:10]} does not land exactly "
            f"the reviewed PR's files (unexpected: {', '.join(unexpected) or 'none'}; "
            f"absent: {', '.join(missing) or 'none'}): what GitHub would merge is not "
            f"what the reviewer signed off on — refuse (card t_0b3e437c)"
        )
    if merge.mismatched_files:
        reasons.append(
            f"the merge product does not carry the reviewed bytes for "
            f"{', '.join(merge.mismatched_files)}: landed objects differ from reviewed "
            f"head {head[:10]} — refuse (card t_0b3e437c)"
        )
    if reasons:
        return [], reasons
    return ([
        f"no-CI merge-product proof: git merge-tree {main_tip[:10]} x {head[:10]} "
        f"merges clean (product tree {merge.product_tree[:10]}); versus the origin/"
        f"{base_ref} tip the product lands exactly the {len(merge.pr_files)} reviewed "
        f"file(s), every landed object byte-identical to head {head[:10]} — main moved "
        f"{reviewed_base}..{main_tip} with zero overlap onto the PR's files, so the "
        f"reviewed PR on current main is what ships (card t_0b3e437c)"
    ], [])


def _finalize(report: Report) -> Report:
    report.ok = bool(not report.reasons and not report.undecided)
    return report


def _board_comments(board: str | None, task_id: str) -> list[Any]:
    """The card's comments via the board's own DB seam (ascending time order)."""
    from hermes_cli import kanban_db, kanban_db_connect  # late: keeps --help/tests DB-free

    with kanban_db_connect.connect_closing(board=board) as conn:
        return list(kanban_db.list_comments(conn, task_id))


def _recorded_handoff(events: Iterable[Any]) -> tuple[str | None, str | None]:
    """``(reviewer, implementer)`` from the card's LATEST ``review_requested``
    hand-off (card t_35134d0b — Evan's ruling 2026-12-14: ops reviews changelog
    cards, so the decider seat alone is not the only valid signer).

    ``request_review`` books both fields inside the same write transaction that
    moves the card to ``review``, so this record exists wherever a hand-off
    happened. The newest ``review_requested`` event wins (a re-review supersedes);
    a missing record or a payload without a usable reviewer string yields
    ``(None, None)`` — the legacy single-signer rule, never a dug-up older
    hand-off and never a guess. ``implementer`` is reported only as a positively
    booked non-blank string: its ABSENCE is precisely where the record must not
    be trusted, because ``request_review`` nulls it exactly when the actor named
    itself reviewer (round-2 finding 1, card t_35134d0b) — that case is what
    :func:`_signer_admissibility`'s run leg exists to catch.
    """
    for event in reversed(list(events)):
        if getattr(event, "kind", None) != "review_requested":
            continue
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict):
            return None, None
        reviewer = payload.get("reviewer")
        if not isinstance(reviewer, str) or not reviewer.strip():
            return None, None
        implementer = payload.get("implementer")
        if not isinstance(implementer, str) or not implementer.strip():
            implementer = None
        return reviewer.strip(), implementer
    return None, None


def _handoff_actor_profiles(task_sources: TaskVerdictSources | None) -> set[str]:
    """Profiles the board ATTRIBUTES hand-off action to on this card, lowercased.

    Two facts count (round-2 finding 1, card t_35134d0b — an authority set must
    not be derivable from data the applicant controls):
    * a CLOSED run whose ``outcome`` is ``review_requested``: the transition
      closes the holding worker's run under the profile it claimed with
      (``kanban_db._end_run`` keeps the claim-time profile — the leg that still
      names the actor when a self-nomination nulls the payload);
    * a POSITIVELY booked ``implementer`` on the latest hand-off payload: present
      exactly when the kernel saw actor != reviewer.
    Blank/malformed rows are skipped, never guessed.
    """
    if task_sources is None:
        return set()
    actors: set[str] = set()
    for run in task_sources.runs or ():
        if getattr(run, "outcome", None) != "review_requested":
            continue
        profile = getattr(run, "profile", None)
        if isinstance(profile, str) and profile.strip():
            actors.add(profile.strip().lower())
    recorded_impl = task_sources.recorded_implementer
    if isinstance(recorded_impl, str) and recorded_impl.strip():
        actors.add(recorded_impl.strip().lower())
    return actors


def _signer_admissibility(task_id: str, recorded: str,
                          task_sources: TaskVerdictSources | None) -> str | None:
    """The evidence line when the recorded reviewer must NOT join the signer set;
    ``None`` when the board corroborates it as someone other than the actor.

    Fail closed both ways (round-2 finding 1, card t_35134d0b — the extra signer
    otherwise comes from a field the implementer itself passes, and a measured
    exploit run reached MERGE GO):
    * the recorded reviewer appears among the card's actors — it handed the card
      to review, so it is the change's author and can never sign its own verdict;
    * NO actor is attributed at all: the payload books no implementer and no
      closed hand-off run attributes one, which is exactly what a self-nomination
      on a never-claimed card looks like — the applicant's word corroborates
      nothing, so the record signs nothing.
    The rejection is PRINTED, never silent: ops must not read a self-signing
    refusal as "the reviewer forgot to post".
    """
    actors = _handoff_actor_profiles(task_sources)
    if recorded.strip().lower() in actors:
        return (f"card {task_id}: recorded reviewer {recorded!r} REJECTED as signer: it "
                f"acted on this card as implementer (its profile closed a "
                f"'review_requested' hand-off), and the author of a change never "
                f"signs its own verdict (card t_35134d0b)")
    if not actors:
        return (f"card {task_id}: recorded reviewer {recorded!r} REJECTED as signer: the "
                f"hand-off books no implementer and no hand-off run attributes one, "
                f"so nothing proves this reviewer is not the actor — fail closed to "
                f"the default signer (card t_35134d0b)")
    return None


def _resolve_signers(args: argparse.Namespace,
                     task_sources: TaskVerdictSources | None
                     ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Who signs rule-1 verdicts: ``(profile, extra_signers, signer_notes)``.

    An explicit ``--reviewer-profile`` is the operator's FULL override naming
    exactly one signer (byte-identical legacy behaviour; the admissibility guard
    is never consulted because the record is not read at all). Otherwise the
    default decider seat signs, PLUS the card's recorded reviewer — but only when
    the hand-off record is readable, names someone other than the default, and
    :func:`_signer_admissibility` corroborates that reviewer as not-the-actor
    (card t_35134d0b).
    """
    profile = args.reviewer_profile or DEFAULT_REVIEWER_PROFILE
    if args.reviewer_profile is not None:
        return profile, (), ()
    recorded = getattr(task_sources, "recorded_reviewer", None)
    if not recorded or recorded == profile:
        return profile, (), ()
    note = _signer_admissibility(args.task, recorded, task_sources)
    if note is not None:
        return profile, (), (note,)
    return profile, (recorded,), ()


def _board_task_verdicts(board: str | None, task_id: str) -> TaskVerdictSources:
    """The card's ``result`` field, its CLOSED runs, and its recorded-reviewer hand-off
    record via the board's own DB seam — the same ``connect_closing`` + ``kanban_db``
    read path as :func:`_board_comments` (one more read through the same door, no new
    I/O path; card t_fd733cdd; reviewer record card t_35134d0b)."""
    from hermes_cli import kanban_db, kanban_db_connect  # late: keeps --help/tests DB-free

    with kanban_db_connect.connect_closing(board=board) as conn:
        task = kanban_db.get_task(conn, task_id)
        runs = tuple(kanban_db.list_runs(conn, task_id, include_active=False))
        events = list(kanban_db.list_events(conn, task_id))
    handoff = _recorded_handoff(events)
    return TaskVerdictSources(result=task.result if task is not None else None,
                              runs=runs,
                              recorded_reviewer=handoff[0],
                              recorded_implementer=handoff[1])


def main(argv: list[str] | None = None, *, gh: Any = None,
         comments_fn: Callable[[str | None, str], Iterable[Any]] | None = None,
         task_fn: Callable[[str | None, str], Any] | None = None,
         drift_probe: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_cli.deploy_gate",
        description="Refuse a merge unless the card says go, CI is green at the PR head "
                    "(or, for a repo on kanban.pr_hold.no_ci_repos, the reviewer "
                    "attestation at head), the PR body carries a concrete ## Rollback "
                    "plan, and origin's base branch is still an ancestor of the PR head "
                    "(or, on a kanban.pr_hold.no_ci_repos repo, the drifted base's merge "
                    "product is proven clean, file-exact, and byte-identical to the "
                    "reviewed head — card t_0b3e437c).",
    )
    parser.add_argument("--repo", help="owner/name (default: resolve from CI env or origin)")
    parser.add_argument("--pr", type=int, required=True, help="pull request number to merge")
    parser.add_argument("--task", required=True, help="kanban card id carrying the go verdict")
    parser.add_argument("--board", help="kanban board slug (default: this profile's pinned board)")
    parser.add_argument("--repo-dir", default=".",
                        help="checkout of the PR's repo used to fetch origin and probe main "
                             "drift (default: the current directory — cd into the checkout)")
    parser.add_argument("--reviewer-profile", default=None,
                        help="profile whose VERDICT lines count, as a FULL override: "
                             "when passed, ONLY this profile signs. When omitted the "
                             "signers are principal-engineer PLUS the card's recorded "
                             "reviewer (the review_requested hand-off record, card "
                             "t_35134d0b) when the board corroborates it as not the "
                             "card's implementer")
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

    # Signer resolution (card t_35134d0b): an explicit --reviewer-profile is the
    # operator's full override, byte-identical to the pre-fix gate. Otherwise the
    # default decider seat signs TOGETHER WITH the profile the kernel recorded as
    # this card's reviewer — Evan's ruling 2026-12-14 put changelog-card review on
    # ops, and a decider-seat-only signer stalled t_5f739470 for ~15 h — but only
    # when the board corroborates that reviewer as NOT the card's actor: an
    # authority set may never be derivable from the hand-off field the implementer
    # itself passes (round-2 finding 1; _resolve_signers refuses self-nominations
    # and prints the rejection rather than going silent).
    profile, extra_signers, signer_notes = _resolve_signers(args, task_sources)

    report = evaluate(
        repo=repo, pr_number=args.pr, task_id=args.task,
        profile=profile, gh=github, comments=comments,
        task_sources=task_sources, drift=probe,
        no_ci=pr_pipeline.is_no_ci_repo(repo),
        extra_profiles=extra_signers, signer_notes=signer_notes,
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
