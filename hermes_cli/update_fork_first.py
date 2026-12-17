"""Fork-first update (t_ee3785a1): the live checkout must always end on OUR fork's main.

Evan's rule: what is live is always ``main`` of the fork repo, never upstream's main.
Upstream's own updater decides the move solely from the checkout's ``origin`` remote
(whichever URL ``origin`` holds is what production rides), so this module keeps two
invariants and lets the existing update flow do everything else:

1. the fork's ``main`` is a merge of upstream's ``main`` before the pull happens —
   done in a throwaway worktree of the canonical clone, never inside the live checkout;
2. the live checkout's ``origin`` points at the fork, so nothing later can quietly
   drag it back onto upstream.

Two hooks call into here, both tiny (see ``update_cmd._cmd_update_impl`` and
``update_finish.finish_update``): :func:`fork_first_preflight` before the fleet is
paused/moved, :func:`guard_gateway_health_after_restart` after the post-restart fleet
verification. The feature self-disables when no canonical clone is configured/present,
so a stock install elsewhere behaves exactly as upstream's.

Config (``config.yaml`` ``updates:``): ``fork_url``, ``upstream_url`` (default to the
canonical clone's own ``origin``/``upstream`` remotes), ``canonical_clone``
(default: the first existing SOP location, see ``CANONICAL_CANDIDATES``),
``fork_first: false`` to disable.

The configured URLs are the single source of direction (review round 1, defect 1):
every fetch and every push addresses the URL itself, never a remote *name* in the
canonical clone — a test run pointing ``fork_url`` at a throwaway fork must not push
into whatever ``origin`` happens to be there. Fetched heads live under
``refs/fork-first/*``; the canonical clone's own ``main``/tracking refs are touched
only when its ``origin`` actually IS the configured fork. The same rule governs the
live checkout (review round 2, defect 1): its ``origin`` must already be one of the
two configured repos — the fork (normal) or upstream (the pre-retarget state step 4
switches, requirement 9). A third origin stops the whole run before any fetch or
push: pushing anyway would leave live off the pushed commit with an incoherent pair
of remotes.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)

STATE_FILENAME = "hermes-fork-first.json"
# Ref namespace the fork-first flow owns inside the canonical clone. Both sides are
# fetched BY URL into these refs (never ``git fetch <remote-name>``), so a configured
# ``fork_url`` that differs from the canonical clone's ``origin`` steers everything.
REF_PREFIX = "refs/fork-first"
# Canonical-clone locations tried when ``updates.canonical_clone`` is unset, newest
# SOP move first: the fleet moved its shared clone from ~/work/hermes-agent to
# ~/repos/elight/hermes-agent, so a host that has moved, is mid-move, or never
# moved all resolve. A host with none of them simply self-disables, as before.
CANONICAL_CANDIDATES = ("~/repos/elight/hermes-agent", "~/work/hermes-agent")
DEFAULT_BOARD = "hermes-agent"
DEFAULT_ASSIGNEE = "code-monkey"
_STOP_STATUSES = ("dirty", "origin-mismatch", "no-network", "conflict", "push-rejected", "failed")

# The fallback merge identity, used only when the canonical clone has none configured.
_FALLBACK_IDENTITY = ("Hermes Fork Updater", "fork-updater@localhost")


@dataclass
class ForkFirstSpec:
    live_root: Path
    canonical: Path
    fork_url: str
    upstream_url: str
    branch: str = "main"
    board: str = DEFAULT_BOARD
    assignee: str = DEFAULT_ASSIGNEE


@dataclass
class ForkFirstOutcome:
    status: str  # ok | skipped | dirty | origin-mismatch | no-network | conflict | push-rejected | failed
    message: str = ""
    old_live_sha: Optional[str] = None
    fork_before: Optional[str] = None
    fork_after: Optional[str] = None
    upstream_sha: Optional[str] = None
    merged: bool = False
    retargeted: bool = False
    canonical_updated: bool = False
    conflict_files: list = field(default_factory=list)
    dirty_files: list = field(default_factory=list)
    card_filed: bool = False

    @property
    def exit_code(self) -> int:
        return 1 if self.status in _STOP_STATUSES else 0


def _default_git(cwd, args, *, timeout: int = 600):
    """The updater's own git runner (custody: lock-fd semantics, no-prompt env)."""
    from hermes_cli._subprocess_compat import no_prompt_git_kwargs
    from hermes_cli.update_cmd import _base_git_cmd
    from hermes_cli.update_custody import run_git

    kwargs = dict(
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd),
        timeout=timeout,
    )
    kwargs.update(no_prompt_git_kwargs())
    return run_git(_base_git_cmd(), list(args), **kwargs)


