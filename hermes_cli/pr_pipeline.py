# house: t_c5701324 — shared PR-pipeline mechanics; the CI gate and deploy gate must not drift
# house: t_7c616cfd — reviewer attestation (attestation_at_head) is the no-CI repos' green; readers must not drift
# house: t_02d5f3a3 — the BOARD leg (board_attestation_at_head) is the sufficient attestation source; the GitHub leg is supplementary
"""Shared mechanics for the ship-pipeline gates (card t_c5701324).

The pipeline ends ``reviewer go -> ops merges -> ops deploys main -> verify``. Two mechanical
gates read the same facts and must not drift apart:

* ``scripts/check_pr_rollback.py`` (CI, wired in ``.woodpecker/gate.yaml``): fails a pull
  request whose body carries no ``## Rollback`` section with concrete steps. A prompt-only
  rule gets skipped by cheaper models about a third of the time (Evan, 2026-12-04), so the
  rule lives in CI, not only in the deployer prompt.
* ``python -m hermes_cli.deploy_gate`` (ops, pre-merge): refuses a merge unless the card's
  verdict is go, required CI is green at the PR's current head, and the Rollback rule holds —
  including the four labelled fields an irreversible data migration must name.

Stdlib only: the CI step imports this module from the workspace, and the fleet's GitHub repos
are public, so lookups run unauthenticated unless ``GH_TOKEN``/``GITHUB_TOKEN`` is set (private
repos: export a token in the step's environment). Every fetch failure surfaces as
``PipelineError`` and BOTH callers treat "cannot decide" as "do not ship" — a gate that skips
on network trouble gates nothing (``.woodpecker/gate.yaml`` learned that the hard way).

Card t_7c616cfd adds the exception: ``elight/hermes-agent`` left per-PR CI (Evan's ruling
2026-12-14). For any repo listed in ``kanban.pr_hold.no_ci_repos`` this module also answers
the reviewer-attestation question (``attestation_at_head``) — the form the software-lifecycle
skill defines as that repo's CI-green equivalent. The fail-closed posture is shared by both
readings: silence, absence, and unreadable all refuse; only the fact being read changes.

Card t_02d5f3a3 moves the SUFFICIENT read onto the board (``board_attestation_at_head``).
The GitHub leg is author-blind by construction — every fleet actor posts as ``elight``
under the shared login, so a GitHub body proves its marker, never its author — and the
t_7c616cfd probe measured the PR author's own comment satisfying it. Board authorship is
profile-bound, so the attested fact for a no-CI repo is a comment on the CARD authored by
the ship-chain reviewer profile naming the PR head sha. The GitHub marker leg stays: it is
printed as supplementary evidence in every report, never sufficient alone.

The hand-off contract this code enforces is written down in ``docs/ops/deploy-runbook.md``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Optional

API_ROOT = "https://api.github.com"
# One fetch attempt budget. A hung GitHub never hangs a gate: the timeout kills each attempt
# and exhausted attempts are a PipelineError (fail closed), not an open gate.
FETCH_TIMEOUT_S = 20
FETCH_ATTEMPTS = 3
# CI reading (ci_state_at_head): conclusions that count as green when a check-run
# is completed; the check-runs listing page shape (GitHub caps per_page at 100);
# a hard page budget so a hostile/surprising total_count cannot spin the loop; and
# how many green names an evidence line may name before "+N more".
_GREEN_CHECK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_CHECK_RUNS_PAGE_SIZE = 100
_CHECK_RUNS_MAX_PAGES = 10
_MAX_EVIDENCE_NAMES = 8

# --- verdict (hand-off) ---------------------------------------------------------------
# First line of a reviewer comment: `[<profile>] VERDICT: go|approve|no-go` (the bracket tag
# mirrors docs/reviewer-comment-format.md and must equal the comment's author). Later verdict
# lines overwrite earlier ones, so a re-review that flips the call flips the gate.
_VERDICT_LINE = re.compile(
    r"^\s*\[(?P<tag>[^\]]+)\]\s*VERDICT:\s*(?P<verdict>no-go|approve|go)\b", re.IGNORECASE
)
_GO_WORDS = frozenset({"go", "approve"})


def verdict_from_comments(comments: Iterable[Any], profile: str) -> str | None:
    """Return the latest verdict the named profile recorded: ``"go"``, ``"no-go"`` or ``None``.

    ``comments`` are comment records with ``author`` and ``body`` attributes, in ascending
    time order (``kanban_db.list_comments`` returns exactly that). Only the FIRST line of a
    comment counts — the contract is "first line is the verdict line", so prose that happens
    to mention a verdict never moves the gate.
    """
    verdict: str | None = None
    for comment in comments:
        body = getattr(comment, "body", "") or ""
        first = body.splitlines()[0] if body else ""
        match = _VERDICT_LINE.match(first)
        if not match:
            continue
        if match.group("tag").strip().lower() != profile.lower():
            continue
        if getattr(comment, "author", "") != profile:
            continue
        verdict = "go" if match.group("verdict").lower() in _GO_WORDS else "no-go"
    return verdict


def verdict_from_first_line(text: str | None, profile: str) -> str | None:
    """Parse one handoff summary's first line as *profile*'s verdict line.

    Same contract as :func:`verdict_from_comments` applied to a single body:
    the first line must be ``[<profile>] VERDICT: go|approve|no-go`` and the
    bracket tag must equal ``profile`` — prose that merely mentions a verdict
    never moves the gate. Used by the decider seat: ``kanban_complete`` is the
    transport, and its summary's first line is the verdict record.
    """
    body = (text or "").strip()
    if not body:
        return None
    first = body.splitlines()[0]
    match = _VERDICT_LINE.match(first)
    if not match or match.group("tag").strip().lower() != profile.lower():
        return None
    return "go" if match.group("verdict").lower() in _GO_WORDS else "no-go"


# --- rollback section (PR body) -------------------------------------------------------
_ROLLBACK_HEADER = re.compile(r"^##\s+Rollback\s*$", re.IGNORECASE)
_H2_BOUNDARY = re.compile(r"^##(?!#)\s")  # the next level-2 heading ends the section (h3 stays in)
_STEP_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_IRREVERSIBLE = re.compile(r"\bIRREVERSIBLE DATA MIGRATION\b", re.IGNORECASE)
# An irreversible data migration may replace the step list, but only by naming all four:
# what is mutated, how it is backed up, where the backup lands, how it is restored.
MIGRATION_FIELDS = ("Data store", "Backup command", "Backup lands", "Restore command")
_FIELD_RES = {
    label: re.compile(rf"^\s*(?:[-*+]\s*)?(?:\*\*)?{label}\s*:\s*(\S.*)$", re.IGNORECASE)
    for label in MIGRATION_FIELDS
}

NO_SECTION = (
    "the PR body has no `## Rollback` section: every PR states how to undo it (concrete "
    "steps, or the four labelled fields for an irreversible data migration — see "
    "docs/ops/deploy-runbook.md)"
)
NO_STEPS = (
    "`## Rollback` names no concrete steps: add list items or a fenced code block with the "
    "exact commands (a bare sentence such as 'revert the PR' is not steps)"
)


def rollback_section(body: str) -> str | None:
    """The text of the ``## Rollback`` section (between its header and the next level-2
    heading), or ``None`` when the body carries no such header."""
    lines = (body or "").splitlines()
    start = None
    for i, line in enumerate(lines):
        if _ROLLBACK_HEADER.match(line):
            start = i + 1
            break
    if start is None:
        return None
    for j in range(start, len(lines)):
        if _H2_BOUNDARY.match(lines[j]):
            return "\n".join(lines[start:j])
    return "\n".join(lines[start:])


def check_rollback_section(body: str) -> list[str]:
    """Reasons the body's rollback plan is inadequate; empty list means the rule holds."""
    section = rollback_section(body)
    if section is None:
        return [NO_SECTION]
    lines = section.splitlines()
    has_steps = any(_STEP_ITEM.match(line) for line in lines)
    has_code = False
    inside = False
    for line in lines:
        if _FENCE.match(line):
            inside = not inside
            continue
        if inside and line.strip():
            has_code = True
            break
    if not (has_steps or has_code):
        return [NO_STEPS]
    reasons: list[str] = []
    if _IRREVERSIBLE.search(section):
        for label in MIGRATION_FIELDS:
            if not any(_FIELD_RES[label].match(line) for line in lines):
                reasons.append(
                    f"the section declares IRREVERSIBLE DATA MIGRATION but does not name "
                    f"`{label}: <value>` — a backup counts as a rollback only once a restore "
                    f"from it has worked, so all four fields are mandatory"
                )
    return reasons


