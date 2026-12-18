"""Behaviour tests for ``scripts/fork_sync_merge.py`` on a throwaway fork pair.

Every test builds a complete stand-in for the real remotes in ``tmp_path``:
a bare ``upstream`` repo (NousResearch), a bare ``fork`` repo seeded from it with
divergent commits (elight), a ``seed`` working clone used to author commits, and
an empty ``state`` dir the automation adopts as its private clone.  Nothing here
can reach github.com: every remote is a local path, which is exactly the seam
that keeps test junk off the real elight branches (the t_f974061f lesson).

The card sink is ``FORKSYNC_CARD_MODE=print``: the card the automation *would*
file is printed to stdout as one JSON line, so conflict/CI tests assert on the
card itself, including its ``fork-sync:<kind>:…`` idempotency key — a SHA for
most breaks, ``<target sha>:<conflicted-paths hash>`` for merge conflicts.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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
    """Rig with upstream-main (mirror) and, if bootstrapped, nmm on the fork.

    Main starts with an edit to a disjoint file (fork.txt); the mirror never
    carries a commit of ours. The conflict appears in the real order of
    events: advance_upstream() + sync-upstream land upstream's rewrite of
    shared.txt green on the target, and only then does advance_main() touch
    that same file. Disjoint main pushes always merge clean, exactly like an
    ordinary push under cron A.
    ``bootstrapped``: nmm = main merged with upstream-main@up1.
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
        _git(seed, "push", "--quiet", "fork", "refs/heads/nr:refs/heads/nmm")
    return rig


# --- clean path -------------------------------------------------------------


def test_clean_merge_pushes_merge_commit_containing_main_head(tmp_path):
    rig = build_rig(tmp_path)
    main_sha = rig.advance_main()
    before = rig.remote_sha("nmm")
    assert main_sha and before

    proc = rig.run("merge-main")
    assert proc.returncode == 0, proc.stderr

    after = rig.remote_sha("nmm")
    assert after not in (None, before)
    assert _git(rig.fork, "merge-base", "--is-ancestor", main_sha, after) == ""
    assert _git(rig.fork, "merge-base", "--is-ancestor", before, after) == ""
    parents = _git(rig.fork, "rev-list", "--parents", "-n", "1", after).split()
    assert len(parents) == 3, "target head must be a merge commit with two parents"


def test_noop_when_target_already_contains_main(tmp_path):
    rig = build_rig(tmp_path)
    first = rig.remote_sha("nmm")

    proc = rig.run("merge-main")
    assert proc.returncode == 0
    assert "noop_already_contains" in proc.stdout
    assert rig.remote_sha("nmm") == first


def test_dry_run_logs_intention_and_pushes_nothing(tmp_path):
    rig = build_rig(tmp_path)
    rig.advance_main()
    before = rig.remote_sha("nmm")

    proc = rig.run("--dry-run", "merge-main")
    assert proc.returncode == 0, proc.stderr
    assert "dry_run_merge" in proc.stdout
    assert rig.remote_sha("nmm") == before


# --- conflict path ----------------------------------------------------------


def test_conflict_stops_cleanly_target_untouched_and_card_filed(tmp_path):
    # Real order of events: cron B lands upstream's rewrite of shared.txt on
    # the target; then a push to main rewrites the same file. The merge-main
    # tick must stop cleanly, leave the target untouched, and file one card.
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0, "fixture: upstream step must be green"
    main_sha = rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    before = rig.remote_sha("nmm")

    proc = rig.run("merge-main")
    assert proc.returncode == 10, proc.stdout
    assert rig.remote_sha("nmm") == before

    cards = rig.cards(proc)
    assert len(cards) == 1
    card = cards[0]
    assert card["kind"] == "main->nmm"
    # Target-state key: <nmm tip>:<conflicted-paths hash>. The main SHA must
    # stay out of the key (it moves every tick under a standing conflict) but
    # stay in the body (the resolver needs the blocked tip named).
    assert card["key"].startswith(f"fork-sync:main->nmm:{before}:")
    assert main_sha not in card["key"]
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


