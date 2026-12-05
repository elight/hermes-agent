"""Behaviour tests for ``scripts/fork_sync_merge.py`` on a throwaway fork pair.

Every test builds a complete stand-in for the real remotes in ``tmp_path``:
a bare ``upstream`` repo (NousResearch), a bare ``fork`` repo seeded from it with
divergent commits (elight), a ``seed`` working clone used to author commits, and
an empty ``state`` dir the automation adopts as its private clone.  Nothing here
can reach github.com: every remote is a local path, which is exactly the seam
that keeps test junk off the real elight branches (the t_f974061f lesson).

The card sink is ``FORKSYNC_CARD_MODE=print``: the card the automation *would*
file is printed to stdout as one JSON line, so conflict/CI tests assert on the
card itself, including its ``fork-sync:<kind>:<sha>`` idempotency key.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "fork_sync_merge.py"

pytestmark = pytest.mark.platforms("posix")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          timeout=120, check=True)
    return proc.stdout.strip()


def _bare(root: Path, name: str) -> Path:
    path = root / name
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(path)],
                   capture_output=True, text=True, timeout=120, check=True)
    return path


def _commit(repo: Path, path: str, text: str, msg: str) -> str:
    (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "--quiet", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


class Rig:
    """The throwaway fork pair plus the pieces the tests reach for."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.upstream = _bare(root, "upstream.git")
        self.fork = _bare(root, "fork.git")
        self.state = root / "state"
        self.bin = root / "bin"
        self.bin.mkdir()

        self.seed = root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "--quiet", "-b", "main")
        _git(self.seed, "config", "user.name", "Seed")
        _git(self.seed, "config", "user.email", "seed@example.invalid")
        self.base_sha = _commit(self.seed, "shared.txt", "base\n", "base")
        self.up1_sha = _commit(self.seed, "up.txt", "upstream work\n", "upstream 1")
        _git(self.seed, "push", "--quiet", str(self.upstream), "main")
        _git(self.seed, "push", "--quiet", str(self.fork), f"{self.base_sha}:refs/heads/main")

    def run(self, *args: str, card_mode: str = "print",
            extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(self.root / "fakehome"),
               "PATH": f"{self.bin}:/usr/bin:/bin",
               "FORKSYNC_CARD_MODE": card_mode}
        env.update(extra_env or {})
        return subprocess.run(
            ["python3", str(SCRIPT), "--state-dir", str(self.state),
             "--fork-url", str(self.fork), "--upstream-url", str(self.upstream), *args],
            capture_output=True, text=True, timeout=300, env=env, check=False,
        )

    def remote_sha(self, branch: str) -> str | None:
        proc = subprocess.run(["git", "ls-remote", "--heads", str(self.fork), branch],
                              capture_output=True, text=True, timeout=120, check=True)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        return lines[0].split()[0] if lines else None

    def cards(self, proc: subprocess.CompletedProcess[str]) -> list[dict]:
        return [json.loads(line) for line in proc.stdout.splitlines()
                if line.startswith("{")]

    def fake(self, name: str, body: str) -> None:
        (self.bin / name).write_text(body, encoding="utf-8")
        (self.bin / name).chmod(0o755)

    def advance_main(self, text: str = "new work\n", path: str = "new.txt") -> str:
        """Commit on fork main *after* the branches exist — the trigger cron A acts on."""
        main = self.remote_sha("main")
        assert main
        _git(self.seed, "checkout", "--quiet", "-B", "adv", main)
        sha = _commit(self.seed, path, text, "main advances")
        _git(self.seed, "push", "--quiet", "fork", f"{sha}:refs/heads/main")
        return sha

    def advance_upstream(self, text: str = "more upstream\n", path: str = "up2.txt") -> str:
        """Commit on upstream main, then bring the mirror to the new upstream tip."""
        up_main = subprocess.run(
            ["git", "ls-remote", "--heads", str(self.upstream), "refs/heads/main"],
            capture_output=True, text=True, timeout=120, check=True).stdout.split()[0]
        _git(self.seed, "checkout", "--quiet", "-B", "upadv", up_main)
        sha = _commit(self.seed, path, text, "upstream advances")
        _git(self.seed, "push", "--quiet", "upstream", f"{sha}:refs/heads/main")
        _git(self.seed, "push", "--quiet", "fork", f"{sha}:refs/heads/upstream-main")
        return sha