def _out(git, cwd, args, *, timeout: int = 600) -> Optional[str]:
    proc = git(cwd, args, timeout=timeout)
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else None


def _norm_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    return url.removesuffix(".git")


def state_path(root, *, git: Optional[Callable] = None) -> Path:
    """The run-state file, in the live checkout's git common dir (next to the update lock)."""
    runner = git or _default_git
    common = _out(
        runner,
        root,
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        timeout=30,
    )
    return (Path(common) if common else Path(root) / ".git") / STATE_FILENAME


def _resolve_canonical(section) -> Path:
    """``updates.canonical_clone`` wins; else the first SOP candidate present."""
    configured = str(section.get("canonical_clone") or "").strip()
    if configured:
        return Path(configured).expanduser()
    for candidate in CANONICAL_CANDIDATES:
        path = Path(candidate).expanduser()
        if (path / ".git").exists() or (path / "HEAD").exists():
            return path
    return Path(CANONICAL_CANDIDATES[0]).expanduser()


def spec_from_config(echo: Callable[[str], None] = print) -> Optional[ForkFirstSpec]:
    """Resolve the ``updates:`` section into a spec; ``None`` disables the feature."""
    try:
        from hermes_cli.update_cmd import _updates_config

        section = _updates_config()
    except (ImportError, OSError, ValueError, AttributeError) as exc:
        log.warning("fork-first: updates config unreadable (%s); feature disabled", exc)
        return None
    if section.get("fork_first") is False:
        return None
    canonical = _resolve_canonical(section)
    if not (canonical / ".git").exists() and not (canonical / "HEAD").exists():
        return None
    fork_url = str(section.get("fork_url") or "").strip()
    upstream_url = str(section.get("upstream_url") or "").strip()
    canonical_git = _default_git
    if not fork_url:
        fork_url = (
            _out(canonical_git, canonical, ["remote", "get-url", "origin"], timeout=30)
            or ""
        ).strip()
    if not upstream_url:
        upstream_url = (
            _out(
                canonical_git, canonical, ["remote", "get-url", "upstream"], timeout=30
            )
            or ""
        ).strip()
    if not fork_url or not upstream_url:
        echo(
            f"ℹ fork-first update disabled: canonical clone {canonical} lacks origin/upstream remotes"
        )
        return None
    if _norm_url(fork_url) == _norm_url(upstream_url):
        echo(
            f"ℹ fork-first update disabled: fork_url and upstream_url are the same repo ({fork_url})."
        )
        return None
    return ForkFirstSpec(
        live_root=Path(_live_root()),
        canonical=canonical,
        fork_url=fork_url,
        upstream_url=upstream_url,
        branch=str(section.get("branch") or "main"),
        board=str(section.get("kanban_board") or DEFAULT_BOARD),
        assignee=str(section.get("kanban_assignee") or DEFAULT_ASSIGNEE),
    )


def _live_root() -> str:
    # The checkout this code lives in IS the live checkout the gateway runs.
    import hermes_cli

    return str(Path(hermes_cli.__file__).resolve().parents[1])


