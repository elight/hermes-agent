"""t_ee3785a1 — fork-first update: `hermes update` must land on Evan's fork's main.

Every case builds throwaway git repos in tmp_path standing in for upstream, the fork,
the canonical clone (origin=fork, upstream=upstream) and the live checkout (origin
still upstream, today's broken state). Nothing here touches real remotes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli.update_fork_first import (
    ForkFirstOutcome,
    ForkFirstSpec,
    guard_gateway_health_after_restart,
    run_fork_first,
    spec_from_config,
    state_path,
)


# --------------------------------------------------------------------------- fixtures


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _commit_file(repo: Path, name: str, content: str, msg: str | None = None) -> str:
    (repo / name).write_text(content)
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", msg or f"touch {name}")
    return _run_git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def world(tmp_path: Path):
    """upstream.git / fork.git bare; upstream_w/fork_w work clones; canonical clone
    (origin=fork, upstream=upstream); live checkout whose origin still rides upstream."""
    up_bare = tmp_path / "upstream.git"
    _run_git(tmp_path, "init", "--bare", "-b", "main", str(up_bare))
    up_w = tmp_path / "upstream_w"
    _run_git(tmp_path, "clone", str(up_bare), str(up_w))
    base_sha = _commit_file(up_w, "README.md", "common\n")
    _run_git(up_w, "push", "origin", "main")

    fork_bare = tmp_path / "fork.git"
    _run_git(tmp_path, "init", "--bare", "-b", "main", str(fork_bare))
    fork_w = tmp_path / "fork_w"
    _run_git(tmp_path, "clone", str(up_bare), str(fork_w))
    _run_git(fork_w, "push", str(up_bare), "refs/heads/main:refs/heads/main")
    ours_sha = _commit_file(
        fork_w, "ours.txt", "our fix #21\n", "fix(telegram): our fix (#21)"
    )
    _run_git(fork_w, "push", str(fork_bare), "main:main")

    canonical = tmp_path / "canonical"
    _run_git(tmp_path, "clone", str(fork_bare), str(canonical))
    _run_git(canonical, "remote", "add", "upstream", str(up_bare))
    _run_git(canonical, "fetch", "upstream", "main")

    live = tmp_path / "live"
    _run_git(tmp_path, "clone", str(up_bare), str(live))

    spec = ForkFirstSpec(
        live_root=live,
        canonical=canonical,
        fork_url=str(fork_bare),
        upstream_url=str(up_bare),
        board="hermes-agent",
        assignee="code-monkey",
    )
    return {
        "tmp": tmp_path,
        "up_bare": up_bare,
        "up_w": up_w,
        "fork_bare": fork_bare,
        "fork_w": fork_w,
        "canonical": canonical,
        "live": live,
        "spec": spec,
        "base_sha": base_sha,
        "ours_sha": ours_sha,
    }


def _remote_main(bare: Path) -> str:
    return _run_git(bare, "rev-parse", "refs/heads/main")


def _live_origin_url(live: Path) -> str:
    return _run_git(live, "remote", "get-url", "origin")


def _parents(repo: Path, sha: str) -> list[str]:
    out = _run_git(repo, "rev-list", "--parents", "-n", "1", sha)
    return out.split()[1:]


class KanbanSeam:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, spec, *, title, body):
        # spec is recorded too: review round 1 (item 4) — a filing seam that ignores
        # it lets board/assignee/title-format drift go unobserved.
        self.calls.append({"spec": spec, "title": title, "body": body})
        return True


# --------------------------------------------------------------------------- cases


def test_upstream_ahead_merges_pushes_retargets_and_ffs_canonical(world):
    """Case 1 + 9: upstream new, clean merge; fork main gets it; live origin -> fork;
    canonical clone fast-forwarded; live can then ride the pushed commit."""
    up_new = _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    kanban = KanbanSeam()

    outcome = run_fork_first(world["spec"], kanban_file=kanban)

    assert outcome.status == "ok", outcome.message
    assert outcome.merged is True and outcome.upstream_sha == up_new
    assert not kanban.calls  # clean path files nothing
    new_main = _remote_main(world["fork_bare"])
    assert new_main == outcome.fork_after
    # the merge has BOTH sides as parents and is not a fast-forward of either
    assert len(_parents(world["canonical"], new_main)) == 2
    _run_git(
        world["canonical"], "merge-base", "--is-ancestor", world["ours_sha"], new_main
    )
    # case 9: live origin now points at the fork, upstream remote added, tracking ref set
    assert _live_origin_url(world["live"]) == str(world["fork_bare"])
    assert str(world["up_bare"]) in _run_git(world["live"], "remote", "-v")
    assert _run_git(world["live"], "rev-parse", "refs/remotes/origin/main") == new_main
    # canonical clone main fast-forwarded onto the pushed commit
    assert _run_git(world["canonical"], "rev-parse", "HEAD") == new_main
    # the existing update flow's move (merge --ff-only origin/main) lands live on it
    _run_git(world["live"], "merge", "--ff-only", "refs/remotes/origin/main")
    assert _run_git(world["live"], "rev-parse", "HEAD") == new_main
    assert (world["live"] / "ours.txt").exists() and (
        world["live"] / "theirs.txt"
    ).exists()
    # the temp merge worktree is gone from the canonical clone
    assert len(_run_git(world["canonical"], "worktree", "list").splitlines()) == 1


def test_upstream_unchanged_no_merge_commit(world):
    """Case 2: nothing new upstream — no merge commit, fork main untouched, live ends on it."""
    before = _remote_main(world["fork_bare"])
    outcome = run_fork_first(world["spec"], kanban_file=KanbanSeam())
    assert outcome.status == "ok" and outcome.merged is False
    assert _remote_main(world["fork_bare"]) == before
    assert outcome.fork_after == before
    assert _live_origin_url(world["live"]) == str(world["fork_bare"])
    _run_git(world["live"], "merge", "--ff-only", "refs/remotes/origin/main")
    assert _run_git(world["live"], "rev-parse", "HEAD") == before


def test_fork_ahead_survives_diverged_merge(world):
    """Case 3: our commits and upstream commits both present after the merge, on live."""
    up_new = _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    outcome = run_fork_first(world["spec"], kanban_file=KanbanSeam())
    assert outcome.status == "ok" and outcome.merged is True
    new_main = _remote_main(world["fork_bare"])
    for ancestor in (world["ours_sha"], up_new):
        check = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, new_main],
            cwd=str(world["canonical"]),
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.returncode == 0, f"{ancestor} not in merged main"
    _run_git(world["live"], "merge", "--ff-only", "refs/remotes/origin/main")
    assert (world["live"] / "ours.txt").read_text() == "our fix #21\n"


def test_merge_conflict_stops_everything_and_files_card(world):
    """Case 4: conflict — nothing pushed, live untouched, card filed with the files, exit 1."""
    _commit_file(world["fork_w"], "shared.txt", "fork line\n")
    _run_git(world["fork_w"], "push", str(world["fork_bare"]), "main:main")
    up_tip = _commit_file(world["up_w"], "shared.txt", "upstream line\n")
    _run_git(world["up_w"], "push", "origin", "main")
    before_fork = _remote_main(world["fork_bare"])
    before_live = _run_git(world["live"], "rev-parse", "HEAD")
    kanban = KanbanSeam()

    outcome = run_fork_first(world["spec"], kanban_file=kanban)

    assert outcome.status == "conflict"
    assert outcome.exit_code == 1
    assert outcome.conflict_files == ["shared.txt"]
    assert _remote_main(world["fork_bare"]) == before_fork  # nothing pushed
    assert _run_git(world["live"], "rev-parse", "HEAD") == before_live
    assert _live_origin_url(world["live"]) == str(world["up_bare"])  # live untouched
    assert len(kanban.calls) == 1
    call = kanban.calls[0]
    # card contract (review round 1, item 4): exact title, both full SHAs, and the
    # board/assignee the filing seam actually received — not a tautology.
    assert call["title"] == (
        f"Hermes update: merge conflict merging upstream {up_tip[:10]} into main"
    )
    assert up_tip in call["body"] and before_fork in call["body"]
    assert "shared.txt" in call["body"]
    assert call["spec"].board == "hermes-agent"
    assert call["spec"].assignee == "code-monkey"
    # no leaked worktrees in the canonical clone
    assert len(_run_git(world["canonical"], "worktree", "list").splitlines()) == 1


def test_fork_url_drives_fetch_and_push_not_the_canonical_remote_names(world):
    """Review round 1, blocking defect 1: `updates.fork_url` must steer the FETCH and
    the PUSH, not only the live origin. With fork_url set to a throwaway fork while
    the canonical clone's own `origin` is the real one (exactly the card's test-Hermes
    flow), the merge lands on the CONFIGURED fork; the canonical clone's origin fork
    does NOT move; the live checkout rides the pushed commit; and the canonical
    clone's main is not fast-forwarded onto a test commit."""
    alt_bare = world["tmp"] / "alt_fork.git"  # stands in for the throwaway TEST fork
    _run_git(world["tmp"], "init", "--bare", "-b", "main", str(alt_bare))
    _run_git(world["fork_w"], "push", str(alt_bare), "main:main")
    up_new = _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    before_real = _remote_main(world["fork_bare"])
    before_alt = _remote_main(alt_bare)
    before_canon = _run_git(world["canonical"], "rev-parse", "HEAD")
    kanban = KanbanSeam()
    spec = ForkFirstSpec(
        live_root=world["live"],
        canonical=world["canonical"],
        fork_url=str(alt_bare),  # differs from the canonical clone's origin on purpose
        upstream_url=str(world["up_bare"]),
        board="hermes-agent",
        assignee="code-monkey",
    )

    outcome = run_fork_first(spec, kanban_file=kanban)

    assert outcome.status == "ok", outcome.message
    assert outcome.merged is True and not kanban.calls
    new_main = _remote_main(alt_bare)
    assert new_main != before_alt, "configured fork_url never received the merge"
    assert new_main == outcome.fork_after
    # the REAL fork (canonical's origin) must not move — that push is the defect
    assert _remote_main(world["fork_bare"]) == before_real
    # the merge carries both sides
    for ancestor in (world["ours_sha"], up_new):
        check = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, new_main],
            cwd=str(world["canonical"]),
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.returncode == 0, f"{ancestor} not in merged main"
    # live rides the CONFIGURED fork, and its tracking ref equals the pushed commit
    # (the leg PE measured False at 9ab4b7d746)
    assert _live_origin_url(world["live"]) == str(alt_bare)
    assert _run_git(world["live"], "rev-parse", "refs/remotes/origin/main") == new_main
    # the fleet's canonical clone main stays off the test commit
    assert _run_git(world["canonical"], "rev-parse", "HEAD") == before_canon
    assert outcome.canonical_updated is False