def build_rig(root: Path, bootstrapped: bool = True) -> Rig:
    """Rig with upstream-main (mirror) and, if bootstrapped, nr-merged-main on the fork.

    Main starts with an edit to a disjoint file (fork.txt); the mirror never
    carries a commit of ours. The conflict appears in the real order of
    events: advance_upstream() + sync-upstream land upstream's rewrite of
    shared.txt green on the target, and only then does advance_main() touch
    that same file. Disjoint main pushes always merge clean, exactly like an
    ordinary push under cron A.
    ``bootstrapped``: nr-merged-main = main merged with upstream-main@up1.
    """
    rig = Rig(root)
    seed = rig.seed
    _git(seed, "remote", "add", "fork", str(rig.fork))
    _git(seed, "remote", "add", "upstream", str(rig.upstream))
    _git(seed, "fetch", "--quiet", "fork")
    _git(seed, "fetch", "--quiet", "upstream")
    _git(seed, "push", "--quiet", "fork", f"{rig.base_sha}:refs/heads/upstream-main")

    _git(seed, "checkout", "--quiet", "-B", "main", rig.base_sha)
    main_sha = _commit(seed, "fork.txt", "ours\n", "fork work")
    _git(seed, "push", "--quiet", "fork", f"{main_sha}:refs/heads/main")

    if bootstrapped:
        # Clean by construction: the fork edit and up1 touch disjoint files
        # at bootstrap; the clash is staged later by advance_upstream().
        _git(seed, "checkout", "--quiet", "-B", "nr", main_sha)
        _git(seed, "merge", "--quiet", "--no-ff", "-m", "bootstrap merge", rig.up1_sha)
        _git(seed, "push", "--quiet", "fork", "refs/heads/nr:refs/heads/nr-merged-main")
    return rig


# --- clean path -------------------------------------------------------------


def test_clean_merge_pushes_merge_commit_containing_main_head(tmp_path):
    rig = build_rig(tmp_path)
    main_sha = rig.advance_main()
    before = rig.remote_sha("nr-merged-main")
    assert main_sha and before

    proc = rig.run("merge-main")
    assert proc.returncode == 0, proc.stderr

    after = rig.remote_sha("nr-merged-main")
    assert after not in (None, before)
    assert _git(rig.fork, "merge-base", "--is-ancestor", main_sha, after) == ""
    assert _git(rig.fork, "merge-base", "--is-ancestor", before, after) == ""
    parents = _git(rig.fork, "rev-list", "--parents", "-n", "1", after).split()
    assert len(parents) == 3, "target head must be a merge commit with two parents"


def test_noop_when_target_already_contains_main(tmp_path):
    rig = build_rig(tmp_path)
    first = rig.remote_sha("nr-merged-main")

    proc = rig.run("merge-main")
    assert proc.returncode == 0
    assert "noop_already_contains" in proc.stdout
    assert rig.remote_sha("nr-merged-main") == first


def test_dry_run_logs_intention_and_pushes_nothing(tmp_path):
    rig = build_rig(tmp_path)
    rig.advance_main()
    before = rig.remote_sha("nr-merged-main")

    proc = rig.run("--dry-run", "merge-main")
    assert proc.returncode == 0, proc.stderr
    assert "dry_run_merge" in proc.stdout
    assert rig.remote_sha("nr-merged-main") == before


# --- conflict path ----------------------------------------------------------


def test_conflict_stops_cleanly_target_untouched_and_card_filed(tmp_path):
    # Real order of events: cron B lands upstream's rewrite of shared.txt on
    # the target; then a push to main rewrites the same file. The merge-main
    # tick must stop cleanly, leave the target untouched, and file one card.
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0, "fixture: upstream step must be green"
    main_sha = rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    before = rig.remote_sha("nr-merged-main")

    proc = rig.run("merge-main")
    assert proc.returncode == 10, proc.stdout
    assert rig.remote_sha("nr-merged-main") == before

    cards = rig.cards(proc)
    assert len(cards) == 1
    card = cards[0]
    assert card["kind"] == "main->nr-merged-main"
    assert card["key"] == f"fork-sync:main->nr-merged-main:{main_sha}"
    assert "shared.txt" in card["body"]
    assert main_sha in card["body"]


