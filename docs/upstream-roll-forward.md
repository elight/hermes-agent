# Rolling the fork forward onto upstream

The standing process for landing the fork's upstream gap into the fork. Run it
in order, every time. Each step ends with a **Check** line: run the command or
produce the artefact, and the step is either satisfied or it is not. If a check
fails you are not done, whatever the run felt like.

Terms used below:

- **upstream** — `https://github.com/NousResearch/hermes-agent`, the source tree we fork.
- **the fork** — `https://github.com/elight/hermes-agent`, the tree our production
  and test instances run from. Our work lives here and nowhere else.
- **the patch ledger** — [`docs/fork-patches.md`](fork-patches.md): one row per
  non-merge commit in `upstream/main..origin/nmm`, i.e. every change the fork
  carries that upstream does not. It is the thing a roll-forward is executed
  against. A roll-forward with no ledger is guesswork. (It landed on `main`
  2026-12-03 and was regenerated against `nmm` on 2026-12-17; if a tree you
  work in predates that, fetch before you start — no roll-forward may run
  without it.)
- **roll-forward** — landing upstream's gap into the fork **staged**: each card
  merges exactly one cut of the gap into `origin/nmm`, reaching one verdict per
  ledger row, and only the completed `nmm` deploys. Never a rebase, never a
  hand-carried cherry-pick pile, and never the whole remaining delta in one go.
- **the landing surface** — `origin/nmm`. Upstream merges land here, one PR per
  cut. `main` is production: it moves only by a hotfix PR or by merging a
  PM-passed `nmm` at update time (`docs/fork-sync.md` owns the three-branch
  model).

## Why remote *names* cannot be trusted

Remote names are not the same in every checkout on this box, and they have
changed before. One command per tree settles it, so run it instead of assuming:

```bash
git -C <tree> remote -v && git -C <tree> rev-parse --abbrev-ref HEAD
```

Three trees matter. Read the URL, not the name:

| Tree | Path | What it is |
|---|---|---|
| Canonical clone | `/home/claude/repos/elight/hermes-agent` | Where work is created. `origin` = fork, `upstream` = upstream. Never a deploy target; only `git worktree add` runs here. |
| Test env | `/home/claude/work/hermes-agent-test` | A **worktree** of the canonical clone, serving `127.0.0.1:10119` as profile `hermes-test`. See [`deploy/RUNBOOK.md`](../deploy/RUNBOOK.md). |
| Production | `/home/claude/.hermes/hermes-agent` | Its own clone. The `hermes` launcher and the running gateway execute from here. |