def test_live_origin_third_repo_refuses_before_any_fetch_or_push(world):
    """Review round 2, blocking defect 1: the live checkout's origin must already be one
    of the two configured repos. Here the live checkout tracks a THIRD repo — exactly
    the card's test-Hermes shape (checkout's origin = the fleet fork while
    ``updates.fork_url`` = a throwaway test fork, PE's probe_live_other.py). The old
    code pushed the merge to the configured fork FIRST, then printed "left alone" and
    fetched the wrong origin: live ended off the pushed commit and the health guard
    skipped itself. Required: refuse before any fetch or push, print both URLs, exit
    non-zero, touch nothing."""
    alt_bare = world["tmp"] / "alt_fork.git"  # the configured (throwaway test) fork
    _run_git(world["tmp"], "init", "--bare", "-b", "main", str(alt_bare))
    _run_git(world["fork_w"], "push", str(alt_bare), "main:main")
    # live rides the fleet fork: neither the configured fork nor upstream.
    _run_git(world["live"], "remote", "set-url", "origin", str(world["fork_bare"]))
    _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    before_fork = _remote_main(world["fork_bare"])
    before_alt = _remote_main(alt_bare)
    before_live = _run_git(world["live"], "rev-parse", "HEAD")
    before_canon = _run_git(world["canonical"], "rev-parse", "HEAD")
    kanban = KanbanSeam()
    lines: list[str] = []
    spec = ForkFirstSpec(
        live_root=world["live"],
        canonical=world["canonical"],
        fork_url=str(alt_bare),
        upstream_url=str(world["up_bare"]),
        board="hermes-agent",
        assignee="code-monkey",
    )

    outcome = run_fork_first(spec, kanban_file=kanban, echo=lines.append)

    assert outcome.status == "origin-mismatch", outcome.status
    assert outcome.exit_code == 1
    # nothing moved anywhere (the three legs PE measured must all read unchanged/False)
    assert _remote_main(alt_bare) == before_alt, "refusal must not push to the configured fork"
    assert _remote_main(world["fork_bare"]) == before_fork
    assert _run_git(world["live"], "rev-parse", "HEAD") == before_live
    assert _live_origin_url(world["live"]) == str(world["fork_bare"])  # not retargeted
    assert _run_git(world["canonical"], "rev-parse", "HEAD") == before_canon
    # the refusal happens BEFORE any fetch: the flow-owned refs do not exist at all
    check = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/fork-first/fork/main"],
        cwd=str(world["canonical"]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode != 0, "a fetch ran despite the required early refusal"
    assert not kanban.calls  # a misconfigured checkout is not a merge conflict
    text = "\n".join(lines)
    assert str(alt_bare) in text and str(world["fork_bare"]) in text  # both URLs printed


def test_channel_flips_to_main_once_live_origin_is_the_fork(world):
    """Review round 1, item 3: the hook runs before upstream's channel resolution, so
    prove the flip it relies on in the throwaway world: with origin at the official
    repo (today's production state) the default channel is `stable`; once preflight
    retargets origin at the fork, the default channel is `main` — our main. The
    end-to-end run through the real ``_cmd_update_impl`` is the agreed test-Hermes
    proof (ship step 3, after review approval).
    """
    from hermes_cli import update_channel

    live = world["live"]
    _run_git(
        live,
        "remote",
        "set-url",
        "origin",
        "https://github.com/NousResearch/hermes-agent.git",
    )
    assert update_channel.default_channel(live) == update_channel.CHANNEL_STABLE
    _run_git(live, "remote", "set-url", "origin", str(world["fork_bare"]))
    assert update_channel.default_channel(live) == update_channel.CHANNEL_MAIN


def test_conflict_card_child_env_is_scrubbed(monkeypatch, tmp_path):
    """Review round 1, item 5: the conflict card is filed by whoever runs the update,
    never under a dispatched worker's kanban identity. The filing child must not
    inherit HERMES_KANBAN_* or HERMES_DELEGATED_CHILD_CONTEXT from the updater."""
    import os

    import hermes_cli.update_fork_first as mod

    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_should_not_leak")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "leaked-board")
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")

    spec = ForkFirstSpec(
        live_root=tmp_path,
        canonical=tmp_path,
        fork_url="https://fork.invalid/r.git",
        upstream_url="https://up.invalid/r.git",
    )
    assert mod._file_kanban_card(spec, title="T", body="B") is True

    env = captured["env"]
    assert env is not None and env is not os.environ
    assert not any(k.startswith("HERMES_KANBAN_") for k in env), sorted(env)
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in env
    assert "PATH" in env  # everything unrelated still flows through


def test_push_rejected_once_retries_and_succeeds(world):
    """Case 5a: fork main moves between our fetch and push — one retry lands it."""
    up_new = _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    # A third party moves the fork mid-flight, exactly when we attempt the push.
    calls = {"push": 0}
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if (
            argv[-3:] == ["push", "origin", "HEAD:refs/heads/main"]
            or "push" in argv[1:3]
        ):
            calls["push"] += 1
            if calls["push"] == 1:
                stranger = world["tmp"] / "third_party"
                _run_git(world["tmp"], "clone", str(world["fork_bare"]), str(stranger))
                _commit_file(stranger, "stranger.txt", "moved fork\n")
                _run_git(stranger, "push", "origin", "main")
        return real_run(argv, **kwargs)

    outcome = run_fork_first(
        world["spec"], kanban_file=KanbanSeam(), git=_make_git(world, fake_run)
    )
    assert outcome.status == "ok" and calls["push"] == 2, outcome.message
    new_main = _remote_main(world["fork_bare"])
    _run_git(
        world["canonical"], "merge-base", "--is-ancestor", up_new, new_main
    )  # raises if not
    _run_git(
        world["canonical"], "merge-base", "--is-ancestor", world["ours_sha"], new_main
    )
    assert (
        world["canonical"] / "stranger.txt"
    ).exists()  # canonical followed to the tip


def test_push_rejected_twice_stops_like_conflict(world):
    """Case 5b: still rejected after the retry — stop the conflict way, nothing pushed by us."""
    _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    before_fork = _remote_main(world["fork_bare"])
    calls = {"push": 0}
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if "push" in argv[1:3]:
            calls["push"] += 1
            stranger = world["tmp"] / f"third_party{calls['push']}"
            _run_git(world["tmp"], "clone", str(world["fork_bare"]), str(stranger))
            _commit_file(stranger, f"stranger{calls['push']}.txt", "moved fork\n")
            _run_git(stranger, "push", "origin", "main")
        return real_run(argv, **kwargs)

    kanban = KanbanSeam()
    outcome = run_fork_first(
        world["spec"], kanban_file=kanban, git=_make_git(world, fake_run)
    )
    assert outcome.status == "push-rejected" and outcome.exit_code == 1
    assert calls["push"] == 2
    assert (
        _remote_main(world["fork_bare"]) != before_fork
    )  # only the strangers moved it
    assert "stranger2.txt" in _run_git(world["fork_bare"], "show", "--stat", "main")
    assert len(kanban.calls) == 1
    assert _live_origin_url(world["live"]) == str(world["up_bare"])  # live untouched
    assert len(_run_git(world["canonical"], "worktree", "list").splitlines()) == 1


def _make_git(world, patched_run):
    """Git seam with the same contract as the module default (cwd, args) -> CompletedProcess,
    but subprocess.run is the caller's."""

    def git(cwd, args, *, timeout=600):
        proc = patched_run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc

    return git


def test_live_dirty_stops_before_anything_changes(world):
    """Case 6: uncommitted *tracked* live edits — stop, list the files, touch
    nothing. Untracked scratch files are NOT the loss risk the card's rule
    targets (a checkout cannot destroy them) and must not appear as blockers."""
    _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    (world["live"] / "README.md").write_text("someone's live edit\n")
    (world["live"] / "scratch.txt").write_text("untracked wip\n")
    before_fork = _remote_main(world["fork_bare"])
    kanban = KanbanSeam()

    outcome = run_fork_first(world["spec"], kanban_file=kanban)

    assert outcome.status == "dirty" and outcome.exit_code == 1
    assert "README.md" in outcome.dirty_files
    assert "scratch.txt" not in outcome.dirty_files
    assert _remote_main(world["fork_bare"]) == before_fork
    assert _live_origin_url(world["live"]) == str(world["up_bare"])
    assert _run_git(world["live"], "status", "--porcelain")  # edits still there
    assert not kanban.calls


def test_untracked_files_alone_do_not_refuse_the_update(world):
    """Live-audit defect (2026-12-02): the live checkout permanently carries
    untracked scratch files. They survive every move untouched (git checkout
    cannot destroy them), so they must not block every future update."""
    _commit_file(world["up_w"], "theirs.txt", "upstream feature\n")
    _run_git(world["up_w"], "push", "origin", "main")
    (world["live"] / "audit-notes.md").write_text("scratch, never committed\n")
    kanban = KanbanSeam()

    outcome = run_fork_first(world["spec"], kanban_file=kanban)

    assert outcome.status == "ok", outcome.message
    assert not outcome.dirty_files
    new_main = _remote_main(world["fork_bare"])
    assert _run_git(world["live"], "rev-parse", "refs/remotes/origin/main") == new_main
    assert (world["live"] / "audit-notes.md").read_text() == "scratch, never committed\n"


def test_check_mode_wiring_never_reaches_the_fork_step(world):
    """Case 7: --check is read-only by construction — the hook lives only in the apply path."""
    import inspect

    from hermes_cli import main as hermes_main
    from hermes_cli import update_cmd

    impl_src = inspect.getsource(update_cmd._cmd_update_impl)
    check_src = inspect.getsource(update_cmd._cmd_update_check)
    router_src = inspect.getsource(hermes_main._update_preflight_handled)
    assert (
        impl_src.count("fork_first_preflight") >= 2
    )  # import + call, both in the apply path
    assert "fork_first_preflight" not in check_src
    assert (
        "fork_first_preflight" not in router_src
    )  # main routes --check away before the apply path
    assert (
        "fork_first"
        not in (Path(update_cmd.__file__).parent / "update_cmd_check.py").read_text()
    )
    # and the module itself refuses a check-mode args namespace outright
    import argparse

    from hermes_cli.update_fork_first import fork_first_preflight

    assert (
        fork_first_preflight(
            argparse.Namespace(check=True, repo=None, hard_repair=False, branch=None)
        )
        is None
    )


def test_hook_runs_no_git_when_the_update_targets_another_checkout(world, monkeypatch):
    """Isolation (t_ee3785a1 live audit): on a host where the canonical clone EXISTS,
    an update aimed at a different checkout than this code's own (upstream tests patch
    ``PROJECT_ROOT`` to a sandbox, dev clones) must run ZERO git commands. Without this
    guard the hook reached ``spec_from_config`` and ran ``git remote get-url`` inside
    the real canonical clone — escaping the test sandbox into the real repository
    (test_update_existing_branch_baseline::test_command_hands_off_after_existing_main_switch).
    """
    import argparse

    from hermes_cli import update_cmd
    from hermes_cli import update_fork_first

    monkeypatch.setattr(
        update_fork_first,
        "CANONICAL_CANDIDATES",
        (str(world["canonical"]), "~/nonexistent-clone"),
    )
    monkeypatch.setattr(update_cmd, "_updates_config", dict)

    calls = []

    def spying_git(cwd, args, **kwargs):
        calls.append((str(cwd), list(args)))
        return subprocess.CompletedProcess(["git"] + list(args), 0, "", "")

    monkeypatch.setattr(update_fork_first, "_default_git", spying_git)

    other = world["live"].parent / "other-checkout"
    other.mkdir(exist_ok=True)
    monkeypatch.setattr(update_cmd._m(), "PROJECT_ROOT", other)

    outcome = update_fork_first.fork_first_preflight(
        argparse.Namespace(check=False, repo=None, hard_repair=False, branch=None)
    )
    assert outcome is None
    assert calls == [], f"hook ran git for an external checkout: {calls}"


def test_preflight_honours_fork_first_off_and_skip_args(world):
    """--check/--hard-repair/--repo/--branch and config off all skip without touching git."""
    import argparse

    from hermes_cli import update_cmd

    spec_for = lambda: world["spec"]
    before_fork = _remote_main(world["fork_bare"])
    for flags in (
        {"repo": "https://elsewhere.invalid/repo"},
        {"hard_repair": True},
        {"branch": "dev"},
    ):
        base = {"check": False, "repo": None, "hard_repair": False, "branch": None}
        base.update(flags)
        outcome = _run_preflight_with(argparse.Namespace(**base), spec_for)
        assert outcome is None or outcome.status in ("skipped", "disabled"), flags
    assert _remote_main(world["fork_bare"]) == before_fork


def _run_preflight_with(args, spec_for):
    """Call the hook with config pinned to the fixture world; return its outcome/None."""
    import hermes_cli.update_fork_first as mod

    orig_spec, orig_run = mod.spec_from_config, mod.run_fork_first
    mod.spec_from_config = lambda: spec_for()
    mod.run_fork_first = lambda spec, **kw: ForkFirstOutcome(status="skipped")
    try:
        return mod.fork_first_preflight(args)
    finally:
        mod.spec_from_config, mod.run_fork_first = orig_spec, orig_run


def test_guard_rolls_back_when_gateway_unhealthy(tmp_path: Path):
    """Case 8: restart came back wrong — checkout the old commit, restart again, fail loudly."""
    live = tmp_path / "live"
    _run_git(tmp_path, "init", "-b", "main", str(live))
    old = _commit_file(live, "app.txt", "old\n")
    _commit_file(live, "app.txt", "new\n")
    new = _run_git(live, "rev-parse", "HEAD")
    state = state_path(live, git=lambda cwd, args, **kw: None)  # non-bare default path
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            {
                "old_live_sha": old,
                "target": new,
                "upstream_sha": None,
                "canonical_updated": True,
            }
        )
    )
    restarts: list = []

    with pytest.raises(SystemExit) as boom:
        guard_gateway_health_after_restart(
            live,
            probe=lambda: [{"profile": "default", "state": "down", "code_sha": None}],
            restart=lambda: restarts.append(True),
            settle_seconds=0.0,
            poll_seconds=0.0,
        )
    assert boom.value.code == 1
    assert _run_git(live, "rev-parse", "HEAD") == old
    assert restarts == [True]
    assert not state.exists()  # consumed: a re-run must not roll back twice