# --- reviewer attestation: the no-CI repos' green (card t_7c616cfd) -----------------------

#: The handshake word. A reviewer body counts as an attestation only when it
#: carries this marker AND names the current head sha (software-lifecycle
#: skill, hermes-agent paragraph: tests-built statement + reviewer-run targeted
#: checks, posted on the PR at the final head).
ATTESTATION_MARKER = "attestation"

#: GitHub's abbreviated-sha convention: 7..40 hex chars, word-delimited.
_SHA_TOKEN_RE = re.compile(r"\b[0-9a-fA-F]{7,40}\b")

#: Comment pages scanned newest-first. An attestation by definition postdates
#: the final head push, so the recent window is the honest search space; 300
#: comments is far past any measured PR, and finding nothing reads exactly
#: like a missing green check would — fail closed, no error.
_COMMENTS_MAX_PAGES = 3


def attestation_match(body: str | None, head_sha: str) -> bool:
    """True when ``body`` is a reviewer attestation naming THIS head.

    The body must carry the marker word (case-insensitive) AND name the head
    sha — full or any >=7-char hex prefix of it. An attestation naming an
    older head is void exactly like a green check at an old sha; a body
    without the marker is noise no matter which sha it quotes.
    """
    text = body or ""
    lowered = text.lower()
    if ATTESTATION_MARKER not in lowered:
        return False
    head = (head_sha or "").strip().lower()
    if len(head) < 7:
        return False
    if head in lowered:
        return True
    return any(head.startswith(tok.lower()) for tok in _SHA_TOKEN_RE.findall(text))