def fork_first_preflight(
    args, gateway_mode: bool = False
) -> Optional[ForkFirstOutcome]:
    """Update-phase hook: bring the fork's main up to date BEFORE anything moves.

    ``--check`` never reaches here: ``main.cmd_update`` routes it in
    ``_update_preflight_handled`` before ``_cmd_update_impl`` runs at all.
    Returns the outcome (or ``None`` when the step does not apply). Stops the update
    with a non-zero exit in every refusal case; the caller's receipt/marker machinery
    at the command boundary records it.
    """
    if (
        getattr(args, "hard_repair", False)
        or getattr(args, "repo", None)
        or getattr(args, "branch", None)
        or getattr(args, "check", False)
    ):
        return None  # custom repo / explicit channel / repair / check: not this flow
    if sys.platform == "darwin" or sys.platform == "win32" or not shutil.which("git"):
        return None  # the zip/store updater owns those platforms
    # Isolation (t_ee3785a1 live audit): this step applies only when the checkout being
    # updated IS the checkout this code lives in. Upstream tests patch ``PROJECT_ROOT``
    # to a sandbox and dev flows move other trees; on a fleet host (the canonical clone
    # exists) reaching ``spec_from_config`` from such a run would execute git inside the
    # real canonical clone — escaping their sandbox into the real repository.
    from hermes_cli import update_cmd as _cmd_mod

    try:
        target_root = Path(str(_cmd_mod._m().PROJECT_ROOT)).resolve()
    except (AttributeError, OSError, TypeError):
        return None
    if target_root != Path(_live_root()).resolve():
        return None  # the update targets another checkout: production is not at stake
    spec = spec_from_config()
    if spec is None:
        return None
    outcome = run_fork_first(spec)
    if outcome.status == "ok":
        _write_state(spec, outcome)
    if outcome.exit_code:
        from hermes_cli.update_cmd_common import _record_stop

        _record_stop(f"fork_first_{outcome.status}")
        sys.exit(outcome.exit_code)
    return outcome


def _write_state(spec: ForkFirstSpec, outcome: ForkFirstOutcome) -> None:
    # Capture the live gateway PIDs now, before the flow restarts anything: the post-
    # restart guard needs pre-restart membership to tell a killed gateway (``down``)
    # from a stale state file left by a long-dead one.
    pids: list = []
    with suppress(Exception):
        pids = [
            r["pid"] for r in (_fleet_probe() or []) if isinstance(r.get("pid"), int)
        ]
    with suppress(OSError):
        path = state_path(spec.live_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "old_live_sha": outcome.old_live_sha,
                    "target": outcome.fork_after,
                    "upstream_sha": outcome.upstream_sha,
                    "merged": outcome.merged,
                    "canonical_updated": outcome.canonical_updated,
                    "retargeted": outcome.retargeted,
                    "pre_restart_pids": pids,
                }
            ),
            encoding="utf-8",
        )


# --------------------------------------------------------------------------- the work


def run_fork_first(
    spec: ForkFirstSpec,
    *,
    git: Optional[Callable] = None,
    kanban_file: Optional[Callable] = None,
    echo: Callable[[str], None] = print,
) -> ForkFirstOutcome:
    """Fetch both sides, merge upstream into our main in a temp worktree, push, retarget.

    Never touches the live checkout except origin bookkeeping; never rebases, resets or
    force-pushes ``main``; on conflict/push-rejection files a kanban card and stops.
    """
    git = git or _default_git
    file_card = kanban_file or _file_kanban_card
    live, canonical = spec.live_root, spec.canonical
    outcome = ForkFirstOutcome(status="ok")

    # 1. Refuse a dirty live checkout before changing ANYTHING (t_ce243dee class of loss).
    dirty = _dirty_paths(git, live)
    if dirty:
        outcome.status, outcome.dirty_files = "dirty", dirty
        echo("✗ fork-first update stopped: the live checkout has uncommitted changes:")
        for f in dirty:
            echo(f"    {f}")
        echo(
            "  Commit or remove them first. They are NOT stashed and carried across branches."
        )
        return outcome
    outcome.old_live_sha = _out(git, live, ["rev-parse", "HEAD"], timeout=30)

    # 1b. The live checkout's origin must already be one of the two configured repos:
    #     the fork (normal) or upstream (today's production state; step 4 retargets).
    #     A THIRD origin is someone's deliberate setup this flow cannot land the pushed
    #     commit onto — refuse BEFORE any fetch/merge/push (review round 2, defect 1:
    #     pushing first and printing "left alone" afterwards left live off the pushed
    #     commit, skipped the health guard, and exited successfully).
    live_origin_url = _out(git, live, ["remote", "get-url", "origin"], timeout=30) or ""
    if _norm_url(live_origin_url) not in (
        _norm_url(spec.fork_url),
        _norm_url(spec.upstream_url),
    ):
        outcome.status = "origin-mismatch"
        outcome.message = (
            f"live checkout origin {_short(live_origin_url) or '(no origin remote)'} is neither "
            f"the configured fork ({spec.fork_url}) nor upstream ({spec.upstream_url})"
        )
        echo("✗ fork-first update stopped: the live checkout's origin is a third repository.")
        echo(f"    live origin:         {live_origin_url or '(no origin remote)'}")
        echo(f"    configured fork:     {spec.fork_url}")
        echo(f"    configured upstream: {spec.upstream_url}")
        echo("    Nothing was fetched, merged or pushed; production is unchanged.")
        echo("    Fix: point the live checkout's origin at the configured fork, or set")
        echo("    updates.fork_url to the repository this checkout actually tracks.")
        return outcome

    # 2. Fetch both sides in the canonical clone. No network -> clean failure.
    refs = _fetch_both_sides(git, canonical, spec, outcome, echo)
    if refs is None:
        return outcome
    fork_sha, upstream_sha = refs

    # 3. Merge upstream into our main in a throwaway worktree and push (one retry).
    new_main = _merge_and_push(
        git, canonical, spec, outcome, file_card, fork_sha, upstream_sha, echo
    )
    if new_main is None:
        return outcome  # stopped with a card (or a loud failure); production untouched
    outcome.fork_after = new_main

    # 4/5. Put the live checkout and the canonical clone on the pushed commit.
    _retarget_live(git, live, spec, new_main, outcome, echo)
    _fast_forward_canonical(git, canonical, spec, new_main, outcome, echo)
    echo(
        f"✓ fork-first: our main at {_short(new_main)}"
        + (
            f" (merged upstream {_short(upstream_sha)})"
            if outcome.merged
            else " (upstream unchanged)"
        )
    )
    return outcome