def test_standing_conflict_with_moving_main_folds_into_one_key(tmp_path):
    # The 2026-12-06 episode: one conflict stands unresolved while PRs keep
    # landing on main. Every tick sees a NEW main SHA; all ticks must carry
    # the SAME key so the kernel holds one card, not one mint per tick.
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    first_main = rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    first = rig.cards(rig.run("merge-main"))[0]

    later_main = rig.advance_main("another PR landed\n", path="later.txt")
    proc = rig.run("merge-main")
    assert proc.returncode == 10, proc.stdout
    second = rig.cards(proc)[0]

    assert later_main != first_main, "premise: the source SHA moved"
    assert second["key"] == first["key"], "one standing conflict, one card key"
    assert later_main in second["body"], "the body still names THIS tick's blocked tip"


def test_conflict_on_new_file_set_files_fresh_key(tmp_path):
    # A genuinely new conflict must not hide behind the standing card: when
    # main's next PR clashes on a SECOND upstream-touched file, the sorted
    # path set changes, so the key changes and the kernel files fresh.
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    first = rig.cards(rig.run("merge-main"))[0]

    rig.advance_upstream("UPSTREAM added policy\n", path="policy.txt")
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_main("OURS added a clashing policy\n", path="policy.txt")
    proc = rig.run("merge-main")
    assert proc.returncode == 10, proc.stdout
    second = rig.cards(proc)[0]

    assert "policy.txt" in second["body"]
    assert second["key"] != first["key"], "a new conflicted-file set is a new break"