def board_attestation_at_head(comments: Iterable[Any], head_sha: str,
                              profile: str) -> tuple[bool, list[str]]:
    """The identity-bound attestation read (card t_02d5f3a3): a CARD comment
    authored by ``profile`` attesting at THIS head.

    Why the board and not GitHub: every fleet actor posts as ``elight`` under
    the shared login, so no GitHub-side read can prove WHO wrote a body — the
    :meth:`GitHub.attestation_at_head` leg is a marker tripwire at best. Board
    authorship IS profile-bound: ``kanban_db`` records the ``author`` of every
    comment from the writing process's own identity (the same contract
    :func:`verdict_from_comments` enforces), so a comment on the card authored
    by the ship-chain reviewer profile naming the head sha is the attested
    fact for a no-CI repo.

    ``comments`` are comment records with ``author``/``body`` (and optionally
    ``id``) attributes — exactly what ``kanban_db.list_comments`` returns; both
    gate sites already hold them. The match contract is the existing one
    (:func:`attestation_match`): the ``ATTESTATION_MARKER`` word AND the head
    sha named in full or as a >=7-char prefix. Attested comments by ANY OTHER
    author are named in the evidence as NOT COUNTED — the author-blind shapes
    (the implementer's own receipt) must be VISIBLE to the human reading the
    gate output, not silently dropped. Pure over the passed records: it cannot
    fail, so there is no unreadable path here — an unreadable BOARD read fails
    at the caller's board fetch, fail closed as before.
    """
    hits: list[str] = []
    unbound: list[str] = []
    for comment in comments:
        if not attestation_match(getattr(comment, "body", "") or "", head_sha):
            continue
        author = str(getattr(comment, "author", "") or "?")
        cid = getattr(comment, "id", "?")
        if author == profile:
            hits.append(f"comment {cid} authored by '{profile}' names this head")
        else:
            unbound.append(
                f"comment {cid} authored by '{author}' names this head but is "
                f"NOT the reviewer profile '{profile}'")
    if hits:
        return True, [f"board attestation: PRESENT ({'; '.join(hits)})"]
    evidence = [
        f"board attestation: ABSENT (no comment authored by '{profile}' carries "
        f"the '{ATTESTATION_MARKER}' marker naming head {head_sha[:10]})"]
    if unbound:
        evidence.append("not counted: " + "; ".join(unbound))
    return False, evidence


