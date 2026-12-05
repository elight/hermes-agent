# fork-sync: the three-branch update model

Status: steady-state automation for `elight/hermes-agent`.
Card: t_08d4ac5f. Code: `scripts/fork_sync_merge.py`. Tests:
`tests/scripts/test_fork_sync_merge.py`. Related: `docs/upstream-roll-forward.md`
(the manual release roll-forward) and `docs/fork-patches.md` (the patch ledger).

## The three branches

| Branch | What it is | Who may move it |
|---|---|---|
| `main` | production | only a merge of a PM-passed `nr-merged-main` |
| `upstream-main` | plain mirror of `NousResearch/hermes-agent` `main` | the automation, by **fast-forward only** |
| `nr-merged-main` | `main` + `upstream-main` | the automation (merge commits), and PRs that fix what upstream broke |

Two laws the whole design rests on:

1. **The mirror carries no commits of ours.** If `upstream-main` cannot
   fast-forward, either someone committed to the mirror or upstream rewrote
   history. Both are human decisions, so the automation refuses and files a
   card (`Exit.NOT_FF`).
2. **`hermes update` may merge `nr-merged-main` into `main` only when every
   commit on `main` is already in `nr-merged-main` and the PM passed that exact
   commit.** `scripts/fork_sync_merge.py plan` prints the two booleans that
   answer that question (`main_in_target`, `nr_merged_main`).

## What each command does

```
python3 scripts/fork_sync_merge.py <command>
```

| Command | Effect | Exit codes |
|---|---|---|
| `merge-main` | fork `main` → merge into `nr-merged-main` → push | 0 ok/no-op, 10 conflict, 12 target moved under us |
| `sync-upstream` | fast-forward `upstream-main` from NousResearch `main`, then merge it into `nr-merged-main` | 0, 10, 11 mirror not fast-forwardable, 12 |
| `check-ci` | if the Woodpecker gate on `nr-merged-main`'s tip failed, file a card | 0, 13 CI failed |
| `plan` | read-only JSON forecast: gap sizes, and whether merging upstream into fork `main` conflicts | 0 |

Global flags: `--dry-run` (log what would be pushed, write nothing),
`--state-dir`, `--fork-url`, `--upstream-url`, `--source-branch`,
`--mirror-branch`, `--target-branch`. The last three exist so the test rig can
point the same code at a throwaway fork pair; leave them alone in production.

The script keeps **its own clone** under the state dir (default
`~/.hermes/fork-sync/hermes-agent`) and refuses to run if that clone's
`origin`/`upstream` are not the URLs it was configured with. The canonical
development clone is never a merge surface (`docs/upstream-roll-forward.md`
Step 4).

## Where the branches come from (bootstrap, one-time)

`sync-upstream` creates `upstream-main` itself when the fork branch is missing
(`event=mirror_created`). `nr-merged-main` it will **not** invent — the first
run says so and stops:

```
event=error reason=fork branch nr-merged-main does not exist; bootstrap it first (docs/fork-sync.md)
```

Bootstrap is one PR so the first merge is reviewed like any other:

```bash
# from a worktree off the fork's main, never the canonical clone
git remote add upstream https://github.com/NousResearch/hermes-agent.git
git fetch upstream main
git switch -c nr-merged-main --checkout origin/main
git merge --no-ff --no-edit upstream/main -m "Merge upstream-main into nr-merged-main (bootstrap)"
# resolve conflicts: NEVER delete one side; record each verdict in docs/fork-patches.md
python3 scripts/run_tests.sh          # full suite, green
git push -u origin nr-merged-main     # then open the PR into nr-merged-main
```

With a gap of thousands of upstream commits the single bootstrap merge is not
practical. Land it in steps of a few hundred upstream commits, each step its
own PR into `nr-merged-main`, each green in CI, by merging successive upstream
SHAs into a branch off `nr-merged-main`. `plan` tells you the remaining gap
(`upstream_commits_not_in_target`) and whether the next step is clean
(`upstream_merges_cleanly`) before you start it.

## Cron wiring

Three script jobs on the box that runs the fork (Linux only — the lock uses
`fcntl`). `--no-agent` means the script *is* the job: no LLM, zero token cost,
and a non-zero exit marks the run failed.

`--script` takes a path **under `~/.hermes/scripts/`** and no arguments, so each
subcommand needs a one-line wrapper. They live in this repo
(`deploy/fork-sync/`) and are copied or symlinked onto the cron box:

```bash
# ~/.hermes/scripts/fork_sync_merge_main.sh
#!/bin/sh
exec python3 /path/to/hermes-agent/scripts/fork_sync_merge.py merge-main
```