def test_guard_healthy_clears_state_and_keeps_new_code(tmp_path: Path):
    live = tmp_path / "live"
    _run_git(tmp_path, "init", "-b", "main", str(live))
    old = _commit_file(live, "app.txt", "old\n")
    _commit_file(live, "app.txt", "new\n")
    new = _run_git(live, "rev-parse", "HEAD")
    state = state_path(live, git=lambda cwd, args, **kw: None)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            {
                "old_live_sha": old,
                "target": new,
                "upstream_sha": "u" * 40,
                "canonical_updated": False,
            }
        )
    )
    restarts: list = []

    guard_gateway_health_after_restart(
        live,
        probe=lambda: [{"profile": "default", "state": "current", "code_sha": new}],
        restart=lambda: restarts.append(True),
        settle_seconds=0.0,
        poll_seconds=0.0,
    )

    assert _run_git(live, "rev-parse", "HEAD") == new
    assert restarts == []
    assert not state.exists()


def test_guard_fail_open_on_unreadable_fleet(tmp_path: Path):
    """An empty probe cannot prove illness — warn, never roll back on it."""
    live = tmp_path / "live"
    _run_git(tmp_path, "init", "-b", "main", str(live))
    old = _commit_file(live, "app.txt", "old\n")
    _commit_file(live, "app.txt", "new\n")
    new = _run_git(live, "rev-parse", "HEAD")
    state = state_path(live, git=lambda cwd, args, **kw: None)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"old_live_sha": old, "target": new}))

    guard_gateway_health_after_restart(
        live, probe=list, restart=lambda: None, settle_seconds=0.0, poll_seconds=0.0
    )
    assert _run_git(live, "rev-parse", "HEAD") == new


