#!/usr/bin/env python3
# house: t_08d4ac5f — three-branch fork-sync mechanics (nmm); honest logs, one card per break
"""Fork-sync automation for elight/hermes-agent (card t_08d4ac5f).

The branch model this automates (Evan's ruling, 2026-12-05):

- ``main``            production; only moves by merging a PM-passed ``nmm``.
- ``upstream-main``   plain mirror of NousResearch/hermes-agent ``main``. No commits
                      of ours, ever. It moves only by fast-forward.
- ``nmm``           ``main`` merged with ``upstream-main`` (short for
                      nr-merged-main). Breakages from upstream
                      are fixed here, through normal PR review and CI.

Commands (one cron job each; both are safe to run at any time, repeatedly):

    merge-main      fetch fork main, merge it into nmm, push.
    sync-upstream   fast-forward the upstream-main mirror from NousResearch main,
                    then merge it into nmm, pushing each leg.
    check-ci        if the gate on nmm's tip has failed, file a card; if a
                    verdict never arrived at all, file the stuck card.
    report-deploy-fail
                    the staging deploy automation's opener: one card per
                    (track, SHA) deploy failure. Reports past the merge lock.
    plan            read-only JSON: the current gap and whether merging
                    upstream main into fork main would conflict.

Smoke-test failures are NOT this script's lane: they arrive through the
Direwolf poller on production (card t_abdcc422), titled
``Smoke failure [track]: <test> at <sha>``. This script covers merge
conflicts, Woodpecker failures on nmm, and staging deploy failures.

Non-negotiable rules encoded here:

- Merge commits only. Never rebase. Every write to a fork branch is a push
  leased to the exact tip we based our work on
  (``--force-with-lease=<branch>:<expected-tip>``): the server refuses unless
  its tip is still that SHA. That is the opposite of a force-push — it is what
  makes "a rival push stops us" true, because a rival that lands mid-tick
  otherwise becomes a silent first parent of our merge commit. A refusal is
  reported, never overridden.
- A conflicted merge is aborted and the target branch left byte-for-byte as it
  was found: nothing is committed, nothing is pushed. The same clean-stop
  applies when the remote tip moved while we were merging (we bail instead of
  racing), when the mirror cannot fast-forward, and when the fork refuses the
  mirror push (the tick stops before upstream enters nmm through a pointer
  that never moved).
- Every stop that a human must see files one kanban card, deduplicated by an
  idempotency key so one break gives one card, not one per cron tick. Most
  keys are ``<kind>:<sha>``; a merge CONFLICT keys on the target state —
  ``<kind>:<target sha>:<conflicted-paths hash>`` — because one standing
  conflict outlives many ticks while fork main keeps moving, and a
  source-SHA key minted a fresh card per tick for the same unresolved break.
  ``FORKSYNC_CARD_MODE=print`` writes the card to stdout instead —
  that is the seam the test rig uses, standing in for a throwaway fork pair.

The script is stdlib-only and keeps its own clone under a state dir (default
``~/.hermes/fork-sync/hermes-agent``); the canonical development clone is never
a merge surface (docs/upstream-roll-forward.md Step 4).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any

FORK_URL_DEFAULT = "https://github.com/elight/hermes-agent.git"
UPSTREAM_URL_DEFAULT = "https://github.com/NousResearch/hermes-agent.git"
MAIN_BRANCH = "main"
MIRROR_BRANCH = "upstream-main"
TARGET_BRANCH = "nmm"

KANBAN_BOARD = "hermes-agent"
KANBAN_ASSIGNEE = "code-monkey"
WOODPECKER_CONTEXT_PREFIX = "ci/woodpecker/"
GIT_TIMEOUT_S = 600
CARD_TIMEOUT_S = 120
STATE_DIR_DEFAULT = "~/.hermes/fork-sync/hermes-agent"
IDENTITY = ("ForkSync automation", "fork-sync@hermes.local")

# Stuck-verdict escalation (t_47075c94). Woodpecker 3.20.1 has no per-step
# yaml timeout: the server kills a workflow at ``repo.Timeout`` (repos table,
# today 60 min for every repo), and the budget runs from *pipeline creation*,
# queue wait included. A Woodpecker status still pending past that + slack
# can only mean the verdict was never posted. If ops raises the repo timeout,
# raise HERMES_FORKSYNC_CI_STUCK_MINUTES to (timeout + slack) in the cron
# wrapper; the default matches today's 60-minute wall.
CI_STUCK_MINUTES_ENV = "HERMES_FORKSYNC_CI_STUCK_MINUTES"
CI_STUCK_MINUTES_DEFAULT = 75

# CI-less tips (card t_b91f4ddc): the fork left per-PR CI (t_7c616cfd). Woodpecker
# SKIPS a commit whose tree has no `.woodpecker/`, so no build and no commit status
# can ever post at such a tip — the no-build clock would otherwise card that silence
# every hour. Two signals answer "CI-less": the board's `kanban.pr_hold.no_ci_repos`
# list (read from the base-home config) and the tip tree itself. A tip that neither
# signal marks keeps the 163-shaped-hole detection byte-for-byte.
CI_LESS_FORK_REPO = "elight/hermes-agent"  # repo identity when fork_url is a local path


class Exit(IntEnum):
    """Process exit codes. Cron books these honestly; keep them stable."""

    OK = 0
    USAGE = 2
    CONFLICT = 10
    NOT_FF = 11
    PUSH_REJECTED = 12
    CI_FAILED = 13
    CI_STUCK = 14  # gate never produced a verdict (timeout plumbing)
    ERROR = 20


@dataclass(frozen=True)
class Config:
    fork_url: str
    upstream_url: str
    state_dir: Path
    dry_run: bool
    source_branch: str = MAIN_BRANCH
    mirror_branch: str = MIRROR_BRANCH
    target_branch: str = TARGET_BRANCH
    deploy_track: str = "main"
    deploy_branch: str = ""
    deploy_sha: str = ""
    deploy_stage: str = "deploy"
    deploy_detail: str = ""
    deploy_detail_file: str = ""
    ci_link: str = ""


class GitError(RuntimeError):
    """A git (or gh) invocation did not succeed."""


def log(event: str, **fields: object) -> None:
    """One logfmt line per decision — the question asked of this log is
    'what moved, what stopped, and which card covers it'."""
    parts = [f"event={event}"]
    parts.extend(f"{key}={value}" for key, value in fields.items())
    print(" ".join(str(part) for part in parts))


class Git:
    """Runs git in one checkout, with timeouts on every invocation."""

    def __init__(self, repo_dir: Path, timeout: int = GIT_TIMEOUT_S) -> None:
        self.repo_dir = repo_dir
        self.timeout = timeout

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            check=False,
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:400]
            raise GitError(f"git {' '.join(args)} exited {proc.returncode}: {detail}")
        return proc

    def out(self, *args: str) -> str:
        return self.run(*args).stdout.strip()

    def rev_parse(self, ref: str) -> str:
        return self.out("rev-parse", ref)

    def contains(self, ancestor: str, descendant: str) -> bool:
        """Is `ancestor` reachable from `descendant` (same commit counts)?"""
        proc = self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False)
        return proc.returncode == 0

    def conflicted_files(self) -> list[str]:
        porcelain = self.run("diff", "--name-only", "--diff-filter=U").stdout
        return sorted(line for line in porcelain.splitlines() if line)


def recover_state_clone(git: Git) -> None:
    """Heal a crashed merge before it wedges every later tick.

    If the process dies between ``git merge`` and its commit/abort, the clone
    keeps MERGE_HEAD and a conflicted index; the next tick's ``checkout -B``
    then dies ("you need to resolve your current index first") and every
    later run exits 20 until a human resets by hand. Heal at run start
    instead. The wipe is gated on the clone carrying our own identity: a
    checkout that someone else is using is never reset by us.
    """
    merge_head = Path(git.out("rev-parse", "--git-path", "MERGE_HEAD"))
    if not merge_head.is_absolute():
        merge_head = git.repo_dir / merge_head
    mid_merge = merge_head.exists()
    dirty = git.run("status", "--porcelain", check=False).stdout.splitlines()
    if not mid_merge and not dirty:
        return
    name = git.run("config", "--local", "user.name", check=False).stdout.strip()
    if name != IDENTITY[0]:
        raise GitError(
            f"{git.repo_dir} is mid-merge or dirty and does not carry the "
            f"'{IDENTITY[0]}' identity; refusing to reset a checkout that may "
            f"be somebody else's work in progress")
    git.run("merge", "--abort", check=False)
    git.run("reset", "--hard", "HEAD", check=False)
    log("state_clone_recovered", mid_merge=mid_merge, dirty_files=len(dirty))


def ensure_clone(cfg: Config, recover: bool = True) -> Git:
    """Create or adopt the automation's private clone. Never the canonical clone.

    ``recover`` heals a crashed merge (see ``recover_state_clone``). Only
    commands that hold the merge lock may pass True: report-deploy-fail
    runs past the lock on purpose, and healing a mid-merge clone it finds
    could abort another process's LIVE merge.
    """
    cfg.state_dir.parent.mkdir(parents=True, exist_ok=True)
    git = Git(cfg.state_dir)
    if not (cfg.state_dir / ".git").is_dir():
        cfg.state_dir.mkdir(parents=True)
        git.run("init", "--quiet", f"--initial-branch={MAIN_BRANCH}")
    remotes = git.out("remote").split()
    if "origin" not in remotes:
        git.run("remote", "add", "origin", cfg.fork_url)
    elif git.out("remote", "get-url", "origin") != cfg.fork_url:
        raise GitError(
            f"{cfg.state_dir} origin is {git.out('remote', 'get-url', 'origin')}, "
            f"not {cfg.fork_url}; refuse to merge into the wrong repo"
        )
    if "upstream" not in remotes:
        git.run("remote", "add", "upstream", cfg.upstream_url)
    elif git.out("remote", "get-url", "upstream") != cfg.upstream_url:
        raise GitError(
            f"{cfg.state_dir} upstream is {git.out('remote', 'get-url', 'upstream')}, "
            f"not {cfg.upstream_url}; refuse to mirror from the wrong repo"
        )
    if recover:
        recover_state_clone(git)  # before identity re-stamping: only wipe our own mess
    git.run("config", "--local", "user.name", IDENTITY[0])
    git.run("config", "--local", "user.email", IDENTITY[1])
    return git


def fetch_fork_ref(git: Git, branch: str) -> str | None:
    """The fork's *remote* tip for `branch`; None when it does not exist.

    `git ls-remote` asks the remote itself. A fetch + rev-parse of the
    tracking ref cannot be trusted as a moved-tip check: if the fetch ever
    no-ops, the tracking ref still shows yesterday's head — and a merge
    gate that quietly compares against a stale ref is worse than no gate.
    """
    proc = git.run("ls-remote", "--heads", "origin", f"refs/heads/{branch}", check=False)
    if proc.returncode != 0:
        return None
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return lines[0].split()[0] if lines else None


def sync_fork_ref(git: Git, branch: str) -> None:
    """Update the local tracking ref so the target can be checked out."""
    git.run(
        "fetch", "--quiet", "--no-tags", "origin",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
    )


def fetch_upstream_main(git: Git) -> str:
    git.run("fetch", "--quiet", "--no-tags", "upstream", f"+refs/heads/{MAIN_BRANCH}:FETCH_HEAD")
    return git.rev_parse("FETCH_HEAD")


def push_ref(git: Git, from_sha: str, branch: str, cfg: Config,
             expected_tip: str | None = None) -> bool:
    """Push one ref. Returns False if the remote refused.

    With ``expected_tip`` the push carries --force-with-lease=<branch>:<sha>.
    That is the opposite of a force: the server refuses unless its tip is
    exactly the SHA we based our work on. Without it, a rival push that
    lands between our ls-remote check and the merge becomes a silent first
    parent of our merge commit — the merge is then a fast-forward-able
    descendant of the rival and every tip check passes. The lease is what
    actually makes "leave the target untouched on a race" true.
    """
    if cfg.dry_run:
        log("dry_run_push", branch=branch, sha=from_sha[:10])
        return True
    args = ["push", "--quiet"]
    if expected_tip:
        args.append(f"--force-with-lease=refs/heads/{branch}:{expected_tip}")
    args += ["origin", f"{from_sha}:refs/heads/{branch}"]
    proc = git.run(*args, check=False)
    if proc.returncode != 0:
        log("push_rejected", branch=branch, sha=from_sha[:10],
            detail=(proc.stderr or proc.stdout).strip()[:200])
        return False
    return True


def file_card(kind: str, key_suffix: str, title: str, body: str) -> bool:
    """One card per (kind, key_suffix). The kanban idempotency key is the dedup.

    ``key_suffix`` is what makes two stops the same break or different ones:
    a SHA for most kinds, ``<target sha>:<conflicted-paths hash>`` for merge
    conflicts (see ``conflict_key_suffix``).

    Returns True only when the kernel accepted the request (a dedup hit is
    an acceptance: the card for that break is already open). A CLI that
    exits non-zero is booked as ``card_cli_failed`` — never as filed —
    so "one break, one card" stays provable from the log alone.

    ``FORKSYNC_KANBAN_BOARD`` overrides the board for live proofs on a
    scratch board; production leaves it unset.
    """
    key = f"fork-sync:{kind}:{key_suffix}"
    mode = os.environ.get("FORKSYNC_CARD_MODE", "cli")
    if mode == "print":
        print(json.dumps({"card": True, "kind": kind, "key": key,
                          "title": title, "body": body}))
        return True
    hermes = shutil.which("hermes")
    if hermes is None:
        log("card_cli_missing", kind=kind, key=key)
        return False
    board = os.environ.get("FORKSYNC_KANBAN_BOARD", KANBAN_BOARD)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(body)
        body_file = handle.name
    try:
        proc = subprocess.run(
            [hermes, "kanban", "--board", board, "create", title,
             "--body-file", body_file, "--assignee", KANBAN_ASSIGNEE,
             "--priority", "100", "--idempotency-key", key, "--json"],
            capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        log("card_cli_failed", kind=kind, key=key, detail="timeout")
        return False
    finally:
        os.unlink(body_file)
    if proc.returncode != 0:
        log("card_cli_failed", kind=kind, key=key, rc=proc.returncode,
            detail=(proc.stderr or proc.stdout).strip()[:200])
        return False
    task = "?"
    try:
        task = str(json.loads(proc.stdout).get("id", "?"))
    except (json.JSONDecodeError, AttributeError):
        pass
    log("card_filed", kind=kind, key=key, task=task)
    return True


CONFLICT_HASH_CHARS = 16


def conflict_key_suffix(target_sha: str, files: list[str]) -> str:
    """Idempotency suffix for conflict cards: target state, not source SHA.

    One standing conflict survives every cron tick until a human lands the
    fix, and fork main keeps moving under it (PRs land hourly). Keying on
    the source SHA minted a fresh card per tick for the SAME break — the
    2026-12-06 episode filed 5 cards and 30 failed runs for one conflict.
    The target tip plus a hash of the sorted conflicted paths names the
    break itself: repeats of one standing conflict fold into the open card,
    while a moved target tip (the old conflict was resolved) or a different
    file set (a genuinely new conflict) still files fresh. The source SHAs
    live on in the card body and the per-tick ``event=conflict`` log line,
    so the ledger still names every tip that was blocked.
    """
    listing = "\n".join(sorted(files))
    digest = hashlib.sha256(listing.encode("utf-8")).hexdigest()[:CONFLICT_HASH_CHARS]
    return f"{target_sha}:{digest}"


def conflict_body(source: str, source_sha: str, target: str, target_sha: str,
                  files: list[str], ci_link: str) -> str:
    listed = "\n".join(f"- {name}" for name in files[:200]) or "- (git reported none)"
    return (
        f"Fork-sync stop: merging `{source}` ({source_sha[:10]}) into `{target}` "
        f"({target_sha[:10]}) conflicts. `{target}` was left untouched (merge "
        f"aborted, nothing pushed).\n\n"
        f"Conflicted files:\n{listed}\n\nCI link: {ci_link or 'none (merge never landed)'}\n"
        f"main SHA: {source_sha}\n{target} SHA: {target_sha}\n\n"
        f"Resolve per docs/fork-sync.md: work in a throwaway worktree, keep both "
        f"sides' intent, land the fix as a PR into `{target}`."
    )


def merge_branch(git: Git, cfg: Config, source: str, source_sha: str, kind: str) -> Exit:
    """Merge `source` (a fetched origin/* ref) into the target branch and push.

    Returns Exit.OK on merged-or-already-contained; stops cleanly with a card
    (and the target untouched) on conflict, remote movement, or push reject.
    """
    target = cfg.target_branch
    target_sha = fetch_fork_ref(git, target)
    if target_sha is None:
        raise GitError(f"fork branch {target} does not exist; bootstrap it first "
                       f"(docs/fork-sync.md)")
    sync_fork_ref(git, target)
    tip_ref = f"refs/remotes/origin/{target}"
    git.run("checkout", "--quiet", "-B", target, tip_ref)
    if git.contains(source_sha, target_sha):
        log("noop_already_contains", kind=kind, source=source_sha[:10], target=target_sha[:10])
        return Exit.OK

    merge = git.run("merge", "--no-ff", "--no-edit", "-m",
                    f"Merge {source} into {target} (fork-sync)", source_sha, check=False)
    if merge.returncode != 0:
        # Read the conflicted paths BEFORE aborting: `merge --abort` resets
        # the index, and a card that says "git reported none" sends the
        # resolver into the wrong files.
        files = git.conflicted_files()
        git.run("merge", "--abort", check=False)
        git.run("reset", "--hard", tip_ref, check=False)
        if fetch_fork_ref(git, target) != target_sha:
            log("remote_moved_during_conflict", kind=kind)
        file_card(kind, conflict_key_suffix(target_sha, files),
                  f"fork-sync: merge conflict {kind} at {source_sha[:10]} into {target}",
                  conflict_body(source, source_sha, target, target_sha, files, ""))
        log("conflict", kind=kind, source=source_sha[:10], target=target_sha[:10],
            files=len(files))
        return Exit.CONFLICT

    head = git.rev_parse("HEAD")
    if not git.contains(target_sha, head):
        raise GitError(f"merge commit {head[:10]} does not contain {target_sha[:10]}; refusing")
    if fetch_fork_ref(git, target) != target_sha:
        git.run("reset", "--hard", f"refs/heads/{target}", check=False)
        log("push_rejected_remote_moved", kind=kind)
        return Exit.PUSH_REJECTED
    if cfg.dry_run:
        git.run("reset", "--hard", tip_ref, check=False)
        log("dry_run_merge", kind=kind, would_push=head[:10])
        return Exit.OK
    # The lease pins the push to the tip we actually merged onto; a rival
    # push after the check above is refused by the server, not absorbed.
    if not push_ref(git, head, target, cfg, expected_tip=target_sha):
        git.run("reset", "--hard", tip_ref, check=False)
        file_card(
            kind, target_sha,
            f"fork-sync: {kind} stopped at {target_sha[:10]} — the target moved "
            f"while we were merging",
            f"We merged `{source}` into `{target}` at `{target_sha[:10]}`, then found the "
            f"remote tip had moved. The push was leased to `{target_sha[:10]}` and the "
            f"server refused it, so nothing was written. Re-run the command once the "
            f"other push is understood: the next tick will merge onto the new tip. "
            f"See `docs/fork-sync.md`.",
        )
        log("push_rejected_remote_moved", kind=kind)
        return Exit.PUSH_REJECTED
    log("merged", kind=kind, merge_commit=head[:10], source=source_sha[:10],
        target=target_sha[:10])
    return Exit.OK


def cmd_merge_main(git: Git, cfg: Config) -> Exit:
    source_sha = fetch_fork_ref(git, cfg.source_branch)
    if source_sha is None:
        raise GitError(f"fork branch {cfg.source_branch} not found")
    # ls-remote only names the tip; merge needs the objects in this clone.
    sync_fork_ref(git, cfg.source_branch)
    source_ref = f"refs/remotes/origin/{cfg.source_branch}"
    return merge_branch(git, cfg, source_ref, source_sha, "main->nmm")


def _stop_mirror_push(cfg: Config, upstream_sha: str) -> None:
    """Book the one stop that leaves the mirror pointer where it was.

    ``push_ref`` has already logged the refusal itself; this adds the card.
    A mirror the automation cannot move is invisible otherwise, and the
    whole tick is about to stop because of it.
    """
    file_card(
        "mirror-push", upstream_sha,
        f"fork-sync: {cfg.mirror_branch} could not be moved to {upstream_sha[:10]}",
        f"The fork refused the push that moves `{cfg.mirror_branch}` to upstream main "
        f"({upstream_sha}). The tick stopped here: nothing was merged into "
        f"`{cfg.target_branch}`, so the law `{cfg.target_branch} = main + "
        f"{cfg.mirror_branch}` still holds — it just describes yesterday's upstream.\n\n"
        f"Check branch protection and push rights on `{cfg.mirror_branch}`. This "
        f"script reports refusals and never overrides them; re-run "
        f"`sync-upstream` once the push can land.",
    )
    log("mirror_push_refused_stop", mirror=cfg.mirror_branch, to=upstream_sha[:10])


def _advance_mirror(git: Git, cfg: Config, upstream_sha: str) -> tuple[Exit, str]:
    """Move the mirror to the upstream tip; report (stop-code, sha to merge).

    Exit.OK plus the mirror SHA when nmm may merge it; (stop-code, "") when
    a human is needed. A refused push stops the whole tick, not just the
    mirror leg: the branch law is ``nmm = main + upstream-main``, so merging
    upstream into nmm while the mirror pointer is stale would let the two
    fork branches tell different stories about where upstream is — and the
    log would book ``mirror_fast_forwarded`` for a push that never happened.
    """
    mirror_tip = fetch_fork_ref(git, cfg.mirror_branch)
    if mirror_tip is None:
        if not push_ref(git, upstream_sha, cfg.mirror_branch, cfg):
            _stop_mirror_push(cfg, upstream_sha)
            return Exit.PUSH_REJECTED, ""
        log("mirror_created", mirror=upstream_sha[:10])
        return Exit.OK, upstream_sha
    if git.contains(mirror_tip, upstream_sha):
        if not push_ref(git, upstream_sha, cfg.mirror_branch, cfg):
            _stop_mirror_push(cfg, upstream_sha)
            return Exit.PUSH_REJECTED, ""
        log("mirror_fast_forwarded", mirror=mirror_tip[:10], to=upstream_sha[:10])
        return Exit.OK, upstream_sha
    if mirror_tip == upstream_sha:
        log("mirror_current", mirror=mirror_tip[:10])
        return Exit.OK, upstream_sha
    file_card(
        "mirror-not-ff", upstream_sha,
        f"fork-sync: {cfg.mirror_branch} cannot fast-forward to {upstream_sha[:10]}",
        f"The mirror branch `{cfg.mirror_branch}` (fork tip {mirror_tip[:10]}) is not an "
        f"ancestor of upstream main ({upstream_sha[:10]}). The mirror law says upstream "
        f"main is mirrored verbatim by fast-forward only, so automation refused. Either "
        f"our commits landed on the mirror (they must not) or upstream rewrote history. "
        f"A human decides which side is wrong; this script never force-pushes.",
    )
    log("mirror_not_ff", fork=mirror_tip[:10], upstream=upstream_sha[:10])
    return Exit.NOT_FF, ""


def cmd_sync_upstream(git: Git, cfg: Config) -> Exit:
    upstream_sha = fetch_upstream_main(git)
    status, mirror_sha = _advance_mirror(git, cfg, upstream_sha)
    if status is not Exit.OK:
        return status
    source_ref = f"refs/remotes/origin/{cfg.mirror_branch}"
    if not cfg.dry_run:
        git.run("update-ref", source_ref, mirror_sha)
    return merge_branch(git, cfg, source_ref, mirror_sha, "upstream-main->nmm")


def _gh_status(sha: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["gh", "api", f"repos/elight/hermes-agent/commits/{sha}/status"],
        capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"gh api status failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout)


def _iso_age_minutes(raw: object) -> float | None:
    """Minutes elapsed since an ISO-8601 stamp; None when unusable."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - when).total_seconds() / 60.0)


def _gh_committer_age_minutes(sha: str) -> float | None:
    """How many minutes ago a commit was committed, per the GitHub API.

    The no-build clock: the state clone learns tips through ``ls-remote``
    (see fetch_fork_ref), so the commit object itself may not exist locally;
    GitHub knows either way.
    """
    proc = subprocess.run(
        ["gh", "api", f"repos/elight/hermes-agent/commits/{sha}"],
        capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        date = json.loads(proc.stdout)["commit"]["committer"]["date"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    return _iso_age_minutes(date)


def _yaml_value(value: str) -> str:
    """Value text before a YAML line comment; these entries carry no quoting tricks."""
    quote = ""
    for index, char in enumerate(value):
        if char in "'\"":
            quote = char if quote != char else ""
        elif char == "#" and not quote and index and value[index - 1] == " ":
            return value[:index]
    return value


def _yaml_key_value(line: str) -> tuple[int, str, str] | None:
    """``(indent, key, value)`` for a mapping line; None for blank/comment/list lines."""
    text = line.rstrip("\r\n")
    stripped = text.lstrip(" ")
    if not stripped or stripped.startswith(("#", "-")):
        return None
    key, sep, rest = stripped.partition(":")
    if not sep:
        return None
    return len(text) - len(stripped), key.strip(), _yaml_value(rest)


def _yaml_root(lines: list[str], key: str) -> tuple[int, int, str] | None:
    for index, line in enumerate(lines):
        found = _yaml_key_value(line)
        if found is None:
            continue
        indent, name, value = found
        if indent == 0 and name == key:
            return index, indent, value
    return None


def _yaml_child(lines: list[str], start: int, parent_indent: int,
                key: str) -> tuple[int, int, str] | None:
    """First ``key:`` mapping line inside the parent block; None at the block's end."""
    for index in range(start + 1, len(lines)):
        found = _yaml_key_value(lines[index])
        if found is None:
            continue
        indent, name, value = found
        if indent <= parent_indent:
            return None
        if name == key:
            return index, indent, value
    return None


def _yaml_scalars(lines: list[str], index: int, key_indent: int,
                  inline: str) -> list[str]:
    """Items of ``key: [a, b]`` or of the ``- item`` sequence body that follows it.

    Both writers render this list: PyYAML indents items under the key, while the
    named-profile shape dedents them to the key's own indent. Accept both.
    """
    rest = inline.strip()
    if rest.startswith("["):
        body = rest[1:rest.find("]")] if "]" in rest else rest[1:]
        return [part.strip() for part in body.split(",") if part.strip()]
    items: list[str] = []
    for raw in lines[index + 1:]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if not stripped.startswith("-") or indent < key_indent:
            break
        items.append(stripped[1:].strip())
    return items


def _base_home_root() -> Path:
    """The base home even when HERMES_HOME names a profile (reviewer_roles rule)."""
    native = Path.home() / ".hermes"
    raw = os.environ.get("HERMES_HOME", "").strip()
    if not raw:
        return native
    env_path = Path(raw).expanduser()
    try:
        env_path.resolve().relative_to(native.resolve())
    except (OSError, ValueError):
        if env_path.parent.name == "profiles":
            return env_path.parent.parent
        return env_path
    return native


def _no_ci_repos_set() -> frozenset[str]:
    """``kanban.pr_hold.no_ci_repos`` from the base-home config; empty when absent.

    Stdlib line parsing, not ``hermes_cli.config_backend``: the cron wrapper
    execs bare ``python3``, where the backend dies on its missing ``ruamel``.
    A multi-line flow list (``no_ci_repos: [`` with items on later lines)
    parses empty; neither config writer emits that shape, and the tip-tree
    signal still covers hermes-agent.
    """
    cfg_path = _base_home_root() / "config.yaml"
    try:
        text = cfg_path.read_text(  # config-reader: ok — bare cron python3 lacks ruamel
            encoding="utf-8-sig", errors="replace")
    except OSError:
        return frozenset()
    lines = text.splitlines()
    root = _yaml_root(lines, "kanban")
    if root is None:
        return frozenset()
    pr_hold = _yaml_child(lines, root[0], root[1], "pr_hold")
    if pr_hold is None:
        return frozenset()
    repos = _yaml_child(lines, pr_hold[0], pr_hold[1], "no_ci_repos")
    if repos is None:
        return frozenset()
    found = _yaml_scalars(lines, repos[0], repos[1], repos[2])
    out: set[str] = set()
    for item in found:
        slug = _yaml_value(item).strip().strip("'\"")
        if slug:
            out.add(slug.lower())
    return frozenset(out)


def _repo_identity(fork_url: str) -> str:
    """``owner/repo`` for a github.com URL; the house default for a local path."""
    match = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+)$",
                      fork_url.strip().rstrip("/"))
    if match is None:
        return CI_LESS_FORK_REPO
    name = match.group(2).removesuffix(".git")
    return f"{match.group(1)}/{name}".lower()


def _gh_tree_has_woodpecker(repo: str, sha: str) -> bool | None:
    """True/False when GitHub answers for the exact tip tree; None when unreadable."""
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/contents/.woodpecker?ref={sha}"],
        capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
    )
    if proc.returncode == 0:
        return True
    detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    if "404" in detail or "not found" in detail:
        return False
    return None


def _ci_less_reason(cfg: Config, target_sha: str) -> str | None:
    """Which signal marks this tip CI-less (``config``/``tree``); None when neither.

    The tip's own tree is specific evidence and outranks the coarse repo-level
    exemption: a tip that carries ``.woodpecker/`` has CI whatever
    ``kanban.pr_hold.no_ci_repos`` says, so the no-build clock must still card
    it (reviewer finding: a repo-level grant must not silence the detector
    when the tip-level check contradicts it). The repo list is consulted only
    when GitHub cannot answer for the tree at all.
    """
    repo = _repo_identity(cfg.fork_url)
    has_woodpecker = _gh_tree_has_woodpecker(repo, target_sha)
    if has_woodpecker is False:
        return "tree"
    if has_woodpecker is None and repo in _no_ci_repos_set():
        return "config"
    return None


def _stuck_threshold_minutes() -> int:
    """Pending-age threshold, env-tunable so it tracks the repo timeout."""
    raw = os.environ.get(CI_STUCK_MINUTES_ENV, "").strip()
    if not raw:
        return CI_STUCK_MINUTES_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value >= 1:
        return value
    log("ci_stuck_threshold_invalid", raw=raw[:40], fallback=CI_STUCK_MINUTES_DEFAULT)
    return CI_STUCK_MINUTES_DEFAULT


def _stuck_verdict(rows: list[dict[str, Any]],
                   target_sha: str) -> tuple[str, float | None] | None:
    """(reason, age_minutes) when the Woodpecker statuses are stuck; else None.

    ``pending``: a build whose pending status is older than any kill can
    produce. ``no-build``: no Woodpecker context posted at all on a tip —
    the 163-shaped hole where a head was never built. The age may be None
    when no clock is readable; the caller reports that instead of guessing.
    """
    if not rows:
        return ("no-build", _gh_committer_age_minutes(target_sha))
    pending = [row for row in rows if row.get("state") == "pending"]
    if not pending:
        return None
    ages = [age for age in (_iso_age_minutes(row.get("updated_at"))
                            for row in pending) if age is not None]
    if ages:
        return ("pending", max(ages))
    return ("pending", _gh_committer_age_minutes(target_sha))


def cmd_check_ci(git: Git, cfg: Config) -> Exit:
    target_sha = fetch_fork_ref(git, cfg.target_branch)
    if target_sha is None:
        raise GitError(f"fork branch {cfg.target_branch} not found")
    status = _gh_status(target_sha)
    rows = [row for row in status.get("statuses", [])
            if str(row.get("context", "")).startswith(WOODPECKER_CONTEXT_PREFIX)]
    # GitHub reports a job that never ran (infra killed, timeout, bad config)
    # as state "error", not "failure". Both mean the gate did not pass; a
    # check that cards only on "failure" stays silent exactly when the CI
    # plumbing itself broke.
    failing = [row for row in rows if row.get("state") in ("failure", "error")]
    if failing:
        links = ", ".join(str(row.get("target_url", "")) for row in failing) or "unknown"
        file_card(
            "ci-fail", target_sha,
            f"fork-sync: CI failure on {cfg.target_branch} at {target_sha[:10]}",
            f"Woodpecker gate failed on `{cfg.target_branch}` head {target_sha}.\n\n"
            f"Failing contexts: {', '.join(str(row.get('context')) for row in failing)}\n"
            f"CI links: {links}\n\n"
            f"main SHA: {fetch_fork_ref(git, cfg.source_branch)}\n"
            f"{cfg.mirror_branch} SHA: {_tip_or_unknown(git, cfg.mirror_branch)}\n"
            f"{cfg.target_branch} SHA: {target_sha}\n",
        )
        log("ci_failed", target=target_sha[:10], contexts=len(failing))
        return Exit.CI_FAILED
    # A CI-less tip can never post a verdict (t_b91f4ddc): Woodpecker skips a
    # commit whose tree has no .woodpecker/, so the absence is health, not the
    # 163-shaped hole. Stay silent; real CI tips keep both escalation paths below.
    ci_less = _ci_less_reason(cfg, target_sha)
    if ci_less is not None:
        log("ci_ok_or_pending", target=target_sha[:10],
            state=str(status.get("state", "unknown")), no_ci=ci_less)
        return Exit.OK
    # The gate did not fail — but did it decide? For a week the 60-minute
    # workflow kill left the nmm-suite context pending forever and every
    # hourly tick booked that silence as ci_ok_or_pending (t_47075c94).
    threshold = _stuck_threshold_minutes()
    verdict = _stuck_verdict(rows, target_sha)
    if verdict is not None:
        reason, age = verdict
        if age is None:
            # An escalation never pages on an invented age; it says so.
            log("ci_stuck_clock_unavailable", target=target_sha[:10], reason=reason)
        elif age > threshold:
            listed = ", ".join(
                f"{row.get('context')}={row.get('state')}@{row.get('updated_at', 'no-ts')}"
                for row in rows) or "none posted"
            links = ", ".join(str(row.get("target_url", "")) for row in rows
                              if row.get("target_url")) or "unknown"
            file_card(
                "ci-stuck", target_sha,
                f"fork-sync: no CI verdict on {cfg.target_branch} at {target_sha[:10]}",
                f"The Woodpecker gate on `{cfg.target_branch}` head {target_sha} "
                f"posted no verdict: reason {reason}, stuck {age:.0f} min "
                f"(threshold {threshold} min = workflow timeout + slack).\n\n"
                "Woodpecker posts pending when a build starts and kills the "
                "workflow at the repo timeout (budget runs from pipeline "
                "creation, queue wait included). A status still pending past "
                "that means the verdict was never posted: check the Woodpecker "
                "server, its agents, and the queue before the tests.\n\n"
                f"Contexts: {listed}\n"
                f"CI links: {links}\n\n"
                f"main SHA: {fetch_fork_ref(git, cfg.source_branch)}\n"
                f"{cfg.mirror_branch} SHA: {_tip_or_unknown(git, cfg.mirror_branch)}\n"
                f"{cfg.target_branch} SHA: {target_sha}\n",
            )
            log("ci_stuck_pending", target=target_sha[:10], reason=reason,
                age_min=round(age), threshold_min=threshold)
            return Exit.CI_STUCK
    log("ci_ok_or_pending", target=target_sha[:10],
        state=str(status.get("state", "unknown")))
    return Exit.OK


def _tip_or_unknown(git: Git | None, branch: str) -> str:
    """Best-effort fork tip for a card body. A card that exists with one
    unknown SHA beats no card: reporting never dies on a repo read."""
    if git is None:
        return "unknown (clone unavailable)"
    try:
        sha = fetch_fork_ref(git, branch)
    except (GitError, subprocess.SubprocessError):
        return "unknown (fork unreachable)"
    return sha or "missing (branch does not exist)"


DETAIL_TAIL_CHARS = 4000


def read_detail(cfg: Config) -> str:
    """The failure evidence: --detail text or the tail of --detail-file."""
    if cfg.deploy_detail_file:
        try:
            raw = Path(cfg.deploy_detail_file).read_text(
                encoding="utf-8-sig", errors="replace")
        except OSError as err:
            raw = f"(detail file unreadable: {err})"
    else:
        raw = cfg.deploy_detail
    if not raw:
        return "(no detail supplied)"
    if len(raw) > DETAIL_TAIL_CHARS:
        return "… (tail of log) …\n" + raw[-DETAIL_TAIL_CHARS:]
    return raw


def deploy_body(track: str, branch: str, sha: str, stage: str, detail: str,
                ci_link: str, main_sha: str, mirror_sha: str) -> str:
    return (
        f"Staging deploy failed on track `{track}` (branch `{branch}`) at stage "
        f"`{stage}`.\n\n"
        f"Deployed SHA: {sha}\n"
        f"CI link: {ci_link or 'none'}\n"
        f"main SHA: {main_sha}\n"
        f"upstream-main SHA: {mirror_sha}\n\n"
        f"Failure detail:\n{detail}\n\n"
        f"One card per (track, SHA). Find the root cause in the detail, fix the "
        f"deploy script or the code, redeploy to prove it green, and close this "
        f"card with the fix PR."
    )


def cmd_report_deploy_fail(git: Git | None, cfg: Config) -> Exit:
    """The staging deploy automation's opener (card t_8945b06e).

    One card per (track, SHA). Hotfix branches report under track ``main``
    (staging-main runs them). The card is the deliverable: it files even
    when the private clone is broken, and it never queues behind the
    merge lock (see main())."""
    if not cfg.deploy_sha:
        log("usage_error", reason="report-deploy-fail needs --sha")
        return Exit.USAGE
    filed = file_card(
        f"deploy-fail:{cfg.deploy_track}", cfg.deploy_sha,
        f"Deploy failure [{cfg.deploy_track}]: {cfg.deploy_stage} "
        f"at {cfg.deploy_sha[:10]}",
        deploy_body(cfg.deploy_track, cfg.deploy_branch or cfg.deploy_track,
                    cfg.deploy_sha, cfg.deploy_stage, read_detail(cfg),
                    cfg.ci_link, _tip_or_unknown(git, cfg.source_branch),
                    _tip_or_unknown(git, cfg.mirror_branch)),
    )
    if not filed:
        return Exit.ERROR
    log("deploy_failure_reported", track=cfg.deploy_track,
        sha=cfg.deploy_sha[:10], stage=cfg.deploy_stage)
    return Exit.OK


def cmd_plan(git: Git, cfg: Config) -> Exit:
    main_sha = fetch_fork_ref(git, cfg.source_branch) or ""
    target_sha = fetch_fork_ref(git, cfg.target_branch) or ""
    mirror_tip = fetch_fork_ref(git, cfg.mirror_branch) or ""
    for branch, sha in ((cfg.source_branch, main_sha),
                        (cfg.target_branch, target_sha),
                        (cfg.mirror_branch, mirror_tip)):
        if sha:
            sync_fork_ref(git, branch)  # the forecast needs objects; ls-remote only names tips
    upstream_sha = fetch_upstream_main(git)
    plan = {
        "fork_main": main_sha,
        "nmm": target_sha,
        "mirror_on_fork": mirror_tip,
        "upstream_main": upstream_sha,
        "mirror_is_ancestor_of_upstream": bool(mirror_tip) and git.contains(mirror_tip, upstream_sha),
        "main_in_target": bool(main_sha and target_sha) and git.contains(main_sha, target_sha),
        "upstream_commits_not_in_target": _count(git, upstream_sha, target_sha, main_sha),
        "fork_commits_not_in_target": _count(git, main_sha, target_sha, upstream_sha),
        # What sync-upstream's merge leg would do: merge upstream into main's
        # position. The mirror is never a merge surface, so forecasting
        # against it would say "clean" for a gap that is anything but.
        "upstream_merges_cleanly": _merge_tree_clean(git, main_sha, upstream_sha),
    }
    print(json.dumps(plan, indent=2))
    return Exit.OK


def _count(git: Git, source: str, target: str, other_side: str) -> int:
    """Commits reachable from `source` but not from `target`.

    With no target branch everything on `source` is missing, so count from the
    merge-base with the other side of the fork — the same reference `rev-list
    a...b` uses, and a real number instead of a shrug when nmm does
    not exist yet.
    """
    if not source:
        return 0
    if not target:
        base = git.run("merge-base", source, other_side, check=False).stdout.strip() if other_side else ""
        spec = f"{base}..{source}" if base else source
    else:
        spec = f"{target}..{source}"
    return int(git.run("rev-list", "--count", spec).stdout.strip())


def _merge_tree_clean(git: Git, target: str, source: str) -> bool | None:
    if not target or not source:
        return None
    proc = git.run("merge-tree", "--write-tree", "--no-messages", target, source, check=False)
    return proc.returncode == 0


def acquire_lock(state_dir: Path):
    """One run at a time: cron ticks must not overlap mid-merge."""
    import fcntl  # windows-footgun: ok -- this automation runs only on the Linux cron box
    lock_path = state_dir.parent / "fork-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        # A skipped tick is not a silent tick: a wedged lock holder is
        # exactly the situation the log must make visible.
        log("lock_held_skip", lock=str(lock_path))
        raise SystemExit(int(Exit.OK))
    return handle


def build_parser() -> argparse.ArgumentParser:
    summary = __doc__.splitlines()[0] if __doc__ else "fork-sync automation"
    parser = argparse.ArgumentParser(description=summary)
    parser.add_argument("--state-dir", default=os.environ.get("FORKSYNC_STATE_DIR",
                                                              STATE_DIR_DEFAULT))
    parser.add_argument("--fork-url", default=os.environ.get("FORKSYNC_FORK_URL",
                                                             FORK_URL_DEFAULT))
    parser.add_argument("--upstream-url", default=os.environ.get("FORKSYNC_UPSTREAM_URL",
                                                                 UPSTREAM_URL_DEFAULT))
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and merge locally, abort, push nothing")
    parser.add_argument("--source-branch", default=MAIN_BRANCH)
    parser.add_argument("--mirror-branch", default=MIRROR_BRANCH)
    parser.add_argument("--target-branch", default=TARGET_BRANCH)
    parser.add_argument("--track", choices=("main", "nmm"), default="main",
                        help="report-deploy-fail: staging track (hotfix/* is track main)")
    parser.add_argument("--sha", default="",
                        help="report-deploy-fail: the SHA that was being deployed")
    parser.add_argument("--branch", default="",
                        help="report-deploy-fail: branch deployed (hotfix/... on track main)")
    parser.add_argument("--stage", default="deploy",
                        help="report-deploy-fail: deploy stage that died")
    parser.add_argument("--detail", default="",
                        help="report-deploy-fail: failure evidence, inline")
    parser.add_argument("--detail-file", default="",
                        help="report-deploy-fail: deploy log to attach (tail kept)")
    parser.add_argument("--ci-link", default="",
                        help="report-deploy-fail: CI/build URL for the attempt")
    parser.add_argument("command", choices=("merge-main", "sync-upstream",
                                            "check-ci", "report-deploy-fail",
                                            "plan"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = Config(
        fork_url=args.fork_url,
        upstream_url=args.upstream_url,
        state_dir=Path(args.state_dir).expanduser(),
        dry_run=args.dry_run,
        source_branch=args.source_branch,
        mirror_branch=args.mirror_branch,
        target_branch=args.target_branch,
        deploy_track=args.track,
        deploy_branch=args.branch,
        deploy_sha=args.sha,
        deploy_stage=args.stage,
        deploy_detail=args.detail,
        deploy_detail_file=args.detail_file,
        ci_link=args.ci_link,
    )
    report = args.command == "report-deploy-fail"
    # The merge lock serialises merges and pushes. A failure notification
    # must never queue behind a running merge: if merges are wedged the
    # cards are how we find out.
    lock = None if report else acquire_lock(cfg.state_dir)
    try:
        git: Git | None
        try:
            # recover=not report: the report path runs past the lock, and a
            # mid-merge clone it finds there may be a LIVE merge, not a crash.
            git = ensure_clone(cfg, recover=not report)
        except GitError as err:
            if not report:
                raise
            log("clone_unavailable", reason=str(err)[:200])
            git = None
        dispatch = {
            "merge-main": cmd_merge_main,
            "sync-upstream": cmd_sync_upstream,
            "check-ci": cmd_check_ci,
            "report-deploy-fail": cmd_report_deploy_fail,
            "plan": cmd_plan,
        }
        return int(dispatch[args.command](git, cfg))
    except GitError as err:
        log("error", reason=str(err)[:400])
        return int(Exit.ERROR)
    finally:
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