def test_target_tip_move_under_a_standing_conflict_files_fresh_key(tmp_path):
    # A standing conflict against a NEW nmm tip is a different break: the
    # standing card describes a merge attempt against a tip that no longer
    # exists (the previous conflict was resolved, or other work landed).
    # Fresh target tip -> fresh key, even with an identical file set.
    rig = build_rig(tmp_path)
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_main("OURS again (fork rewrote shared)\n", path="shared.txt")
    first = rig.cards(rig.run("merge-main"))[0]

    nmm_tip = rig.remote_sha("nmm")
    assert nmm_tip and nmm_tip == first["key"].split(":")[2]  # premise
    _git(rig.seed, "fetch", "--quiet", "fork")  # the nmm tip was authored by the automation
    _git(rig.seed, "checkout", "--quiet", "-B", "nmmfix", nmm_tip)
    nmm2 = _commit(rig.seed, "other.txt", "a PR that landed on nmm\n", "unrelated nmm PR")
    _git(rig.seed, "push", "--quiet", "fork", f"{nmm2}:refs/heads/nmm")

    proc = rig.run("merge-main")
    assert proc.returncode == 10, proc.stdout
    second = rig.cards(proc)[0]

    assert second["key"].startswith(f"fork-sync:main->nmm:{nmm2}:")
    assert second["key"] != first["key"]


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
    base = rig.remote_sha("nmm")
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
git("push", "--quiet", fork, "refs/heads/rival:refs/heads/nmm")
sys.exit(0)
""", encoding="utf-8")
    hook.chmod(0o755)

    proc = rig.run("merge-main")
    assert proc.returncode == 12, proc.stdout
    assert "push_rejected_remote_moved" in proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1, "a stopped push is a break a human must see"
    assert cards[0]["key"] == f"fork-sync:main->nmm:{base}"
    assert base[:10] in cards[0]["title"], "every card title names the failing SHA"
    rival = rig.remote_sha("nmm")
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


def test_mirror_push_refused_stops_before_merging_upstream(tmp_path):
    """A refused mirror FF must not be booked as a fast-forward.

    The mirror leg of sync-upstream used to discard push_ref's return: the
    fork could refuse the push, the log would still say
    ``mirror_fast_forwarded``, and the tick would go on to merge the same
    upstream SHA into the target — leaving nmm one upstream ahead of its own
    mirror pointer, against the law that nmm is main + upstream-main (both
    fork branches must agree on where upstream is). A refused mirror push
    now stops the tick with a card, and both branches stay where they were.
    """
    rig = build_rig(tmp_path)
    assert rig.run("sync-upstream").returncode == 0  # fixture: state clone exists
    _git(rig.seed, "checkout", "--quiet", "-B", "up2", rig.up1_sha)
    up2 = _commit(rig.seed, "up2.txt", "more upstream\n", "upstream 2")
    _git(rig.seed, "push", "--quiet", str(rig.upstream), "refs/heads/up2:refs/heads/main")
    nmm_before = rig.remote_sha("nmm")

    # Read-only mirror: a pre-push hook on the automation's own clone
    # refuses every push that lands on refs/heads/upstream-main.
    hook = rig.state / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n"
                    'while read -r _ref _oid remote_ref _roid; do\n'
                    '  [ "$remote_ref" = "refs/heads/upstream-main" ] && '
                    '{ echo "mirror is read-only" >&2; exit 1; }\n'
                    "done\n"
                    "exit 0\n", encoding="utf-8")
    hook.chmod(0o755)

    proc = rig.run("sync-upstream")

    assert proc.returncode == 12, proc.stdout
    assert "event=push_rejected branch=upstream-main" in proc.stdout
    assert "mirror_push_refused_stop" in proc.stdout
    assert "mirror_fast_forwarded" not in proc.stdout, \
        "never book a push the server refused"
    assert "merged kind=upstream-main->nmm" not in proc.stdout, \
        "upstream must not enter nmm through a mirror that never moved"
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["kind"] == "mirror-push"
    assert cards[0]["key"] == f"fork-sync:mirror-push:{up2}"
    assert rig.remote_sha("upstream-main") == rig.up1_sha  # mirror untouched
    assert rig.remote_sha("nmm") == nmm_before  # nmm did not absorb upstream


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
    target = rig.remote_sha("nmm")
    _fake_gh(rig, "failure")

    proc = rig.run("check-ci")
    assert proc.returncode == 13, proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["key"] == f"fork-sync:ci-fail:{target}"
    assert "ci/woodpecker/manual/gate" in cards[0]["body"]
    # Card contract (t_8945b06e): body names the main and upstream SHAs involved.
    assert rig.remote_sha("main") in cards[0]["body"]
    assert rig.remote_sha("upstream-main") in cards[0]["body"]


def test_check_ci_green_is_quiet_ok(tmp_path):
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh(rig, "success")

    proc = rig.run("check-ci")
    assert proc.returncode == 0
    assert rig.cards(proc) == []


def test_check_ci_error_state_cards_like_failure(tmp_path):
    # GitHub books a job that never ran (infra killed it, timed out, bad
    # pipeline config) as state "error", not "failure". The gate did not
    # pass either way — a checker that cards only "failure" stays silent
    # exactly when the CI plumbing itself broke.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    target = rig.remote_sha("nmm")
    _fake_gh(rig, "error")

    proc = rig.run("check-ci")
    assert proc.returncode == 13, proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["key"] == f"fork-sync:ci-fail:{target}"


# --- CI stuck-pending escalation (t_47075c94) ------------------------------------


def _iso(minutes_ago: int) -> str:
    """UTC ISO-8601 (GitHub's shape) for a moment N minutes ago."""
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")


def _suite_row(state: str, updated_minutes_ago: int | None) -> dict:
    row = {"context": "ci/woodpecker/manual/nmm-suite", "state": state,
           "target_url": "http://llmbox:8100/api/repos/4/pipeline/99/1"}
    if updated_minutes_ago is not None:
        row["updated_at"] = _iso(updated_minutes_ago)
    return row


def _fake_gh_paths(rig: Rig, status: dict, commit_minutes_ago: int | None = 1,
                   commit_fail: bool = False, woodpecker: bool = True,
                   woodpecker_fail: bool = False) -> None:
    """Fake ``gh`` answering every endpoint check-ci reads.

    ``commit_minutes_ago=None`` omits the commit-date clock entirely;
    ``commit_fail`` makes that endpoint exit non-zero (gh/rate-limit stand-in).
    ``woodpecker=False`` answers the 404 of a tip tree that carries no
    ``.woodpecker/``; ``woodpecker_fail`` answers a non-404 error (unreadable tree).
    """
    if woodpecker_fail:
        woodpecker_cmd = "printf '%s\\n' 'upstream API hiccup' >&2; exit 1"
    elif not woodpecker:
        woodpecker_cmd = "printf '%s\\n' 'gh: HTTP 404: Not Found' >&2; exit 1"
    else:
        woodpecker_cmd = "printf '%s\\n' '[{\"name\":\"gate.yaml\"}]'"
    if commit_fail:
        commit_cmd = "exit 1"
    elif commit_minutes_ago is None:
        commit_cmd = f"printf '%s\\n' '{json.dumps({})}'"
    else:
        date = json.dumps({"commit": {"committer": {"date": _iso(commit_minutes_ago)}}})
        commit_cmd = f"printf '%s\\n' '{date}'"
    rig.fake("gh", "#!/bin/sh\n"
                  'case "$*" in\n'
                  f"  *\"/contents/.woodpecker\"*) {woodpecker_cmd} ;;\n"
                  f"  *\"/status\"*) printf '%s\\n' '{json.dumps(status)}' ;;\n"
                  f"  *) {commit_cmd} ;;\n"
                  "esac\n")


def test_check_ci_stuck_pending_escalates(tmp_path):
    # A pending Woodpecker status older than the workflow timeout + slack can
    # only mean the verdict was never posted: the server kills every workflow
    # at repo.timeout (budget from pipeline creation, queue included), so a
    # still-pending status past that is dead plumbing, not a slow test run.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    target = rig.remote_sha("nmm")
    _fake_gh_paths(rig, {"state": "pending",
                         "statuses": [_suite_row("pending", 95)]})

    proc = rig.run("check-ci")
    assert proc.returncode == 14, proc.stdout
    assert "event=ci_stuck_pending" in proc.stdout
    assert "reason=pending" in proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["kind"] == "ci-stuck"
    assert cards[0]["key"] == f"fork-sync:ci-stuck:{target}"
    assert "ci/woodpecker/manual/nmm-suite" in cards[0]["body"]


def test_check_ci_recent_pending_stays_quiet(tmp_path):
    # A build inside its timeout is normal: nmm's suite is long by design.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending",
                         "statuses": [_suite_row("pending", 3)]})

    proc = rig.run("check-ci")
    assert proc.returncode == 0, proc.stdout
    assert "event=ci_ok_or_pending" in proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_no_build_on_old_tip_escalates(tmp_path):
    # No Woodpecker context at all on a tip older than the threshold: the
    # poller never triggered a build (or the head predates the pipeline
    # config). The old 163-shaped hole — silence is not a verdict.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    target = rig.remote_sha("nmm")
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=240)

    proc = rig.run("check-ci")
    assert proc.returncode == 14, proc.stdout
    assert "reason=no-build" in proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["key"] == f"fork-sync:ci-stuck:{target}"