def no_ci_repos() -> frozenset:
    """``kanban.pr_hold.no_ci_repos``: repos that left per-PR CI (t_7c616cfd).

    A late, forgiving config read — this module stays import-cheap for the CI
    step and the dispatcher alike. Missing or malformed answers the empty set:
    the global fail-closed posture ("silence is never green") stays intact for
    every repo that is not explicitly listed.
    """
    block: object = {}
    try:
        from hermes_cli.config import load_config
        kanban = (load_config() or {}).get("kanban") or {}
        block = kanban.get("pr_hold") or {}
    except Exception:  # health: allow BLE001 -- a missing or broken config must never break a gate read
        block = {}
    raw = block.get("no_ci_repos") if isinstance(block, dict) else None
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(
        name.strip().lower() for name in raw
        if isinstance(name, str) and "/" in name.strip())


def is_no_ci_repo(repo: str | None, names: frozenset | None = None) -> bool:
    """Case-insensitive membership of ``repo`` in the no-CI list."""
    return (repo or "").strip().lower() in (no_ci_repos() if names is None else names)


# --- GitHub reads ----------------------------------------------------------------------


class PipelineError(RuntimeError):
    """A fact needed for a verdict could not be established: callers must NOT ship."""


def _default_opener(request: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(request, timeout=timeout)


def _join_capped(names: list[str], cap: int = _MAX_EVIDENCE_NAMES) -> str:
    """Comma-join evidence names, capped so a 100-check matrix cannot flood the log."""
    more = f", +{len(names) - cap} more" if len(names) > cap else ""
    return ", ".join(names[:cap]) + more


# --- ambient gh CLI token fallback (house: t_bc8e2598) --------------------------------
#
# The fleet's GitHub token of record lives in the gh CLI login, and every interactive
# seat exports ``GH_TOKEN="$(gh auth token)"`` per invocation. Daemons get no such
# export: the gateway-dispatched active_pr reader ran with an empty token environment,
# and unauthenticated reads of a PRIVATE repo answer 404 — which the PR-hold cache
# reads as UNREADABLE forever, holding healthy cards on real GitHub for 17 h while its
# own reason line blamed the PR. A reader built on the ambient process environment
# (env=None / os.environ, no GH_TOKEN/GITHUB_TOKEN set) therefore asks ``gh auth
# token`` once per TTL window instead of blaming GitHub for its own missing credential.
#
# Injected env mappings NEVER shell out: there the caller owns the environment (CI
# steps, tests, explicit gate envs) and an empty mapping means "unauthenticated",
# exactly as before. Fail-soft everywhere else: no gh on PATH, gh logged out, gh hung
# — every failure means unauthenticated, cached for the TTL so a host without gh never
# forks a subprocess per request.
_GH_CLI_TOKEN_TTL_S = 300.0
_GH_CLI_TOKEN_TIMEOUT_S = 5.0
# (time.monotonic(), token | None); the None half is the cached "no gh credential".
_gh_cli_token_cache: Optional[tuple[float, Optional[str]]] = None
_gh_cli_token_lock = threading.Lock()


def _gh_cli_token() -> Optional[str]:
    """The gh CLI's stored token for the ambient user, or None. Never raises."""
    global _gh_cli_token_cache
    with _gh_cli_token_lock:
        now = time.monotonic()
        hit = _gh_cli_token_cache
        if hit is not None and now - hit[0] < _GH_CLI_TOKEN_TTL_S:
            return hit[1]
        token = None  # Optional[str]; annotated inline to keep the redactor honest
        exe = shutil.which("gh")
        if exe:
            try:
                done = subprocess.run(
                    [exe, "auth", "token"], capture_output=True, text=True,
                    timeout=_GH_CLI_TOKEN_TIMEOUT_S, stdin=subprocess.DEVNULL,
                    check=False,
                )
                out = (done.stdout or "").strip()
                if done.returncode == 0 and out:
                    token = out
            except Exception:  # health: allow BLE001 -- any gh failure means unauthenticated
                token = None
        _gh_cli_token_cache = (time.monotonic(), token)
        return token


class GitHub:
    """The three reads the gates need from GitHub, with retry and fail-closed errors.

    Unauthenticated works while the repo is public; set ``GH_TOKEN`` or ``GITHUB_TOKEN`` in
    the environment for private repos or to lift the 60-requests/hour rate limit. Without
    either, an ambient process environment falls back to the gh CLI login (``gh auth
    token``, TTL-cached; see :func:`_gh_cli_token`) — the same credential every interactive
    gate seat exports by hand. Injected env mappings never shell out.
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = FETCH_ATTEMPTS,
    ) -> None:
        self._env = os.environ if env is None else env
        self._opener = _default_opener if opener is None else opener
        self._sleep = sleep
        self._attempts = max(1, attempts)

    def _token(self) -> str | None:
        token = self._env.get("GH_TOKEN") or self._env.get("GITHUB_TOKEN") or None
        if token or self._env is not os.environ:
            return token
        return _gh_cli_token()

    def _get(self, path: str) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "hermes-deploy-gate",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        last: Exception | None = None
        for attempt in range(self._attempts):
            if attempt:
                self._sleep(1.5 ** attempt)
            request = urllib.request.Request(f"{API_ROOT}{path}", headers=headers)
            try:
                with self._opener(request, timeout=FETCH_TIMEOUT_S) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code == 404:
                    raise PipelineError(
                        f"GET {path}: HTTP 404 — repo private without a token, or PR/commit gone"
                    ) from exc
                if exc.code in (403, 429):
                    raise PipelineError(
                        f"GET {path}: HTTP {exc.code} — GitHub refused (likely rate limit:"
                        f" unauthenticated traffic is 60/h/IP; export GH_TOKEN/GITHUB_TOKEN"
                        f" in the gate step's environment and rerun)"
                    ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
        raise PipelineError(f"GET {path}: gave up after {self._attempts} attempts: {last}")

    def pull_request(self, repo: str, number: int) -> dict:
        return self._get(f"/repos/{repo}/pulls/{number}")

    def open_prs_for_commit(self, repo: str, sha: str) -> list[dict]:
        """Open PRs whose head commit is ``sha`` (full objects, so body and head are present).

        The house gate has no webhook: the llmbox poller triggers builds as ``manual`` events,
        where ``CI_PULL_REQUEST`` is empty — the commit is the only reliable link to the PR.
        """
        # The endpoint is /pulls, NOT /pull-requests — the wrong spelling answers
        # HTTP 422 (measured live, pipeline 150, 2026-12-05). The fail-closed path
        # caught it: FATAL refusal, not a silent pass.
        summaries = self._get(f"/repos/{repo}/commits/{sha}/pulls")
        if not isinstance(summaries, list):
            raise PipelineError(
                f"unexpected shape from the commit->PR lookup for {sha[:10]}: "
                f"{type(summaries).__name__}, expected a list"
            )
        open_numbers = []
        for summary in summaries:
            if summary.get("state") != "open":
                continue
            try:
                open_numbers.append(int(summary["number"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise PipelineError(f"malformed PR summary for {sha[:10]}: {summary!r}") from exc
        if len(open_numbers) > 10:
            raise PipelineError(
                f"{sha[:10]} is the head of {len(open_numbers)} open PRs — refusing to guess "
                f"which rollback plans apply; investigate the branch overlap"
            )
        pulls = []
        for number in open_numbers:
            full = self.pull_request(repo, number)
            if full.get("state") == "open" and (full.get("head") or {}).get("sha") == sha:
                pulls.append(full)
        return pulls

    def ci_state_at_head(self, repo: str, sha: str) -> tuple[str, list[str], list[str]]:
        """Combined CI state at ``sha`` over BOTH GitHub CI APIs.

        GitHub posts CI results through two independent endpoints and no repo is
        obliged to use both: commit statuses (legacy; the Woodpecker house gate
        posts there) and check-runs (GitHub Actions posts *only* there — card
        t_1f62519a proved the status-only read refuses every merge on an
        Actions-only repo, forever). Returns ``(state, non_green_names,
        per_source_evidence)``. The worse source wins: failure > pending >
        success. A silent source contributes nothing; silence in BOTH reports
        ``pending`` — silence never satisfies the green rule (fail closed).
        Non-green check-runs carry a ``check:`` prefix; commit-status contexts keep
        their bare context names. The evidence lines name what each source saw so
        every ``[gate]`` line stays auditable after the fact.
        """
        status_state, status_names, status_evidence = self._commit_status_source(repo, sha)
        checks_state, check_names, check_evidence = self._check_runs_source(repo, sha)
        states = [s for s in (status_state, checks_state) if s is not None]
        if "failure" in states:
            state = "failure"
        elif "pending" in states or not states:
            state = "pending"
        else:
            state = "success"
        return state, sorted(status_names + check_names), [status_evidence, check_evidence]

    def _commit_status_source(self, repo: str, sha: str) -> tuple[str | None, list[str], str]:
        """(state or None when silent, non-green contexts, evidence) from the legacy
        combined commit-status API — what Woodpecker/llmbox post to."""
        report = self._get(f"/repos/{repo}/commits/{sha}/status")
        statuses = report.get("statuses") or []
        if not statuses:
            # The endpoint's own aggregate answers "pending" on total silence
            # (measured on elight/firecrawl-ebay at a fully green Actions head:
            # {"state": "pending", "statuses": [], "total": null}). Silence is
            # ABSENCE of evidence, not pending evidence; the union decides.
            return None, [], "statuses: none"
        aggregate = str(report.get("state") or "pending").lower()
        state = aggregate if aggregate in ("success", "failure") else "pending"
        non_green = sorted(
            str(s.get("context", "?"))
            for s in statuses
            if str(s.get("state", "")).lower() != "success"
        )
        green = len(statuses) - len(non_green)
        if non_green:
            evidence = f"statuses: {green} of {len(statuses)} green"
        else:
            contexts = _join_capped(sorted(str(s.get("context", "?")) for s in statuses))
            evidence = f"statuses: {green} green ({contexts})"
        return state, non_green, evidence

    def _check_runs_source(self, repo: str, sha: str) -> tuple[str | None, list[str], str]:
        """(state or None when silent, non-green names, evidence) from the
        check-runs API — the only CI source GitHub Actions ever posts to.
        Green iff every run is completed with a conclusion in {success, skipped,
        neutral}; anything queued/in_progress is pending; every other conclusion
        (failure, timed_out, action_required, cancelled, ...) is failure."""
        runs = self._fetch_check_runs(repo, sha)
        if not runs:
            return None, [], "check-runs: none"
        non_green: list[str] = []
        saw_failure = False
        saw_pending = False
        for run in runs:
            name = str(run.get("name") or "?")
            status = str(run.get("status") or "").lower()
            conclusion = str(run.get("conclusion") or "").lower()
            if status != "completed":
                saw_pending = True
                non_green.append(f"check:{name} [{status or 'unknown-status'}]")
            elif conclusion not in _GREEN_CHECK_CONCLUSIONS:
                saw_failure = True
                non_green.append(f"check:{name} [{conclusion or 'no-conclusion'}]")
        state = "failure" if saw_failure else ("pending" if saw_pending else "success")
        green = len(runs) - len(non_green)
        if non_green:
            evidence = f"check-runs: {green} of {len(runs)} green"
        else:
            names = _join_capped([str(r.get("name") or "?") for r in runs])
            evidence = f"check-runs: {green} green ({names})"
        return state, non_green, evidence

    def _fetch_check_runs(self, repo: str, sha: str) -> list[dict]:
        """Every check-run at ``sha``, paging until ``total_count`` is covered.

        A listing we cannot fully read is a ``PipelineError``, never a partial
        pass: judging CI on half the checks is exactly the silence-shaped hole
        this gate exists to close.
        """
        runs: list[dict] = []
        page = 1
        total = 0
        while True:
            report = self._get(
                f"/repos/{repo}/commits/{sha}/check-runs"
                f"?per_page={_CHECK_RUNS_PAGE_SIZE}&page={page}"
            )
            if not isinstance(report, dict) or not isinstance(report.get("check_runs"), list):
                raise PipelineError(
                    f"unexpected shape from the check-runs lookup for {sha[:10]}: "
                    f"expected an object with a `check_runs` list, got "
                    f"{type(report).__name__}"
                )
            batch = report["check_runs"]
            runs.extend(batch)
            raw_total = report.get("total_count")
            total = raw_total if isinstance(raw_total, int) else len(runs)
            if len(runs) >= total:
                return runs
            if not batch or page >= _CHECK_RUNS_MAX_PAGES:
                raise PipelineError(
                    f"check-runs listing for {sha[:10]} is incomplete: {total} runs "
                    f"reported, {len(runs)} read after {page} page(s) — refusing to "
                    f"judge CI on a partial listing"
                )
            page += 1

    def _fetch_issue_comments_desc(self, repo: str, number: int) -> list[dict]:
        """Newest PR issue comments, up to ``_COMMENTS_MAX_PAGES`` pages.

        Newest-first on purpose: an attestation by definition postdates the
        final head push. Finding none in the window is the fact "no
        attestation here" — a False, not an error; the gates fail closed on it
        exactly as they do on a missing green check.
        """
        out: list[dict] = []
        for page in range(1, _COMMENTS_MAX_PAGES + 1):
            batch = self._get(
                f"/repos/{repo}/issues/{number}/comments"
                f"?per_page=100&sort=created&direction=desc&page={page}"
            )
            batch = batch if isinstance(batch, list) else []
            out.extend(batch)
            if len(batch) < 100:
                break
        return out

    def attestation_at_head(self, repo: str, number: int,
                            head_sha: str) -> tuple[bool, list[str]]:
        """The no-CI repos' green (t_7c616cfd): reviewer attestation at THIS head.

        Form (software-lifecycle skill, hermes-agent paragraph): the PR shows
        review activity — at least one submitted review or a pending review
        request — AND a review or issue-comment body attesting at the CURRENT
        head sha. Returns ``(attested, evidence_lines)``; every read failure
        raises ``PipelineError`` — UNREADABLE never attests, and absence keeps
        the reading gate in its fail-closed branch.
        """
        reviews = self._get(f"/repos/{repo}/pulls/{number}/reviews?per_page=100")
        reviews = reviews if isinstance(reviews, list) else []
        requested = self._get(f"/repos/{repo}/pulls/{number}/requested_reviewers")
        users = requested.get("users") if isinstance(requested, dict) else None
        users = users if isinstance(users, list) else []
        comments = self._fetch_issue_comments_desc(repo, number)

        evidence = [f"review state: {len(reviews)} review(s), {len(users)} pending request(s)"]
        attested_by: list[str] = []
        # Every hit is named in full — author login, artifact kind, review
        # state (F2, t_7c616cfd review round 1). The GitHub leg cannot prove
        # identity (every fleet actor posts as elight under shared auth), so
        # the gate's reader — ops is often a cheaper model reading [gate]
        # evidence literally — must SEE what satisfied it and judge it; the
        # board verdict lane (t_02d5f3a3) is the identity-bound gate.
        for rv in reviews:
            if isinstance(rv, dict) and attestation_match(rv.get("body"), head_sha):
                login = ((rv.get("user") or {}).get("login")) or "?"
                state = str(rv.get("state") or "?").lower()
                attested_by.append(
                    f"attestation in review body by {login} (review state: {state}) "
                    f"names this head")
        for cm in comments:
            if isinstance(cm, dict) and attestation_match(cm.get("body"), head_sha):
                login = ((cm.get("user") or {}).get("login")) or "?"
                attested_by.append(
                    f"attestation in comment by {login} (artifact: issue comment, "
                    f"no review state) names this head")
        if attested_by:
            evidence.extend(attested_by)
        else:
            evidence.append(
                f"attestation at head {head_sha[:10]}: ABSENT (no body carries the "
                f"'{ATTESTATION_MARKER}' marker naming this head)")
        if not reviews and not users:
            evidence.append("no review submitted and none requested — the "
                            "attestation form needs the review state too")
        return bool(attested_by) and bool(reviews or users), evidence


_SLUG_PART = re.compile(r"^[\w.-]+$")


def _slug_from_url(url: str) -> str | None:
    """``owner/name`` out of any GitHub remote spelling, or None if it isn't one shape."""
    s = url.strip()
    s = re.sub(r"^(?:https?|ssh)://(?:[^/@]+@)?[^/]+/", "", s)  # https://[tok@]host/o/n(.git)
    s = re.sub(r"^[^@/\s]+@[^:\s]+:", "", s)                    # git@host:o/n(.git)
    s = re.sub(r"\.git$", "", s).strip("/")
    parts = s.split("/")
    if len(parts) == 2 and all(_SLUG_PART.match(p) for p in parts):
        return f"{parts[0]}/{parts[1]}"
    return None


def resolve_repo(explicit: str | None = None, *, env: Mapping[str, str] | None = None,
                 cwd: str | None = None) -> str:
    """``owner/name`` for a build: explicit flag, then Woodpecker's ``CI_REPO`` /
    ``CI_REPO_OWNER``+``CI_REPO_NAME``, then the origin remote of the checkout in ``cwd``."""
    env = os.environ if env is None else env
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    if env.get("CI_REPO"):
        candidates.append(env["CI_REPO"])
    if env.get("CI_REPO_OWNER") and env.get("CI_REPO_NAME"):
        candidates.append(f"{env['CI_REPO_OWNER']}/{env['CI_REPO_NAME']}")
    for candidate in candidates:
        slug = _slug_from_url(candidate)
        if slug:
            return slug
    url = _origin_url(cwd) or ""
    slug = _slug_from_url(url)
    if slug:
        return slug
    raise PipelineError(
        "cannot resolve the repo as owner/name: pass --repo, or run on CI where CI_REPO is set,"
        f" or from a checkout whose origin remote is a GitHub URL (got {url!r})"
    )


def _origin_url(cwd: str | None) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def commit_sha(explicit: str | None = None, *, env: Mapping[str, str] | None = None,
               cwd: str | None = None) -> str:
    """The commit under judgment: explicit flag, ``CI_COMMIT_SHA``, or this checkout's HEAD."""
    env = os.environ if env is None else env
    if explicit:
        return explicit.strip()
    from_env = (env.get("CI_COMMIT_SHA") or "").strip()
    if from_env:
        return from_env
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PipelineError(f"cannot read HEAD: {exc}") from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise PipelineError(f"cannot read HEAD: {proc.stderr.strip() or 'git rev-parse failed'}")
    return proc.stdout.strip()


def summarize_pull(pr: dict) -> str:
    head = (pr.get("head") or {}).get("sha") or "?"
    return f"PR #{pr.get('number')}: state={pr.get('state', '?')} head={head}"


__all__ = [
    "ATTESTATION_MARKER",
    "MIGRATION_FIELDS",
    "NO_SECTION",
    "NO_STEPS",
    "GitHub",
    "PipelineError",
    "attestation_match",
    "board_attestation_at_head",
    "check_rollback_section",
    "commit_sha",
    "is_no_ci_repo",
    "no_ci_repos",
    "resolve_repo",
    "rollback_section",
    "summarize_pull",
    "verdict_from_comments",
    "verdict_from_first_line",
]