def test_spec_off_when_no_canonical_clone(tmp_path: Path, monkeypatch):
    """Feature self-disables without a canonical clone — safe for non-fleet installs."""
    from hermes_cli import update_cmd

    monkeypatch.setattr(
        update_cmd,
        "_updates_config",
        lambda: {"canonical_clone": str(tmp_path / "nope")},
    )
    assert spec_from_config() is None


def test_spec_urls_default_from_canonical_clone(world, monkeypatch):
    from hermes_cli import update_cmd

    monkeypatch.setattr(
        update_cmd,
        "_updates_config",
        lambda: {"canonical_clone": str(world["canonical"])},
    )
    spec = spec_from_config()
    assert spec is not None
    assert spec.fork_url == str(world["fork_bare"])
    assert spec.upstream_url == str(world["up_bare"])
    monkeypatch.setattr(
        update_cmd,
        "_updates_config",
        lambda: {
            "canonical_clone": str(world["canonical"]),
            "fork_url": "https://example.invalid/fork.git",
        },
    )
    spec2 = spec_from_config()
    assert spec2 is not None and spec2.fork_url == "https://example.invalid/fork.git"


def test_guard_rolls_back_even_with_untracked_files(tmp_path: Path):
    """Untracked scratch in the live tree must not veto the health rollback:
    rollback touches tracked state only; refusing here leaves bad code live."""
    live = tmp_path / "live"
    _run_git(tmp_path, "init", "-b", "main", str(live))
    old = _commit_file(live, "app.txt", "old\n")
    _commit_file(live, "app.txt", "new\n")
    new = _run_git(live, "rev-parse", "HEAD")
    (live / "audit-notes.md").write_text("scratch\n")
    state = state_path(live, git=lambda cwd, args, **kw: None)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"old_live_sha": old, "target": new}))
    restarts: list = []

    with pytest.raises(SystemExit) as boom:
        guard_gateway_health_after_restart(
            live,
            probe=lambda: [{"profile": "default", "state": "down", "code_sha": None}],
            restart=lambda: restarts.append(True),
            settle_seconds=0.0,
            poll_seconds=0.0,
        )

    assert boom.value.code == 1
    assert _run_git(live, "rev-parse", "HEAD") == old  # rolled back despite scratch
    assert (live / "audit-notes.md").exists()  # and the scratch survived