def _fetch_both_sides(git, canonical, spec, outcome, echo):
    """Fetch fork and upstream main in the canonical clone BY URL; (fork_sha, up_sha) or None.

    The configured URLs, never the canonical clone's remote names: in the card's
    test-Hermes flow ``fork_url`` is a throwaway fork whose commits must not be
    confused with (or pushed into) whatever ``origin`` the canonical clone holds.
    """
    heads = {}
    for label, url in (("fork", spec.fork_url), ("upstream", spec.upstream_url)):
        proc = git(
            canonical,
            [
                "fetch",
                "--force",
                url,
                f"+refs/heads/{spec.branch}:{REF_PREFIX}/{label}/{spec.branch}",
            ],
            timeout=900,
        )
        if proc is None or proc.returncode != 0:
            err = (
                (proc.stderr.strip().splitlines() or ["unknown git error"])[-1]
                if proc
                else "git unavailable"
            )
            outcome.status = "no-network"
            outcome.message = f"fetch {label} failed: {err}"
            echo(f"✗ fork-first update stopped: cannot fetch {label} ({url}).")
            echo(f"  {err}")
            echo("  Nothing was merged, pushed, or moved; production is unchanged.")
            return None
        heads[label] = _out(
            git,
            canonical,
            ["rev-parse", f"{REF_PREFIX}/{label}/{spec.branch}"],
            timeout=30,
        )
    fork_sha, upstream_sha = heads["fork"], heads["upstream"]
    outcome.fork_before, outcome.upstream_sha = fork_sha, upstream_sha
    if not fork_sha or not upstream_sha:
        outcome.status = "no-network"
        echo(f"✗ fork-first update stopped: missing refs in {canonical} after fetch.")
        return None
    return fork_sha, upstream_sha


def _canonical_origin_is_fork(git, canonical: Path, spec: ForkFirstSpec) -> bool:
    """True when the canonical clone's own ``origin`` IS the configured fork (the
    normal fleet config). Only then may the flow refresh the clone's
    ``refs/remotes/origin/*`` or fast-forward its ``main``: a run configured for a
    different fork (the test-Hermes flow, ``updates.fork_url`` pointing elsewhere)
    must leave the fleet clone's own refs and main alone (review round 1, defect 1).
    """
    url = _out(git, canonical, ["remote", "get-url", "origin"], timeout=30) or ""
    return bool(url) and _norm_url(url) == _norm_url(spec.fork_url)