```bash
# Automation A — every push to main lands in nr-merged-main within 15 min
hermes cron create '*/15 * * * *' --name fork-sync-merge-main --no-agent \
  --deliver local --script fork_sync_merge_main.sh

# Automation B — weekly upstream pull; change the cadence by editing the cron line
hermes cron create '10 6 * * 1' --name fork-sync-sync-upstream --no-agent \
  --deliver local --script fork_sync_sync_upstream.sh

# Failure card for CI — CI itself files nothing; this watches the target tip
hermes cron create '*/30 * * * *' --name fork-sync-check-ci --no-agent \
  --deliver local --script fork_sync_check_ci.sh
```

`--deliver local` keeps a recurring job from messaging anyone on a green tick
(`--no-agent` delivers the script's stdout verbatim, and green ticks are
silent). Proven by a card, not by a chat message: the failure paths file
their own card, and `hermes cron runs <job-id>` shows the exit status.

Prove the wiring with `hermes cron run <job-id>` and read the run output: a
healthy tick prints one or two `event=` lines and exits 0.

## Reading the log

One logfmt line per decision, so `grep event=merge` answers "what moved".
The lines that matter:

| Event | Meaning | Action |
|---|---|---|
| `merged` | merge commit pushed; `merge_commit=`, `source=`, `target=` | none |
| `noop_already_contains` | target already has the source | none, idempotent |
| `mirror_created` / `mirror_fast_forwarded` / `mirror_current` | mirror legs of `sync-upstream` | none |
| `dry_run_merge` / `dry_run_push` | `--dry-run`, nothing written | none |
| `conflict` | merge aborted, target untouched, card filed | resolve on a PR into `nr-merged-main` |
| `push_rejected_remote_moved` | someone else moved the target mid-tick; lease refused the push; card filed | read the other push, re-run |
| `mirror_not_ff` | mirror law broken; card filed | human decides which side is wrong |
| `ci_failed` | gate red on the target tip; card filed | fix on `nr-merged-main` |
| `ci_ok_or_pending` | no failing Woodpecker context | none (pending stays silent) |
| `card_cli_missing` | `hermes` not on PATH, the card was **not** filed | fix PATH |

Every card uses the idempotency key `fork-sync:<kind>:<sha>`, so one break
gives one card no matter how many ticks hit it.

## Recovery runbook

**Conflict (exit 10).** The target was left exactly as found; the card lists
the conflicted paths (read before `git merge --abort`, so the list is real).
Resolve on a branch off `nr-merged-main`, as a PR, with the full suite green.
Never resolve by deleting one side. Record each file's verdict in
`docs/fork-patches.md`. The next tick merges cleanly on its own.

**Target moved (exit 12).** A human or another job pushed to `nr-merged-main`
while the merge was running. Nothing was written — the push was leased to the
tip we actually merged onto and the server refused it. Read what landed, then
re-run the same command: it merges onto the new tip.

**Mirror not fast-forwardable (exit 11).** Check `git log upstream-main
--not upstream/main` on the fork. If our commits are on the mirror, they are
in the wrong place: move them to a branch and get them into `main` by PR.
If upstream rewrote history, escalate to Evan — resetting the mirror is his
call, never the automation's.

**CI red (exit 13).** The card carries the failing contexts, the CI links, and
both SHAs. Fix on `nr-merged-main` through review; `main` is untouched either
way.

## Push safety, and why the card's wording says "never force push"

Every write carries `--force-with-lease=refs/heads/<branch>:<tip-we-merged-onto>`.
That is *not* a force-push: it is a conditional write that the server refuses
unless the branch still points at the commit we based our merge on. Without it
the invariant "a rival push leaves the target untouched" is unachievable — a
rival commit that lands between our tip check and our push becomes a silent
first parent of our merge commit, every later check passes, and we would have
pushed a merge of work nobody reviewed. The plain `git push` fallback that a
tip check tries first is kept for the clearer log line. The behaviour is
pinned by `test_remote_moved_during_merge_refuses_push`, which races a rival
push against the automation using a `pre-push` hook in the automation's own
clone.

## Testing

```bash
python3 scripts/run_tests.sh tests/scripts/test_fork_sync_merge.py
```

Thirteen tests build a complete throwaway fork pair from local bare repos in
`pytest`'s `tmp_path`, with fake `gh`/`hermes` on `PATH` and
`FORKSYNC_CARD_MODE=print` so the card the automation *would* file is printed
as JSON and asserted on. Nothing in the suite can reach github.com, which is
the seam that keeps test junk off the real elight branches (the t_f974061f
lesson). Live experiments on real remotes need a throwaway fork **pair** too.