def test_repeated_conflict_reuses_one_idempotency_key(tmp_path):
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    first = rig.cards(rig.run("merge-main"))[0]["key"]
    second = rig.cards(rig.run("merge-main"))[0]["key"]
    assert first == second, "one break must map to one card across cron ticks"


# --- race and refusal paths ---------------------------------------------------


def test_remote_moved_during_merge_refuses_push(tmp_path):
    """A rival push that lands *mid-tick* must stop the push, not be absorbed.

    Simulated with a pre-push hook on the automation's own clone: the rival
    hits the fork after the automation's early tip check and before its own
    push. Only --force-with-lease against the tip we merged onto can catch
    that window; tip checks alone pass because the merge commit is then a
    plain descendant of the rival.
    """
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_main()
    base = rig.remote_sha("nr-merged-main")
    assert base

    hook = rig.state / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"""\
#!/usr/bin/env python3
import os, subprocess, sys
if os.environ.get("FORKSYNC_RIVAL_PUSH"):
    sys.exit(0)   # our own push must not re-trigger this hook
env = dict(os.environ, FORKSYNC_RIVAL_PUSH="1")
g = subprocess.run(["git", "rev-parse", "--git-common-dir"],
                   capture_output=True, text=True, check=True).stdout.strip()
fork = subprocess.run(["git", "--git-dir", g, "remote", "get-url", "origin"],
                      capture_output=True, text=True, check=True).stdout.strip()
def git(*a):
    subprocess.run(["git", *a], check=True, capture_output=True, env=env)
git("-c", "user.name=Rival", "-c", "user.email=rival@example.invalid",
    "checkout", "--quiet", "-B", "rival", "{base}")
open("rival.txt", "w").write("rival\\n")
git("add", "rival.txt")
git("-c", "user.name=Rival", "-c", "user.email=rival@example.invalid",
    "commit", "--quiet", "-m", "rival push")
git("push", "--quiet", fork, "refs/heads/rival:refs/heads/nr-merged-main")
sys.exit(0)
""", encoding="utf-8")
    hook.chmod(0o755)

    proc = rig.run("merge-main")
    assert proc.returncode == 12, proc.stdout
    assert "push_rejected_remote_moved" in proc.stdout
    rival = rig.remote_sha("nr-merged-main")
    assert rival and rival != base          # the rival landed...
    # ...and the automation neither overwrote it nor merged into it:
    # the fork tip is exactly the rival commit.
    _git(rig.seed, "fetch", "--quiet", "fork")
    tip_parents = _git(rig.seed, "rev-list", "--parents", "-n", "1", rival).split()
    assert tip_parents == [rival, base]


def test_mirror_non_fast_forward_refuses_and_cards(tmp_path):
    rig = build_rig(tmp_path)
    _git(rig.seed, "checkout", "--quiet", "-B", "mirrorjunk", rig.base_sha)
    junk = _commit(rig.seed, "junk.txt", "a commit of ours on the mirror\n", "mirror junk")
    _git(rig.seed, "push", "--quiet", "fork", "refs/heads/mirrorjunk:refs/heads/upstream-main")

    proc = rig.run("sync-upstream")
    assert proc.returncode == 11, proc.stdout
    assert rig.remote_sha("upstream-main") == junk  # untouched, never forced
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["kind"] == "mirror-not-ff"
    assert cards[0]["key"] == f"fork-sync:mirror-not-ff:{rig.up1_sha}"