def _merge_and_push(
    git, canonical, spec, outcome, file_card, fork_sha, upstream_sha, echo
):
    """Merge upstream main into our main in a throwaway worktree and push it.

    Returns the new main sha, or None when the step stopped (status set, card filed
    where due); the live checkout was not touched in that case.
    """
    ahead = _out(
        git,
        canonical,
        ["rev-list", "--count", f"{fork_sha}..{upstream_sha}"],
        timeout=60,
    )
    if (ahead or "0") == "0":
        outcome.merged = False
        return fork_sha  # upstream adds nothing; our main already carries everything
    outcome.merged = True
    tmp = Path(tempfile.mkdtemp(prefix="hermes-fork-merge-"))
    tmp.rmdir()
    wt_proc = git(
        canonical, ["worktree", "add", "--detach", str(tmp), fork_sha], timeout=300
    )
    wt_ok = wt_proc is not None and wt_proc.returncode == 0
    pushed_ok = False
    pushed_sha: Optional[str] = None
    try:
        if not wt_ok:
            outcome.status = "failed"
            echo(
                "✗ fork-first update stopped: could not create the merge worktree in the canonical clone."
            )
            return None
        for attempt in (1, 2):
            rc = _merge_upstream(git, tmp, upstream_sha)
            if rc == "conflict":
                outcome.status, outcome.conflict_files = (
                    "conflict",
                    _conflict_files(git, tmp),
                )
                with suppress(Exception):
                    git(tmp, ["merge", "--abort"])
                break
            if rc != "ok":
                outcome.status = "failed"
                outcome.message = "git merge upstream failed (see git output above)"
                echo(
                    "✗ fork-first update stopped: merging upstream into our main failed."
                )
                return None
            proc = git(
                tmp,
                ["push", spec.fork_url, f"HEAD:refs/heads/{spec.branch}"],
                timeout=900,
            )
            if proc is not None and proc.returncode == 0:
                pushed_ok = True
                # Pushes address spec.fork_url — the canonical clone's remote NAME
                # ``origin`` is not necessarily the configured fork (review round 1,
                # defect 1). A detached-HEAD push to a URL refreshes nothing, so keep
                # the refs the flow reads honest; the clone's own origin tracking ref
                # is refreshed only when its origin IS the configured fork.
                pushed_sha = _out(git, tmp, ["rev-parse", "HEAD"], timeout=30)
                if pushed_sha:
                    git(
                        canonical,
                        ["update-ref", f"{REF_PREFIX}/fork/{spec.branch}", pushed_sha],
                        timeout=30,
                    )
                    if _canonical_origin_is_fork(git, canonical, spec):
                        git(
                            canonical,
                            [
                                "update-ref",
                                f"refs/remotes/origin/{spec.branch}",
                                pushed_sha,
                            ],
                            timeout=30,
                        )
                break
            if attempt == 2:
                outcome.status = "push-rejected"
                outcome.message = (
                    (proc.stderr.strip().splitlines() or ["rejected"])[-1]
                    if proc
                    else "rejected"
                )
                break
            # Rejected once: our main moved elsewhere. Refetch and redo the merge once.
            echo("↻ push rejected — our main moved; fetching and re-merging once.")
            git(
                canonical,
                [
                    "fetch",
                    "--force",
                    spec.fork_url,
                    f"+refs/heads/{spec.branch}:{REF_PREFIX}/fork/{spec.branch}",
                ],
                timeout=900,
            )
            fresh = _out(
                git,
                canonical,
                ["rev-parse", f"{REF_PREFIX}/fork/{spec.branch}"],
                timeout=30,
            )
            if not fresh:
                outcome.status, outcome.message = (
                    "push-rejected",
                    "our main unreadable after refetch",
                )
                break
            # Reset the THROWAWAY worktree only — main itself is never reset.
            git(tmp, ["reset", "--hard", fresh])
    finally:
        with suppress(Exception):
            git(canonical, ["worktree", "remove", "--force", str(tmp)])
        with suppress(Exception):
            git(canonical, ["worktree", "prune"])
    if not pushed_ok:
        if outcome.status == "ok":
            outcome.status = "failed"
        outcome.card_filed = _stop_with_card(
            spec, git, canonical, file_card, outcome, echo
        )
        return None
    # The temp worktree is gone; trust the sha recorded at push time, falling back
    # to the ref the flow owns (updated with the same value), then the merge base.
    return (
        pushed_sha
        or _out(
            git,
            canonical,
            ["rev-parse", f"{REF_PREFIX}/fork/{spec.branch}"],
            timeout=30,
        )
        or fork_sha
    )