> Drift window closed 2026-12-03 (card t_704fb54c): `deploy/RUNBOOK.md` and the
> `deploy/` scripts named the pre-move path `/home/claude/work/hermes-agent`
> (the canonical clone moved to the table's path on 2026-11-29); every copy of
> it was corrected to this table on 2026-12-03. The standing rule stands
> regardless: measure before you type any path from any document.

## The staged model (what lands where, in what order)

The gap does not land in one merge. A single merge of the whole remaining delta
is not reviewable and not debuggable when it goes red; the fork-sync runbook
says the same in its own words (`docs/fork-sync.md`, "Landing a big gap in
human-sized steps"). The train that lands it, cut 2026-12-17 on the
`hermes-agent` board, target tag `v1.0.6` = `bfc3c81caa`:

| card | leg | cut (upstream) | commits | forecast conflicts |
|---|---|---|---|---|
| t_98d69d1e | prep 0/9 — regenerate the patch ledger against `nmm` | — | — | — |
| t_42bcc3a6 | step 1/9 | `4d9f35862c` | +1,250 | 47 |
| t_0c040c71 | step 2/9 | `86099dd301` | +1,734 | 31 |
| t_06846e9e | step 3/9 | `d287c94a96` | +1,405 | 49 |
| t_89f3e483 | step 4/9 | `4f06856e1d` | +1,578 | 34 |
| t_3467d82f | step 5/9 | `8bef4ccb93` | +1,568 | 55 |
| t_d44b7be4 | step 6/9 | `74d09a3aa4` | +1,925 | 25 |
| t_c8838464 | step 7/9 | `5b1aac1236` | +1,379 | 22 |
| t_10cd098c | step 8/9 | `bfc3c81caa` (= v1.0.6) | +1,139 | 9 |
| t_1f78173b | final 9/9 — prove `nmm` at v1.0.6, deploy staging-nmm for Levi's test, production at Evan's window | — | — | — |

The cuts sum to 11,978 commits — the gap from `nmm`'s upstream lineage
(`c9e055019a`) to the target tag. Each step card merges exactly its one cut:
branch off `origin/nmm`, `git merge --no-ff <cut>`, resolve per Step 6, gate
per Step 7, PR against `nmm`, reviewer merges.

The predecessor big-bang attempt (card t_ab25e0fd, PR #417 — 12,810 changed
files, CONFLICTING/DIRTY against `nmm`) was closed unmerged as superseded by
this train. Do not merge it and do not mine it as a shortcut past the steps.

## Step 1 — never run `hermes update` in a tree whose `origin` is upstream

The updater decides fork-or-not from **one input**: the URL of `origin`.

- `OFFICIAL_REPO_URLS` — `hermes_cli/update_cmd_git.py:274`
- `_get_origin_url` (`git remote get-url origin`) — `hermes_cli/update_cmd_git.py:284`
- `_is_fork` (URL not in that set ⇒ fork) — `hermes_cli/update_cmd_git.py:289`
- the caller, which then pulls `origin/<branch>` — `hermes_cli/update_cmd.py:1599`

A tree with `origin` = NousResearch is therefore classified as *not a fork*, and
`hermes update` pulls upstream's `main` into it. On a production tree that lands
Nous's commits on the running code and drops everything the fork carries. It
does not warn first; the fork simply is not in the picture.

**Check** — prints `PASS` or `STOP` for the tree you are about to update:

```bash
url=$(git -C <tree> remote get-url origin)
case "${url%.git}" in
  *NousResearch/hermes-agent) echo "STOP: origin is upstream — hermes update forbidden here ($url)" ;;
  *) echo "PASS: origin is a fork ($url)" ;;
esac
```

### The same trap on a correctly-configured fork

On a fork checked out on `main`, `hermes update` also runs an upstream sync
(`hermes_cli/update_cmd.py:1440` → `_sync_with_upstream_if_needed`,
`hermes_cli/update_cmd_git.py:378`). It compares `origin/main` with
`upstream/main` and:

- fork has **at least one commit upstream lacks** → sync is skipped, our work is
  safe, nothing moves;
- fork is **strictly behind** upstream → it runs `git merge --ff-only
  upstream/main` in that live checkout **and then pushes `main` to `origin` with
  `--force-with-lease`** (`_sync_fork_with_upstream`,
  `hermes_cli/update_cmd_git.py:335`).

So a roll-forward must always leave the fork's `main` ahead of upstream. It
does, by construction — the ledger and this document are commits upstream does
not have — but if a future pass ever deletes every fork-only commit, `hermes
update` would fast-forward production onto upstream *and force-push that onto
our `main`*, overwriting the fork without a merge and without review.

**Check** — run in the canonical clone; the left number must be ≥ 1:

```bash
git -C /home/claude/repos/elight/hermes-agent fetch upstream --quiet
git -C /home/claude/repos/elight/hermes-agent rev-list --left-right --count origin/main...upstream/main
```

## Step 2 — the deploy legs: staging first, production at the window

Do not hand-roll the deploy legs. `hermes update` does the work no script of ours
should duplicate: pre-update backup, the tree move, Python and Node dependency
reinstall, front-end builds, config migration (`_config_version`, via
`_run_migrate_config_fresh` → `migrate_config` in
`hermes_cli/update_cmd_config.py:26`), the gateway fleet restart, and the
post-update fleet verification pass.

The train has two deploy legs and they are different:

- **Staging (the train's final leg, t_1f78173b)**: prove `nmm` at `v1.0.6`
  (suite green, ledger verdicts complete), then deploy `staging-nmm` for Levi's
  test. Production is untouched.
- **Production (Evan's window)**: merge the PM-passed `nmm` into `main` (the
  update-time merge `docs/fork-sync.md` reserves), then `hermes update` aimed
  at `main`. The tree it runs in must have the fork as `origin` (Step 1's
  check) and must be on the branch we ship — our `main`.

Production has two states and you must say which one you are in, on the card:

- **Remotes correct** (`origin` = fork): `hermes update` is the deploy. It moves
  the fleet; it is run by Evan or with him watching, at his window.
- **Remotes not yet repointed** (production's `origin` is still upstream):
  `hermes update` is **forbidden** there — Step 1 says why. Deploy by the manual
  leg instead, which is the same git move the updater makes and nothing more:
  `git -C /home/claude/.hermes/hermes-agent fetch elight main`, prove the fetched
  tip contains the merged sha, `git checkout <that sha>`, then ask Evan for the
  restart. Arming the restart is not ours to do; the deploy is not finished until
  the gateway has restarted on the new tree.

**Check** — the card records which state production is in, from Step 1's output,
and the restart is proven by a changed main PID, not by a claim:

```bash
busctl --user get-property org.freedesktop.systemd1 \
  /org/freedesktop/systemd1/unit/hermes_2dgateway_2eservice \
  org.freedesktop.systemd1.Service MainPID ExecMainStartTimestamp ActiveState
```

## Step 3 — a roll-forward is a merge, never a rebase

Merge. Never `rebase`, never `reset --hard`, never a force-push over `main` or
`nmm`. Rebasing rewrites history other people stand on — every open worktree,
every open card branch, and every already-filed PR — and `main` and `nmm` are
other people's ground. Rewriting them orphans all of that at once and turns each
open branch into a salvage job.

**Check** — the merged branch has a merge commit as its tip's join, and the
commit the landing surface was on *before* the step is still an ancestor of the
new tip (no rewritten history):

```bash
git -C <tree> log --oneline --graph -5
git -C <tree> merge-base --is-ancestor <pre-step-nmm-sha> <new-head-sha> && echo "PASS: history preserved"
```

## Step 4 — work in a worktree off the canonical clone, and merge one cut

The canonical clone's working tree is shared by every worktree on the box and is
never a build or merge surface. Cut your own:

```bash
CANON=/home/claude/repos/elight/hermes-agent
git -C "$CANON" fetch origin --quiet && git -C "$CANON" fetch upstream --quiet
git -C "$CANON" worktree add "$CANON/.worktrees/<card-id>-roll-forward" \
    -b code-monkey/<card-id>-roll-forward origin/nmm   # the landing surface, not main
ln -s "$CANON/.venv" "$CANON/.worktrees/<card-id>-roll-forward/.venv"   # the env lives in the canonical clone
cd "$CANON/.worktrees/<card-id>-roll-forward"
git merge --no-ff <the card's cut sha>   # ONE cut of the gap. Merge, per Step 3.
```

`origin/nmm` here is the fork's landing surface and `upstream/main` is upstream
**in this clone only**. Confirm the roles by URL once per clone (`git remote
-v`); a sibling agent has been known to flip a remote. Note the two-fetch rule:
`git fetch origin upstream` reads "upstream" as a ref of remote `origin` and
fails — each remote needs its own fetch.

**Never merge the whole remaining upstream delta in one go.** The card names
exactly one cut; the steps after it land the rest. A merge of `upstream/main`'s
tip from a step branch is a train violation, not a shortcut.

**Check** — the merge commit has two parents, and both tips are reachable from
`HEAD`: the old `nmm` tip (our patches + prior steps) and the cut you merged.

```bash
git log -1 --format='%h parents=%p'
git merge-base --is-ancestor origin/nmm HEAD && git merge-base --is-ancestor <cut-sha> HEAD && echo "PASS: both sides merged"
```

## Step 5 — walk the ledger one row at a time

Open [`docs/fork-patches.md`](fork-patches.md) — 559 rows at the 2026-12-17
pin, one per non-merge commit in `upstream/main..origin/nmm`. For **every** row
your cut touches, reach exactly one verdict, and record it on the card running
the step — not in a commit message, not in your head:

| Verdict | What it means | What the card must carry |
|---|---|---|
| `applies clean` | Merged without conflict, still needed. | The row's commit sha. |
| `conflict fixed` | Conflicted; you resolved it keeping both sides' intent (Step 6). | The sha, the file(s), and the test you ran to prove the fix. |
| `upstream has it` | Upstream now provides it; our patch is deleted. | **Their commit sha**, named as the reason the row was deleted. |

There is no fourth verdict. "We'll deal with it later" is not a verdict, and a row
left unjudged means the next merge rediscovers it from scratch. Rows the ledger
marks `ours — verify` (an added path exists upstream) get their implementation
comparison here, before keep-or-drop.

After the merge, recompute the ledger against the new `nmm` and reconcile: the
rows that survived must still be present, and the `upstream has it` rows must be
gone.

**Check** — every touched ledger row has exactly one verdict on the card, and the
row count matches the tree. Run these on the merged branch, before the merge
lands:

```bash
git rev-list --count --no-merges upstream/main..HEAD     # what we still carry after this merge
git log --no-merges --format='%h %s' upstream/main..HEAD # the same list, one line per patch
```

Both must equal the ledger's row count minus the rows you deleted as
`upstream has it`. Note the direction: in the canonical clone we-are-ahead is
`upstream/main..origin/nmm`. Resolve remote names by URL, then write the range.

## Step 6 — never resolve a conflict by deleting one side

A conflict means two authors wanted two things. Deleting a side is not resolution;
it is a silent revert that no test will complain about. Keep both intents in the
resolved file. If the two intents genuinely cannot coexist, stop: that row
**escalates to Evan** by name, with both sides quoted and the trade-off stated.
Do not pick a winner between agents.

**Check** — for each file you resolved, `git diff <cut-sha> HEAD -- <file>` shows
our behaviour still present *and* `git diff <old-nmm-tip> HEAD -- <file>` shows
their change still present. If either diff is empty, you deleted a side.

**The one standing exception: `.github/**` resolves KEEP-DELETED — see Step 6a.**

## Step 6a — `.github/**` conflicts resolve KEEP-DELETED

The fork deleted `.github/workflows/` and `.github/actions/` on purpose: house CI
is Woodpecker, and a resurrected workflow file is a zombie-run factory (card
`t_f19ab9cf`). So unlike every other path:

* A **merge conflict** anywhere under `.github/**` resolves **KEEP-DELETED** —
  the delete side wins, always. The fork never restores Actions files.
* A **clean re-add** (upstream adds workflow/action files back with no text
  conflict) is *not* a conflict, but it is still forbidden. The divergence
  ledger's `house-deleted` rows turn `scripts/check`'s `divergence-drift` leg red on any
  tree that tracks `.github/workflows/` or `.github/actions/` again. Resolve it
  by deleting the resurrected files — never by annotating the row and shipping.
* The kept `.github/` files (`CODEOWNERS`, `ISSUE_TEMPLATE/`,
  `PULL_REQUEST_TEMPLATE.md`, `actionlint.yaml`, `blob-size-allowlist.txt`,
  `dependabot.yml`, `scripts/`) remain upstream-owned; normal rules apply to them.

## Step 7 — the gate before review

Nothing goes to review on a red gate:

```bash
scripts/check                                              # the repo's own chain: 19 tree guards + blob-size, ruff, health
.venv/bin/python -m scripts.code_health --base origin/nmm # prose/docs/catalog/ownership delta checks
scripts/run_tests.sh                                       # the full suite, one subprocess per test file
```

Use the canonical clone's venv (symlinked in Step 4); the system python has no
pytest and no ruff. Never launch a whole-directory bare `pytest` — the
one-process sweep is a memory bomb; `scripts/run_tests.sh` is the runner. A
docs-only change still runs all three — the guards judge the diff, not the
intent.

**Check** — all three exit 0, and the final head is green (see Step 8: for this
repo since 2026-12-15, the reviewer attestation per
[`docs/ops/deploy-runbook.md`](ops/deploy-runbook.md)). If
the suite cannot run here, say so on the card and let the reviewer's attestation
be the record.
Never report a green suite you did not watch go green.

## Step 8 — ship order (the standing rule)

In order, no step skipped, no step reordered:

1. PR against `nmm` (one PR per cut; the base is `nmm`, never `main`).
2. `principal-engineer` review.
3. Green on the **final** head — CI status for CI repos; for this repo, since
   2026-12-15, the reviewer attestation at that head
   ([`docs/ops/deploy-runbook.md`](ops/deploy-runbook.md)). A head pushed after the verdict voids it.
4. The reviewer merges. Not the author.
5. The train continues to the next step card; `nmm` is the running result.
6. Final leg (t_1f78173b): prove `nmm` at `v1.0.6`, deploy `staging-nmm` for
   Levi's test (`BRANCH=<branch> deploy/deploy-test.sh`, then QA it — the loop,
   the unit, the health probe and the soak rules are in
   [`deploy/RUNBOOK.md`](../deploy/RUNBOOK.md)).
7. Production, at **Evan's chosen window**, per Step 2: merge the PM-passed
   `nmm` into `main`, then `hermes update` aimed at `main`. The restart *is* the
   deploy: a tree that has been merged but not restarted has shipped nothing.

**Check** — the card states the deploy state in shipped terms — *merged*, *in
staging-nmm*, or *in production* — with the head sha, the CI run or
attestation, and the restarted main PID as evidence.

## Step 9 — anything upstream takes back is a patch we stop carrying

The ledger's goal is to shrink. For every row marked `drop candidate`, open the
upstream issue or PR **in the same pass** as the roll-forward — not in a follow-up
that nobody schedules. An unfiled drop candidate keeps costing us a merge verdict
on every single release. Rows marked `ours — verify` are adjudicated by the step
walk that touches them: compare the two implementations, then keep the row or
delete it citing their sha.

**Check** — every `drop candidate` row on the card carries an upstream issue or PR
URL, or the reason one is not needed (e.g. `upstream has it: <their sha>`).

## End-of-run checklist

Copy this into the card and tick it honestly:

```
[ ] Step 1  origin of the updated tree is the fork (PASS line pasted)
[ ] Step 1b fork is ≥1 commit ahead of upstream after the merge
[ ] Step 2  deploy leg named (staging-nmm / production window) and production state named
[ ] Step 3  merge only: old nmm is an ancestor of the new head
[ ] Step 4  worktree off the canonical clone off origin/nmm; ONE cut merged; both sides present
[ ] Step 5  every touched ledger row has one verdict; deleted rows cite upstream's sha
[ ] Step 6  no conflict resolved by deleting a side; escalations named to Evan
[ ] Step 7  scripts/check, code_health, scripts/run_tests.sh — exits recorded
[ ] Step 8  PR against nmm, review, green at final head (attestation, per deploy-runbook), reviewer merged
[ ] Step 9  every drop candidate has an upstream issue/PR URL or a named reason
```

## Known state of the box (measured 2026-12-03 UTC; production lines re-measured 21:55 UTC)

Volatile. Re-measure with the commands above before acting on any line here.

- `/home/claude/.hermes/hermes-agent` (production) had its remotes repointed
  at 2026-12-03 21:18 UTC: `origin` = the fork, `upstream` = NousResearch,
  `elight` kept as an alias. Step 1's check returns **PASS** there now — the
  same line read `origin` = upstream an hour before it was written, which is
  exactly why this section is a snapshot and not a fact.
- One drift window is closed, dated: that tree was detached from `main` onto
  upstream commit `a6d60eda2aa` at 2026-12-03 18:08:42 UTC — its `origin`
  pointed at upstream at the time, so the updater classified it as not a
  fork (Step 1) — and `main` was fast-forwarded back to `elight/main`
  (`921517a242`) at 20:44:44 UTC; the reflog line is
  `merge elight/main: Fast-forward`. Roughly 2 h 36 min on upstream's code
  without our patches. A returned tree does not prove the running processes
  returned with it: check `HEAD` lineage before and after every deploy, and
  count the deploy finished only at a proven changed main PID (Step 2).
- The test checkout's branch (`ship3-main`) had no commits, so `git log` in it
  fails. Resolve the deployed ref from `deploy-test.sh`'s printed sha and
  `SOAK.json`, not from the worktree's branch.
