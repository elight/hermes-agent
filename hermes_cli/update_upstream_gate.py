# house: t_04714e3c — narrowed auto-merge: upstream may merge unreviewed only off-ledger
"""Pre-merge gate for ``hermes update``: no unreviewed upstream merge over house code.

Card t_04714e3c (Evan's ruling 2026-12-06). ``_sync_with_upstream_if_needed`` used to
be ready to move main onto upstream whenever git offered a clean fast-forward. Clean
means SILENT for divergence-ledger paths: upstream may rewrite a function the house
improved, git sees no overlap, and the improvement dies in the merge nobody reviewed.

The narrowed rule: ``hermes update`` may fast-forward onto upstream WITHOUT review only
when the merge diff touches ZERO ledger paths. Any overlap turns the merge into a branch
``upstream-sync/YYYY-MM-DD`` + pull request that must pass CI and principal-engineer
review before Evan merges. The verdict itself is ``upstream_divergence.premerge_verdict``
— the same measurement the CI step and the acceptance dry run use, so they cannot drift.

Fail-closed like every update debt: a ledger that cannot be read, or git that cannot be
asked, blocks the merge. When the branch/PR machinery itself fails (no gh, no network,
branch collision), the merge is STILL refused — the fallback is a printed manual command,
never the old unreviewed auto-merge. Callers must treat the returned reason as "do not
merge, do not claim synced".
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from datetime import datetime, timezone, UTC
from pathlib import Path

from hermes_cli import pr_pipeline, upstream_divergence as ud

#: Injectable for tests: same shape as subprocess.run's keyword subset we use.
Runner = Callable[..., subprocess.CompletedProcess]


def gate_upstream_move(
    git_cmd: Sequence[str],
    cwd: str | Path,
    target: str,
    *,
    runner: Runner | None = None,
    now: datetime | None = None,
) -> str | None:
    """Decide the upstream merge of ``target`` into the checked-out branch.

    Returns ``None`` to proceed (no ledger, or a zero-ledger-path merge), else a short
    human reason — the caller must NOT merge. Side effects when blocked: risk lines are
    printed and an ``upstream-sync/YYYY-MM-DD`` branch + PR are attempted.
    """
    ledger = _load(cwd)
    if ledger is None:
        return None
    if not ledger:
        return "divergence ledger unreadable"  # refusal already printed by _load
    ok, hits, note = ud.premerge_verdict(cwd, target)
    if note:
        print(f"  {note}")
        return note  # cannot measure the merge — fail closed, never assume clean
    if ok:
        print(f"  ✓ upstream merge touches zero ledger paths ({len(ledger)} entries consulted)"
              " — auto-merge allowed")
        return None
    print(f"  ✗ upstream merge touches {len(hits)} divergence-ledger path(s) — review required:")
    for line in ud.render_at_risk(hits):
        print(line)
    _open_sync_branch_and_pr(git_cmd, cwd, target, hits, runner=runner, now=now)
    return f"{len(hits)} divergence-ledger path(s) in the merge diff"


def _load(cwd: str | Path) -> list[ud.Entry] | None:
    """Ledger rows; None = no ledger (guard inactive). An unreadable ledger prints the
    refusal here and returns [] so the caller blocks without repeating the reason."""
    try:
        return ud.load_ledger(cwd)
    except ud.LedgerError as exc:
        print(f"  ✗ {ud.LEDGER_REL_PATH} unreadable: {exc} — refusing the upstream merge"
              " (fail closed: a broken ledger guards nothing)")
        return []


def _open_sync_branch_and_pr(
    git_cmd: Sequence[str],
    cwd: str | Path,
    target: str,
    hits: dict[str, list[ud.Entry]],
    *,
    runner: Runner | None = None,
    now: datetime | None = None,
) -> None:
    """Turn the refused merge into an upstream-sync/YYYY-MM-DD branch + PR (best effort).

    Best effort covers the PUBLISHING only: failing here prints the manual command and
    still leaves the caller's merge refused. The branch head is upstream's own commit —
    pushing it to origin adds no new content, it only gives GitHub something to review.
    """
    run = runner or subprocess.run
    day = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    branch = f"{ud.UPSTREAM_SYNC_PREFIX}{day}"
    pushed = _publish_branch(git_cmd, cwd, target, branch, run)
    if pushed is None:
        return
    branch = pushed
    body = _pr_body(target, hits)
    try:
        repo = pr_pipeline.resolve_repo(cwd=str(cwd))
    except pr_pipeline.PipelineError as exc:
        print(f"  ! cannot name the repo for the PR: {exc}")
        _manual_instructions(target, branch)
        return
    title = f"upstream sync {day}: {len(hits)} ledger path(s) at risk"
    try:
        proc = run(["gh", "pr", "create", "--repo", repo, "--base", "main", "--head", branch,
                    "--title", title, "--body", body],
                   cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  ! could not run gh to open the sync PR: {exc}")
        proc = None
    if proc is not None and proc.returncode == 0:
        print(f"  ✓ opened review PR: {proc.stdout.strip()}")
    else:
        if proc is not None:
            print(f"  ! gh pr create failed: {(proc.stderr or proc.stdout).strip()[:200]}")
        _manual_instructions(target, branch)


def _publish_branch(
    git_cmd: Sequence[str], cwd: str | Path, target: str, branch: str, run: Runner
) -> str | None:
    """Push ``target`` to origin under ``branch``; a same-day re-run reuses/refreshes it,
    and a collision with different content gets a sha-suffixed branch instead of forcing.
    Returns the branch name now living on origin, or None (with reason printed)."""
    refspec = f"{target}:refs/heads/{branch}"
    for attempt in (branch, f"{branch}-{target[:7]}"):
        try:
            proc = run([*git_cmd, "push", "origin", refspec if attempt == branch
                        else f"{target}:refs/heads/{attempt}"],
                       cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  ! could not push the sync branch: {exc}")
            return None
        if proc.returncode == 0:
            return attempt
        print(f"  ! push of {attempt} refused: {(proc.stderr or '').strip()[:160]}")
    return None


def _pr_body(target: str, hits: dict[str, list[ud.Entry]]) -> str:
    """PR body: the ledger risk lines, and the standing Rollback section (gate t_c5701324
    requires it of every PR, sync PRs included — reverting a sync merge is a revert)."""
    lines = [
        f"Automated upstream sync (card t_04714e3c): upstream `main` advanced onto "
        f"`{target[:10]}` and the merge diff touches divergence-ledger paths, so this "
        "merge may not be auto-applied by `hermes update`.",
        "",
        "## Divergence-ledger paths in the blast radius",
        "",
        *ud.render_at_risk(hits),
        "",
        "Reviewer: walk each intent line against the merge before approving; see "
        "docs/upstream-roll-forward.md for the verdict walk.",
        "",
        "## Rollback",
        "",
        "- `git revert -m 1 <merge-sha>` on main (the sync lands as one merge commit), push,"
        " and `hermes update` on the fleet to roll the deploy back; no data or schema moves.",
    ]
    return "\n".join(lines)


def _manual_instructions(target: str, branch: str) -> None:
    print(f"  ! open it manually: push {target[:10]} to {branch} and open a PR base main")
    print("    (never merge this upstream move straight into main — the ledger paths above")
    print("     must pass CI + principal-engineer review first)")