def _retarget_live(git, live, spec, new_main, outcome, echo) -> None:
    """Point the live checkout at the fork (it may still point at upstream today) and
    fetch the pushed commit into it so the existing update flow lands exactly on it."""
    origin_url = _out(git, live, ["remote", "get-url", "origin"], timeout=30) or ""
    if _norm_url(origin_url) == _norm_url(spec.upstream_url):
        if git(live, ["remote", "set-url", "origin", spec.fork_url]).returncode != 0:
            echo(
                "⚠ fork-first: could not retarget the live checkout's origin at the fork."
            )
        else:
            outcome.retargeted = True
            echo(
                f"↪ live checkout origin retargeted: {_short(origin_url)} -> {_short(spec.fork_url)}"
            )
    elif _norm_url(origin_url) != _norm_url(spec.fork_url):
        # Unreachable via run_fork_first: step 1b refuses a third origin before
        # anything is fetched or pushed. Kept as a defensive no-op in case origin
        # somehow moves mid-update: do NOT fetch a repo we do not recognise — that
        # is exactly what would land live off the pushed commit.
        echo(
            f"⚠ fork-first: live origin is {_short(origin_url) or '(none)'} (neither fork nor "
            "upstream); not fetching it. The update's own move will stop or be flagged."
        )
        return
    _ensure_remote(git, live, "upstream", spec.upstream_url)
    # update-ref cannot write a ref for an object the repo does not have yet; FETCH the
    # pushed commit into the live checkout instead. The existing update flow's own fetch
    # is then a no-op and its merge lands exactly here.
    proc = git(
        live,
        [
            "fetch",
            "--force",
            "origin",
            f"+refs/heads/{spec.branch}:refs/remotes/origin/{spec.branch}",
        ],
        timeout=900,
    )
    if proc is None or proc.returncode != 0:
        echo(
            "⚠ fork-first: live checkout could not fetch the new main; the update's own fetch will."
        )


def _fast_forward_canonical(git, canonical, spec, new_main, outcome, echo) -> None:
    """Fast-forward the canonical clone's main. Its worktrees are untouched by a
    main-worktree ff; a diverged/dirty main checkout (or a non-main HEAD) only warns."""
    if not _canonical_origin_is_fork(git, canonical, spec):
        echo(
            "ℹ fork-first: canonical clone origin is not the configured fork; main not fast-forwarded."
        )
        return
    head_ref = _out(git, canonical, ["symbolic-ref", "--quiet", "HEAD"], timeout=30)
    if head_ref != f"refs/heads/{spec.branch}":
        echo(
            f"⚠ fork-first: canonical clone is on {head_ref or 'detached HEAD'}; main not fast-forwarded."
        )
        return
    proc = git(canonical, ["merge", "--ff-only", new_main], timeout=120)
    outcome.canonical_updated = proc is not None and proc.returncode == 0
    if not outcome.canonical_updated:
        echo(
            "⚠ fork-first: canonical clone main not fast-forwarded (dirty or diverged); left as-is."
        )


def _dirty_paths(git, root) -> list:
    """Every *tracked* uncommitted path (``--porcelain -z -uno``: stable format,
    no quoting games). Untracked scratch is deliberately not a blocker: no
    checkout can destroy it, and the live tree carries it permanently — counting
    it would veto every future update (live audit, 2026-12-02)."""
    proc = git(
        root, ["status", "--porcelain", "-z", "--untracked-files=no"], timeout=60
    )
    raw = getattr(proc, "stdout", None) or ""
    parts, paths = raw.split("\0"), []
    i = 0
    while i < len(parts):
        rec = parts[i]
        if not rec:
            i += 1
            continue
        xy, path = rec[:2], rec[3:]
        if xy[:1] in ("R", "C") and i + 1 < len(parts) and parts[i + 1]:
            i += 1  # rename/copy: the very next record is the destination path
            path = parts[i]
        paths.append(path)
        i += 1
    return paths


def _merge_identity(git, canonical: Path) -> list:
    name = (
        _out(git, canonical, ["config", "--get", "user.name"], timeout=30)
        or _FALLBACK_IDENTITY[0]
    )
    email = (
        _out(git, canonical, ["config", "--get", "user.email"], timeout=30)
        or _FALLBACK_IDENTITY[1]
    )
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