def test_canonical_default_follows_the_sop_move(tmp_path: Path, monkeypatch):
    """No config: pick the first SOP candidate that exists. The SOP moved the
    canonical clone from ~/work/hermes-agent to ~/repos/elight/hermes-agent
    (2026-11-29); a host mid-move must keep working, and an explicit
    updates.canonical_clone beats both candidates."""
    from hermes_cli import update_cmd
    from hermes_cli import update_fork_first as mod

    new_home = tmp_path / "repos" / "elight" / "hermes-agent"
    old_home = tmp_path / "work" / "hermes-agent"
    monkeypatch.setattr(mod, "CANONICAL_CANDIDATES", (str(new_home), str(old_home)))
    monkeypatch.setattr(update_cmd, "_updates_config", dict)
    assert spec_from_config() is None  # neither SOP location exists -> disabled

    for home in (old_home, new_home):
        _run_git(tmp_path, "init", "-b", "main", str(home))
        _run_git(home, "remote", "add", "origin", str(tmp_path / "fork.git"))
        _run_git(home, "remote", "add", "upstream", str(tmp_path / "up.git"))
        spec = spec_from_config()
        assert spec is not None and spec.canonical == home

    monkeypatch.setattr(
        update_cmd, "_updates_config", lambda: {"canonical_clone": str(old_home)}
    )
    spec3 = spec_from_config()
    assert spec3 is not None and spec3.canonical == old_home  # config beats candidates