def test_sync_upstream_creates_mirror_then_fast_forwards(tmp_path):
    rig = build_rig(tmp_path)
    # Advance upstream by one more commit and drop the fork mirror entirely.
    _git(rig.seed, "checkout", "--quiet", "-B", "up2", rig.up1_sha)
    up2 = _commit(rig.seed, "up2.txt", "more upstream\n", "upstream 2")
    _git(rig.seed, "push", "--quiet", str(rig.upstream), "refs/heads/up2:refs/heads/main")
    _git(rig.seed, "push", "--quiet", "fork", "--delete", "upstream-main")
    assert rig.remote_sha("upstream-main") is None

    rig.run("--dry-run", "sync-upstream")
    assert rig.remote_sha("upstream-main") is None  # dry run created nothing

    proc = rig.run("sync-upstream")
    assert proc.returncode == 0, proc.stdout
    assert rig.remote_sha("upstream-main") == up2


# --- CI check ------------------------------------------------------------------


_STATUS_TMPL = '{{"state": "{state}", "statuses": [{{"context": ' \
               '"ci/woodpecker/manual/gate", "state": "{state}", ' \
               '"target_url": "http://llmbox:8100/api/repos/x/builds/9"}}]}}'


def _fake_gh(rig: Rig, state: str) -> None:
    rig.fake("gh", f"#!/bin/sh\ncat <<'EOF'\n{_STATUS_TMPL.format(state=state)}\nEOF\n")


def test_check_ci_failure_cards_once_with_sha_key(tmp_path):
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    target = rig.remote_sha("nr-merged-main")
    _fake_gh(rig, "failure")

    proc = rig.run("check-ci")
    assert proc.returncode == 13, proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["key"] == f"fork-sync:ci-fail:{target}"
    assert "ci/woodpecker/manual/gate" in cards[0]["body"]


def test_check_ci_green_is_quiet_ok(tmp_path):
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh(rig, "success")

    proc = rig.run("check-ci")
    assert proc.returncode == 0
    assert rig.cards(proc) == []


# --- card CLI contract -----------------------------------------------------------


def test_card_cli_args_carry_board_assignee_and_key(tmp_path, monkeypatch):
    rig = build_rig(tmp_path)
    log = tmp_path / "hermes-args.txt"
    rig.fake("hermes", f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {log}\n")
    spec = importlib.util.spec_from_file_location("fork_sync_merge", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves __qualname__ through sys.modules on 3.14 — an
    # unregistered module explodes at exec_module.
    sys.modules["fork_sync_merge"] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules["fork_sync_merge"]
    monkeypatch.setenv("PATH", f"{rig.bin}:/usr/bin:/bin")
    monkeypatch.delenv("FORKSYNC_CARD_MODE", raising=False)

    module.file_card("ci-fail", "abc123def4", "title", "body text")

    args = log.read_text(encoding="utf-8").splitlines()
    assert args[:3] == ["kanban", "--board", "hermes-agent"]
    assert "--idempotency-key" in args
    assert args[args.index("--idempotency-key") + 1] == "fork-sync:ci-fail:abc123def4"
    assert args[args.index("--assignee") + 1] == "code-monkey"
    assert args[args.index("--priority") + 1] == "100"


# --- safety guards -----------------------------------------------------------------


def test_state_clone_with_foreign_origin_is_refused(tmp_path):
    # Run once so the state dir legitimately holds the private clone, then
    # point --fork-url at a different repo: the adoption guard must refuse.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    proc = subprocess.run(
        ["python3", str(SCRIPT), "--state-dir", str(rig.state),
         "--fork-url", "https://example.invalid/who-knows.git",
         "--upstream-url", str(rig.upstream), "merge-main"],
        capture_output=True, text=True, timeout=120,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "FORKSYNC_CARD_MODE": "print"},
        check=False,
    )
    assert proc.returncode == 20
    assert "refuse to merge into the wrong repo" in proc.stdout


def test_plan_reports_gap_and_conflict_forecast(tmp_path):
    rig = build_rig(tmp_path, bootstrapped=False)
    # Both sides edit shared.txt differently against the base: the forecast
    # of "merge upstream into main" must say conflict, not clean.
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    rig.advance_main("OURS (fork rewrote shared)\n", path="shared.txt")
    proc = rig.run("plan")
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert plan["upstream_merges_cleanly"] is False
    assert plan["main_in_target"] is False
    assert plan["upstream_commits_not_in_target"] >= 1