def _merge_upstream(git, worktree: Path, upstream_sha: str) -> str:
    proc = git(
        worktree,
        _merge_identity(git, worktree)
        + ["merge", "--no-ff", "--no-edit", upstream_sha],
        timeout=600,
    )
    if proc is None:
        return "failed"
    if proc.returncode == 0:
        return "ok"
    unmerged = (
        _out(git, worktree, ["diff", "--name-only", "--diff-filter=U"], timeout=60)
        or ""
    )
    if unmerged.strip():
        return "conflict"
    err = (getattr(proc, "stderr", "") or "").strip().splitlines()
    if err:
        print(f"  git merge: {err[-1]}")
    return "failed"


def _conflict_files(git, worktree: Path) -> list:
    out = (
        _out(git, worktree, ["diff", "--name-only", "--diff-filter=U"], timeout=60)
        or ""
    )
    return [line for line in out.splitlines() if line.strip()]


def _stop_with_card(
    spec: ForkFirstSpec, git, canonical: Path, file_card, outcome, echo
) -> bool:
    if outcome.status == "conflict":
        title = f"Hermes update: merge conflict merging upstream {outcome.upstream_sha[:10]} into {spec.branch}"
        lines = [
            f"Upstream commit: {outcome.upstream_sha}",
            f"Our {spec.branch} commit: {outcome.fork_before}",
            "",
            "Conflicting files:",
            *[f"- {f}" for f in outcome.conflict_files],
            "",
            "`hermes update` stopped; production is unchanged (live checkout untouched).",
        ]
    elif outcome.status == "push-rejected":
        title = f"Hermes update: push rejected merging upstream {outcome.upstream_sha[:10]} into {spec.branch}"
        lines = [
            f"Upstream commit: {outcome.upstream_sha}",
            f"Our {spec.branch} commit: {outcome.fork_before}",
            "",
            f"Push still rejected after one re-merge: {outcome.message}",
            "`hermes update` stopped; production is unchanged (live checkout untouched).",
        ]
    else:
        return False
    echo(
        f"\n✗ Hermes update stopped: {outcome.status} merging upstream {outcome.upstream_sha[:10]} into {spec.branch}."
    )
    echo(
        "  Production is unchanged: nothing was pushed and the live checkout was not touched."
    )
    body = "\n".join(lines)
    try:
        filed = bool(file_card(spec, title=title, body=body))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("fork-first: kanban card filing failed: %s", exc, exc_info=True)
        filed = False
    if filed:
        echo(
            f'📋 Kanban card filed: "{title}" (board {spec.board}, assignee {spec.assignee})'
        )
    else:
        echo("⚠ Could not file the kanban card; details follow:")
        echo(body)
    return filed