def test_check_ci_no_build_on_fresh_tip_is_quiet(tmp_path):
    # A tip younger than the threshold may simply not have been polled yet.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=1)

    proc = rig.run("check-ci")
    assert proc.returncode == 0, proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_stuck_threshold_is_configurable(tmp_path):
    # The stuck threshold must move with the Woodpecker repo timeout without
    # a code change: ops raises the timeout, the cron wrapper raises this env.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending",
                         "statuses": [_suite_row("pending", 95)]})

    proc = rig.run("check-ci", extra_env={"HERMES_FORKSYNC_CI_STUCK_MINUTES": "120"})
    assert proc.returncode == 0, proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_invalid_stuck_threshold_falls_back_loudly(tmp_path):
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending",
                         "statuses": [_suite_row("pending", 3)]})

    proc = rig.run("check-ci", extra_env={"HERMES_FORKSYNC_CI_STUCK_MINUTES": "banana"})
    assert proc.returncode == 0, proc.stdout
    assert "event=ci_stuck_threshold_invalid" in proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_pending_without_timestamp_falls_back_to_commit_clock(tmp_path):
    # If the status row loses updated_at, age the TIP instead of going blind.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending",
                         "statuses": [_suite_row("pending", None)]},
                   commit_minutes_ago=240)

    proc = rig.run("check-ci")
    assert proc.returncode == 14, proc.stdout
    assert "reason=pending" in proc.stdout


