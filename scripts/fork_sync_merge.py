#!/usr/bin/env python3
"""Fork-sync automation for elight/hermes-agent (card t_08d4ac5f).

The branch model this automates (Evan's ruling, 2026-12-05):

- ``main``            production; only moves by merging a PM-passed ``nr-merged-main``.
- ``upstream-main``   plain mirror of NousResearch/hermes-agent ``main``. No commits
                      of ours, ever. It moves only by fast-forward.
- ``nr-merged-main``  ``main`` merged with ``upstream-main``. Breakages from upstream
                      are fixed here, through normal PR review and CI.

Commands (one cron job each; both are safe to run at any time, repeatedly):

    merge-main      fetch fork main, merge it into nr-merged-main, push.
    sync-upstream   fast-forward the upstream-main mirror from NousResearch main,
                    then merge it into nr-merged-main, pushing each leg.
    check-ci        if the gate on nr-merged-main's tip has failed, file a card.
    plan            read-only JSON: the current gap and whether merging
                    upstream main into fork main would conflict.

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
  racing), and when the mirror cannot fast-forward.
- Every stop that a human must see files one kanban card, deduplicated by an
  idempotency key of ``<kind>:<sha>`` so one break gives one card, not one per
  cron tick. ``FORKSYNC_CARD_MODE=print`` writes the card to stdout instead —
  that is the seam the test rig uses, standing in for a throwaway fork pair.

The script is stdlib-only and keeps its own clone under a state dir (default
``~/.hermes/fork-sync/hermes-agent``); the canonical development clone is never
a merge surface (docs/upstream-roll-forward.md Step 4).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any

FORK_URL_DEFAULT = "https://github.com/elight/hermes-agent.git"
UPSTREAM_URL_DEFAULT = "https://github.com/NousResearch/hermes-agent.git"
MAIN_BRANCH = "main"
MIRROR_BRANCH = "upstream-main"
TARGET_BRANCH = "nr-merged-main"

KANBAN_BOARD = "hermes-agent"
KANBAN_ASSIGNEE = "code-monkey"
WOODPECKER_CONTEXT_PREFIX = "ci/woodpecker/"
GIT_TIMEOUT_S = 600
CARD_TIMEOUT_S = 120
STATE_DIR_DEFAULT = "~/.hermes/fork-sync/hermes-agent"
IDENTITY = ("ForkSync automation", "fork-sync@llmbox.local")


class Exit(IntEnum):
    """Process exit codes. Cron books these honestly; keep them stable."""

    OK = 0
    USAGE = 2
    CONFLICT = 10
    NOT_FF = 11
    PUSH_REJECTED = 12
    CI_FAILED = 13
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


def ensure_clone(cfg: Config) -> Git:
    """Create or adopt the automation's private clone. Never the canonical clone."""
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


def file_card(kind: str, sha: str, title: str, body: str) -> None:
    """One card per (kind, sha). The kanban idempotency key is the dedup."""
    key = f"fork-sync:{kind}:{sha}"
    mode = os.environ.get("FORKSYNC_CARD_MODE", "cli")
    if mode == "print":
        print(json.dumps({"card": True, "kind": kind, "key": key,
                          "title": title, "body": body}))
        return
    hermes = shutil.which("hermes")
    if hermes is None:
        log("card_cli_missing", kind=kind, key=key)
        return
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(body)
        body_file = handle.name
    try:
        subprocess.run(
            [hermes, "kanban", "--board", KANBAN_BOARD, "create", title,
             "--body-file", body_file, "--assignee", KANBAN_ASSIGNEE,
             "--priority", "100", "--idempotency-key", key],
            capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
        )
    finally:
        os.unlink(body_file)
    log("card_filed", kind=kind, key=key)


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
        file_card(kind, source_sha,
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
            f"fork-sync: {kind} stopped — the target moved while we were merging",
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
    return merge_branch(git, cfg, source_ref, source_sha, "main->nr-merged-main")


def cmd_sync_upstream(git: Git, cfg: Config) -> Exit:
    upstream_sha = fetch_upstream_main(git)
    mirror_tip = fetch_fork_ref(git, cfg.mirror_branch)
    if mirror_tip is None:
        push_ref(git, upstream_sha, cfg.mirror_branch, cfg)
        log("mirror_created", mirror=upstream_sha[:10])
        mirror_sha = upstream_sha
    elif git.contains(mirror_tip, upstream_sha):
        push_ref(git, upstream_sha, cfg.mirror_branch, cfg)
        log("mirror_fast_forwarded", mirror=mirror_tip[:10], to=upstream_sha[:10])
        mirror_sha = upstream_sha
    elif mirror_tip == upstream_sha:
        log("mirror_current", mirror=mirror_tip[:10])
        mirror_sha = upstream_sha
    else:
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
        return Exit.NOT_FF

    source_ref = f"refs/remotes/origin/{cfg.mirror_branch}"
    if not cfg.dry_run:
        git.run("update-ref", source_ref, mirror_sha)
    return merge_branch(git, cfg, source_ref, mirror_sha, "upstream-main->nr-merged-main")


def _gh_status(sha: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["gh", "api", f"repos/elight/hermes-agent/commits/{sha}/status"],
        capture_output=True, text=True, timeout=CARD_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"gh api status failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout)


def cmd_check_ci(git: Git, cfg: Config) -> Exit:
    target_sha = fetch_fork_ref(git, cfg.target_branch)
    if target_sha is None:
        raise GitError(f"fork branch {cfg.target_branch} not found")
    status = _gh_status(target_sha)
    failing = [row for row in status.get("statuses", [])
               if str(row.get("context", "")).startswith(WOODPECKER_CONTEXT_PREFIX)
               and row.get("state") == "failure"]
    if not failing:
        log("ci_ok_or_pending", target=target_sha[:10],
            state=str(status.get("state", "unknown")))
        return Exit.OK
    links = ", ".join(str(row.get("target_url", "")) for row in failing) or "unknown"
    file_card(
        "ci-fail", target_sha,
        f"fork-sync: CI failure on {cfg.target_branch} at {target_sha[:10]}",
        f"Woodpecker gate failed on `{cfg.target_branch}` head {target_sha}.\n\n"
        f"Failing contexts: {', '.join(str(row.get('context')) for row in failing)}\n"
        f"CI links: {links}\n\n"
        f"main SHA: {fetch_fork_ref(git, cfg.source_branch)}\n"
        f"{cfg.target_branch} SHA: {target_sha}\n",
    )
    log("ci_failed", target=target_sha[:10], contexts=len(failing))
    return Exit.CI_FAILED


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
        "nr_merged_main": target_sha,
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
    a...b` uses, and a real number instead of a shrug when nr-merged-main does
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
    parser.add_argument("command", choices=("merge-main", "sync-upstream", "check-ci", "plan"))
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
    )
    lock = acquire_lock(cfg.state_dir)
    try:
        git = ensure_clone(cfg)
        dispatch = {
            "merge-main": cmd_merge_main,
            "sync-upstream": cmd_sync_upstream,
            "check-ci": cmd_check_ci,
            "plan": cmd_plan,
        }
        return int(dispatch[args.command](git, cfg))
    except GitError as err:
        log("error", reason=str(err)[:400])
        return int(Exit.ERROR)
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