def _card_child_env() -> dict:
    """Environment for the card-filing child: the updater's environment MINUS this
    process's kanban identity. The conflict card must be filed by whoever ran the
    update, never attributed to (or scoped into) a dispatched worker's card — the
    update may run from the CLI, the gateway, or a scheduled job (review round 1,
    item 5)."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("HERMES_KANBAN_")
        and key != "HERMES_DELEGATED_CHILD_CONTEXT"
    }


def _file_kanban_card(spec: ForkFirstSpec, *, title: str, body: str) -> bool:
    hermes = shutil.which("hermes")
    cmd = [hermes] if hermes else [sys.executable, "-m", "hermes_cli.main"]
    cmd += [
        "kanban",
        "--board",
        spec.board,
        "create",
        title,
        "--body-file",
        "-",
        "--assignee",
        spec.assignee,
        "--created-by",
        "hermes-update",
    ]
    proc = subprocess.run(
        cmd,
        input=body,
        capture_output=True,
        text=True,
        timeout=120,
        env=_card_child_env(),
        check=False,
    )
    return proc.returncode == 0


def _ensure_remote(git, root: Path, name: str, url: str) -> None:
    current = _out(git, root, ["remote", "get-url", name], timeout=30)
    if current is None:
        git(root, ["remote", "add", name, url], timeout=30)
    elif _norm_url(current) != _norm_url(url):
        git(root, ["remote", "set-url", name, url], timeout=30)


def _short(value: Optional[str]) -> str:
    if not value:
        return "?"
    return (
        value[:10]
        if len(value) == 40 and all(c in "0123456789abcdef" for c in value)
        else value
    )


# ------------------------------------------------------------------- post-restart guard


def guard_gateway_health_after_restart(
    root,
    *,
    probe: Optional[Callable] = None,
    restart: Optional[Callable] = None,
    settle_seconds: float = 90.0,
    poll_seconds: float = 5.0,
    git: Optional[Callable] = None,
    echo: Callable[[str], None] = print,
) -> None:
    """Post-restart hook: summarize the update; roll back the live checkout if the
    gateway fleet did not come back healthy on the new commit.

    One-shot: the state file is consumed up front, so a re-run never rolls back twice.
    Fail-open when health cannot be proven at all (no fleet rows) — the probe must be
    positively ill (``down``/``stale`` rows) before production is moved back.
    """
    path = state_path(root, git=git)
    if not path.exists():
        return
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        return
    path.unlink(missing_ok=True)
    git = git or _default_git
    old, target = state.get("old_live_sha"), state.get("target")
    head = _out(git, root, ["rev-parse", "HEAD"], timeout=30) or "?"
    echo("── fork-first summary")
    echo(f"   live commit: {(old or '?')[:10]} -> {head[:10]}")
    echo(
        f"   upstream: {'merged ' + state['upstream_sha'][:10] if state.get('merged') and state.get('upstream_sha') else 'upstream unchanged'}"
    )
    echo(
        f"   canonical clone: {'updated' if state.get('canonical_updated') else 'not updated'}"
    )
    if not old or head != target:
        echo(
            "ℹ live checkout is not on the update's target commit; no rollback attempted."
        )
        return
    if probe is None:
        pre_pids = state.get("pre_restart_pids") or []
        probe = lambda: _fleet_probe(pre_pids)
    if restart is None:
        restart = _restart_fleet_once

    deadline = time.monotonic() + settle_seconds
    rows, ill, probe_failed = [], [], False
    while True:
        try:
            rows = list(probe() or [])
        except Exception as exc:
            rows, probe_failed = [], True
            log.warning("fork-first: fleet probe failed", exc_info=True)
            echo(f"⚠ fork-first: fleet probe raised {type(exc).__name__}: {exc}")
        ill = [r for r in rows if r.get("state") in ("down", "stale")]
        if ill or (
            rows and all(r.get("state") in ("current", "restart_pending") for r in rows)
        ):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_seconds)
    if ill:
        echo(
            "✗✗ fork-first: the gateway fleet did NOT come back healthy on the new commit:"
        )
        for r in ill:
            echo(
                f"    profile={r.get('profile')} state={r.get('state')} code={str(r.get('code_sha'))[:10]}"
            )
        _rollback(git, root, old, restart, echo)
        sys.exit(1)
    if probe_failed:
        echo(
            "⚠ fork-first: fleet health unverifiable (probe failing); leaving production on the new commit."
        )
    elif not rows:
        echo(
            "⚠ fork-first: fleet health unverifiable (no gateway rows); leaving production on the new commit."
        )
    else:
        echo("✓ fork-first: fleet healthy on the new commit.")


def _rollback(git, root, old_sha: str, restart, echo) -> None:
    if (
        _out(git, root, ["status", "--porcelain", "--untracked-files=no"], timeout=60)
        or ""
    ).strip():
        echo(
            "✗ rollback SKIPPED: the live checkout has uncommitted changes; not touching it."
        )
        echo(
            f"  Manual recovery: git -C {root} checkout --detach {old_sha[:10]} && hermes gateway restart"
        )
        return
    proc = git(root, ["checkout", "--force", "--detach", old_sha], timeout=300)
    if proc is None or proc.returncode != 0:
        echo(f"✗ rollback FAILED: could not check out {old_sha[:10]}.")
        return
    echo(
        f"↩ live checkout rolled back to {old_sha[:10]}; restarting the fleet once more."
    )
    try:
        restart()
    except Exception as exc:
        log.warning("fork-first: rollback restart failed", exc_info=True)
        echo(f"✗ the rollback restart raised {type(exc).__name__}: {exc}")


def _fleet_probe(pre_restart_pids=None):
    from hermes_cli.update_receipt import collect_fleet_versions

    return collect_fleet_versions(pre_restart_pids=list(pre_restart_pids or []))


def _restart_fleet_once() -> None:
    from hermes_cli.update_cmd_fleet import _restart_gateway_fleet_after_update

    _restart_gateway_fleet_after_update(None, False)