def test_check_ci_unreadable_clock_stays_quiet_but_says_so(tmp_path):
    # Escalation must never invent an age it cannot read; it reports the
    # missing clock instead of paging on a guess or hiding silently.
    rig = build_rig(tmp_path)
    rig.run("merge-main")
    _fake_gh_paths(rig, {"state": "pending", "statuses": []}, commit_fail=True)

    proc = rig.run("check-ci")
    assert proc.returncode == 0, proc.stdout
    assert "event=ci_stuck_clock_unavailable" in proc.stdout
    assert rig.cards(proc) == []


# --- CI-less tips: the fork left per-PR CI (card t_b91f4ddc) -------------------

def _base_home_config(tmp_path: Path, text: str) -> None:
    home = tmp_path / "fakehome" / ".hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(text, encoding="utf-8")


def test_check_ci_configless_old_tip_stays_quiet(tmp_path):
    # Woodpecker skips a commit whose tree has no .woodpecker/: no build and no
    # status can ever post, so an old tip is health here, not the 163-shaped hole.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=240, woodpecker=False)

    proc = rig.run("check-ci")
    assert proc.returncode == 0, proc.stdout
    assert "event=ci_ok_or_pending" in proc.stdout
    assert "no_ci=tree" in proc.stdout
    assert rig.cards(proc) == []


@pytest.mark.parametrize("config_text", [
    "kanban:\n  pr_hold:\n    no_ci_repos:\n      - elight/hermes-agent\n",
    "kanban:\n  pr_hold:\n    no_ci_repos:\n    - elight/hermes-agent\n",
    "kanban:\n  pr_hold:\n    no_ci_repos: [elight/Hermes-Agent]\n",
])
def test_check_ci_no_ci_repo_config_stays_quiet_in_base_home(tmp_path, config_text):
    # The config signal is the fallback when GitHub cannot answer for the tip
    # tree at all (woodpecker_fail): the cron runs in the base home, where
    # kanban.pr_hold.no_ci_repos marks the repo. All three writers' shapes
    # count: indented, dedented, and inline.
    rig = build_rig(tmp_path)
    _base_home_config(tmp_path, config_text)
    assert rig.run("merge-main").returncode == 0
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=240, woodpecker_fail=True)

    proc = rig.run("check-ci")
    assert proc.returncode == 0, proc.stdout
    assert "event=ci_ok_or_pending" in proc.stdout
    assert "no_ci=config" in proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_config_signal_resolves_base_home_under_profile(tmp_path):
    # HERMES_HOME may name a profile dir (t_738a242f); the reader must still
    # find the BASE-home config, the one the cron writes and reads.
    rig = build_rig(tmp_path)
    _base_home_config(tmp_path, "kanban:\n  pr_hold:\n"
                                "    no_ci_repos:\n      - elight/hermes-agent\n")
    assert rig.run("merge-main").returncode == 0
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=240, woodpecker_fail=True)

    proc = rig.run("check-ci", extra_env={"HERMES_HOME": str(
        tmp_path / "fakehome" / ".hermes" / "profiles" / "tester")})
    assert proc.returncode == 0, proc.stdout
    assert "no_ci=config" in proc.stdout
    assert rig.cards(proc) == []


def test_check_ci_no_ci_repos_does_not_silence_ci_carrying_tip(tmp_path):
    # Specific evidence outranks a coarse exemption: the repo is listed in
    # no_ci_repos, but THIS tip's tree carries .woodpecker/ and no status ever
    # posted — the 163-shaped hole must still card (card item 2). Silence here
    # would reopen the exact failure this feature exists to close.
    rig = build_rig(tmp_path)
    _base_home_config(tmp_path, "kanban:\n  pr_hold:\n"
                                "    no_ci_repos:\n      - elight/hermes-agent\n")
    assert rig.run("merge-main").returncode == 0
    target = rig.remote_sha("nmm")
    _fake_gh_paths(rig, {"state": "pending", "statuses": []}, commit_minutes_ago=240)

    proc = rig.run("check-ci")
    assert proc.returncode == 14, proc.stdout
    assert "reason=no-build" in proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    assert cards[0]["kind"] == "ci-stuck"
    assert cards[0]["key"] == f"fork-sync:ci-stuck:{target}"


def test_check_ci_unreadable_tree_keeps_old_no_build_detection(tmp_path):
    # An unreadable tree never invents "CI-less": the 163-shaped-hole card is
    # exactly what makes a repo-with-config tip still visible when gh errors.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    _fake_gh_paths(rig, {"state": "pending", "statuses": []},
                   commit_minutes_ago=240, woodpecker_fail=True)

    proc = rig.run("check-ci")
    assert proc.returncode == 14, proc.stdout
    assert "reason=no-build" in proc.stdout


# --- card CLI contract -----------------------------------------------------------


def _load_module():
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
    return module


def test_conflict_key_suffix_is_order_independent_and_path_scoped():
    # The key hashes the SORTED path set: git's report order must not decide
    # the identity of a break, and a different file set must be a new key.
    module = _load_module()
    tip = "t" * 40
    a = module.conflict_key_suffix(tip, ["b.py", "a.py"])
    b = module.conflict_key_suffix(tip, ["a.py", "b.py"])
    c = module.conflict_key_suffix(tip, ["a.py"])
    assert a == b, "git's path order must not mint a second card"
    assert a != c, "a different conflicted-file set is a different key"
    assert a.startswith(f"{tip}:") and len(a) == len(tip) + 1 + 16


def test_card_cli_args_carry_board_assignee_and_key(tmp_path, monkeypatch):
    rig = build_rig(tmp_path)
    log = tmp_path / "hermes-args.txt"
    rig.fake("hermes", f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {log}\n")
    module = _load_module()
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


def test_crashed_merge_is_recovered_at_the_next_tick(tmp_path):
    """A merge killed mid-run must not wedge the automation forever.

    The crash is reproduced exactly: the clone holds an open conflicted
    merge (what a kill between `git merge` and its commit leaves behind).
    Before recovery, the next tick died at `checkout -B` ("you need to
    resolve your current index first") and every later run exited 20 until
    a human reset by hand. Now the run start heals the clone, and the tick
    goes on to report the real conflict honestly.
    """
    rig = build_rig(tmp_path)
    assert rig.run("sync-upstream").returncode == 0
    rig.advance_upstream("UPSTREAM rewrote shared\n", path="shared.txt")
    assert rig.run("sync-upstream").returncode == 0
    main_sha = rig.advance_main("OURS rewrote shared\n", path="shared.txt")
    nmm_before = rig.remote_sha("nmm")

    # The crash residue, built by hand inside the automation's own clone.
    _git(rig.state, "fetch", "--quiet", "origin",
         "+refs/heads/main:refs/remotes/origin/main",
         "+refs/heads/nmm:refs/remotes/origin/nmm")
    _git(rig.state, "checkout", "--quiet", "-B", "nmm", "refs/remotes/origin/nmm")
    crash = subprocess.run(
        ["git", "-C", str(rig.state), "merge", "--no-ff", "--no-edit",
         "-m", "merge killed mid-run", main_sha],
        capture_output=True, text=True, timeout=120, check=False)
    assert crash.returncode != 0, "fixture: main must conflict with nmm on shared.txt"
    assert (rig.state / ".git" / "MERGE_HEAD").exists()

    proc = rig.run("merge-main")

    assert proc.returncode == 10, f"expect honest conflict (10), not a wedged 20:\n{proc.stdout}"
    assert "state_clone_recovered" in proc.stdout
    assert "mid_merge=True" in proc.stdout
    assert not (rig.state / ".git" / "MERGE_HEAD").exists()
    assert rig.remote_sha("nmm") == nmm_before
    cards = rig.cards(proc)
    assert len(cards) == 1 and cards[0]["kind"] == "main->nmm"


def test_dirty_clone_with_foreign_identity_is_never_reset(tmp_path):
    # The recovery wipe is gated on our own identity: a checkout that does
    # not carry 'ForkSync automation' may be somebody's work in progress,
    # and the automation refuses it instead of reaching for reset --hard.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    _git(rig.state, "config", "user.name", "Someone Else")
    (rig.state / "new.txt").write_text("someone's unsaved work\n", encoding="utf-8")

    proc = rig.run("merge-main")

    assert proc.returncode == 20, proc.stdout
    assert "does not carry" in proc.stdout
    assert "state_clone_recovered" not in proc.stdout
    assert (rig.state / "new.txt").read_text(encoding="utf-8") == "someone's unsaved work\n"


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


# --- deploy-failure reporting (card t_8945b06e) -------------------------------
#
# The staging deploy automation (card t_0f3cf12f) reports its own failures
# through this script so every merge/CI/deploy break reaches the board with
# one shape: title names track + kind + SHA, body carries the evidence, and
# the idempotency key fork-sync:deploy-fail:<track>:<sha> makes one break
# one card. The key includes the track on purpose: the same SHA failing on
# staging-main and staging-nmm is two different breaks.


def test_report_deploy_fail_cards_once_with_track_stage_and_sha(tmp_path):
    rig = build_rig(tmp_path)
    target = rig.remote_sha("nmm")
    detail = tmp_path / "deploy.log"
    detail.write_text("ssh staging-nmm: connection refused\n", encoding="utf-8")

    proc = rig.run("report-deploy-fail", "--track", "nmm", "--sha", target,
                   "--stage", "ssh-deploy", "--detail-file", str(detail),
                   "--ci-link", "http://llmbox:8100/api/repos/x/builds/9")
    assert proc.returncode == 0, proc.stdout
    cards = rig.cards(proc)
    assert len(cards) == 1
    card = cards[0]
    assert card["key"] == f"fork-sync:deploy-fail:nmm:{target}"
    assert card["title"] == f"Deploy failure [nmm]: ssh-deploy at {target[:10]}"
    assert "ssh staging-nmm: connection refused" in card["body"]
    assert "http://llmbox:8100" in card["body"]
    # Card contract: body names the main and upstream SHAs involved.
    assert rig.remote_sha("main") in card["body"]
    assert rig.remote_sha("upstream-main") in card["body"]


def test_report_deploy_fail_reuses_one_idempotency_key(tmp_path):
    rig = build_rig(tmp_path)
    target = rig.remote_sha("nmm")
    args = ("report-deploy-fail", "--track", "nmm", "--sha", target,
            "--stage", "smoke-deploy")
    first = rig.cards(rig.run(*args))[0]["key"]
    second = rig.cards(rig.run(*args))[0]["key"]
    assert first == second == f"fork-sync:deploy-fail:nmm:{target}"


def test_report_deploy_fail_tracks_are_main_and_nmm_only(tmp_path):
    rig = build_rig(tmp_path)
    proc = rig.run("report-deploy-fail", "--track", "staging-nmm",
                   "--sha", "0" * 40, "--stage", "x")
    assert proc.returncode == 2, "hotfix/* deploys report under track main"


def test_report_deploy_fail_does_not_wait_for_the_merge_lock(tmp_path):
    # A notification must never queue behind a running merge: merge commands
    # hold fork-sync.lock, report-deploy-fail must run past it.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    holder = subprocess.Popen(
        ["python3", "-c",
         "import fcntl,sys,time\n"
         "h=open(sys.argv[1],'w'); fcntl.flock(h, fcntl.LOCK_EX)\n"
         "print('locked', flush=True); time.sleep(30)",
         str(rig.state.parent / "fork-sync.lock")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        proc = rig.run("report-deploy-fail", "--track", "main",
                       "--sha", rig.remote_sha("main"), "--stage", "provision")
        assert proc.returncode == 0, proc.stdout
        assert len(rig.cards(proc)) == 1
    finally:
        holder.kill()
        holder.wait()


def test_lock_held_tick_logs_its_skip(tmp_path):
    # A skipped tick must show up in the log. A silently wedged lock holder
    # is otherwise indistinguishable from a cron that never fired — the
    # exit was always 0; it just never said anything.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    holder = subprocess.Popen(
        ["python3", "-c",
         "import fcntl,sys,time\n"
         "h=open(sys.argv[1],'w'); fcntl.flock(h, fcntl.LOCK_EX)\n"
         "print('locked', flush=True); time.sleep(30)",
         str(rig.state.parent / "fork-sync.lock")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        proc = rig.run("merge-main")
        assert proc.returncode == 0, proc.stdout
        assert "lock_held_skip" in proc.stdout
    finally:
        holder.kill()
        holder.wait()


def test_deploy_report_never_aborts_a_live_merge(tmp_path):
    # report-deploy-fail deliberately runs past the lock. If it finds the
    # clone mid-merge it must leave it alone: the merge lock tells us a
    # holder is running, and its open merge is live work, not crash residue.
    rig = build_rig(tmp_path)
    assert rig.run("merge-main").returncode == 0
    rig.advance_main("late deploy notes\n", path="notes.txt")
    _git(rig.state, "fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
    live = subprocess.run(
        ["git", "-C", str(rig.state), "merge", "--no-ff", "--no-commit",
         "refs/remotes/origin/main"],
        capture_output=True, text=True, timeout=120, check=False)
    assert live.returncode == 0, live.stderr
    assert (rig.state / ".git" / "MERGE_HEAD").exists(), "fixture: open merge stands in for a live tick"
    holder = subprocess.Popen(
        ["python3", "-c",
         "import fcntl,sys,time\n"
         "h=open(sys.argv[1],'w'); fcntl.flock(h, fcntl.LOCK_EX)\n"
         "print('locked', flush=True); time.sleep(30)",
         str(rig.state.parent / "fork-sync.lock")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        target = rig.remote_sha("nmm")
        proc = rig.run("report-deploy-fail", "--track", "nmm", "--sha", target,
                       "--detail", "smoke failed while a merge was live")
        assert proc.returncode == 0, proc.stdout
        assert "state_clone_recovered" not in proc.stdout
        assert (rig.state / ".git" / "MERGE_HEAD").exists()
    finally:
        holder.kill()
        holder.wait()


def _load_script_module():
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
    return module


def test_card_cli_failure_is_reported_as_failure(tmp_path, monkeypatch, capsys):
    # The opener books a receipt: if the CLI refused the card, the log must
    # say card_cli_failed and the caller must be able to see it failed.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hermes").write_text("#!/bin/sh\necho 'board exploded' >&2\nexit 1\n",
                                    encoding="utf-8")
    (bin_dir / "hermes").chmod(0o755)
    module = _load_script_module()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.delenv("FORKSYNC_CARD_MODE", raising=False)

    ok = module.file_card("ci-fail", "abc123def4", "title", "body")

    out = capsys.readouterr().out
    assert ok is False
    assert "card_cli_failed" in out
    assert "card_filed" not in out, "never book a receipt the CLI did not give"


def test_card_cli_success_books_the_task_id(tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hermes").write_text('#!/bin/sh\n'
                                    'printf \'{"id": "t_fake01"}\\n\'\n',
                                    encoding="utf-8")
    (bin_dir / "hermes").chmod(0o755)
    module = _load_script_module()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.delenv("FORKSYNC_CARD_MODE", raising=False)

    ok = module.file_card("deploy-fail:nmm", "abc123def4", "title", "body")

    out = capsys.readouterr().out
    assert ok is True
    assert "task=t_fake01" in out, "the log line names the card the kernel holds"


def test_card_board_env_override_for_test_boards(tmp_path, monkeypatch):
    # Live proofs run the same CLI path against a scratch board; production
    # leaves the env unset and lands on hermes-agent.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "hermes-args.txt"
    (bin_dir / "hermes").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {log}\n",
                                    encoding="utf-8")
    (bin_dir / "hermes").chmod(0o755)
    module = _load_script_module()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.delenv("FORKSYNC_CARD_MODE", raising=False)
    monkeypatch.setenv("FORKSYNC_KANBAN_BOARD", "proof-board")

    module.file_card("ci-fail", "abc123def4", "title", "body")

    args = log.read_text(encoding="utf-8").splitlines()
    assert args[:3] == ["kanban", "--board", "proof-board"]
