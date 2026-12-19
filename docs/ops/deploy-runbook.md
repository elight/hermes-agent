# Ops deploy runbook — merge, deploy, verify, roll back

The `ops` profile (the fleet-operations agent on this box) is the deployer: when the
reviewer records **go**, ops merges the PR to `main` and deploys `main` to production.
Evan's rulings of 2026-12-04: "Ops merges on go"; "If a deploy needs sudo, it doesn't
need me. But limit that change to @ops only." Every other agent keeps the old rule —
root steps are written down, not run — and hand those steps to ops.

This file is the human-readable half of the contract. The mechanical half is two
programs that read the same module (`hermes_cli/pr_pipeline.py`) so they cannot drift:

| Piece | What it is | Why it exists |
| --- | --- | --- |
| `.woodpecker/gate.yaml` step `rollback-plan` → `scripts/check_pr_rollback.py` | **Retired 2026-12-15** (card t_7c616cfd): the CI check that failed a PR whose GitHub body had no concrete `## Rollback` section. The rule survives where the check now lives: `deploy_gate` re-reads the PR body at merge time and refuses without a concrete plan, and the reviewer reads it during review | A prompt-only rule gets skipped by cheaper models about a third of the time (Evan, 2026-12-04), so the rule stays mechanical, not asked politely — only its enforcement point moved out of CI |
| `python -m hermes_cli.deploy_gate` | ops's pre-merge gate: exit 0 = merge-go, 2 = refused, 3 = cannot-decide (treated as refused) | The reviewer's verdict, the green-at-head fact (a CI status for CI repos; the reviewer attestation for repos listed in `kanban.pr_hold.no_ci_repos` — this one is), the rollback rule, and main-drift (origin's base tip must still be an ancestor of the PR head) are re-checked mechanically at merge time — a stale green does not survive a pushed fix, and neither does a stale base |

## Quality gate without per-PR CI (elight/hermes-agent, since 2026-12-15)

Evan ruled 2026-12-14: this repo leaves automatic per-PR CI. Wherever any
process below says "CI green", for this repo it means the **reviewer
attestation** — Levi's review attesting, at the final head sha, that (a) the
tests that should've been built are in the diff (or why none were required)
and (b) reviewer-run targeted checks pass: `scripts/check` on the changed
files, the diff's own test files, and their neighborhood, with the commands
and result tails posted on the PR. The machinery (`deploy_gate`, the board's
pr-hold, worker prompts) reads that attestation mechanically for repos listed
in `kanban.pr_hold.no_ci_repos`; silence and absence still refuse. The GitHub
leg is a marker tripwire — every fleet actor posts to GitHub as `elight` under
shared auth, so the reader cannot prove WHO wrote an attesting body and instead
names each hit's author login, artifact kind, and review state in the gate
evidence for the reader to judge; the identity-bound gate is the board's
VERDICT lane. The
wording of record is the hermes-agent paragraph of the fleet
`software-lifecycle` skill; this paragraph mirrors it — fix the skill first.

Config scope (t_92a20bb1, found again on t_f11a30b7): the `kanban.pr_hold.*`
block is board-wide ship policy and resolves from the BASE-home config
(`~/.hermes/config.yaml`), never from the seat profile's own config — the same
base-home doctrine as the reviewer seat table. A gate fired from any named
profile's `HERMES_HOME` therefore sees the same no-CI lane as one fired from
the base home; before that fix an ops-profile fire lost the list and refused a
no-CI PR on "CI is not green". Copies of `kanban.pr_hold` inside profile
configs are inert by design — never "repair" a lane by copying the key into a
profile.

Cadence (Evan's ruling of 2026-12-14): the sum of all changed tests runs once
a day on direwolf (changed-tests digest), and once a week the **full** suite
runs on gozer. Between an unsafe merge and the next catcher, regressions are
caught by review plus targeted checks only — the accepted trade; do not
silently re-add a CI gate.

## The hand-off (who moves what)

The ship chain is: author -> `principal-engineer` (Levi) reviews -> **go** -> `ops`
merges + deploys -> done. The verdict travels on the first line of the decider's
completion call; the kernel turns it into the durable comment and the reassign:

1. The decider's `kanban_complete` carries the verdict: the summary's **first line**
   is exactly:

   ```
   [principal-engineer] VERDICT: go
   ```

   (`VERDICT: approve` is accepted as the legacy spelling; `VERDICT: no-go` refuses.
   The deployer reads the **last** such line authored by the reviewer profile; later
   verdicts supersede earlier ones, and prose mentions never count — only line 1.
   `deploy_gate` parses both transports for that line — the card's comment lane and
   the task row (`tasks.result` plus the latest closed run's summary authored by the
   reviewer profile) — and refuses when the two lanes disagree, citing both (card
   t_fd733cdd: a summary-only GO used to stall the ship chain).)
   The gate's SIGNERS are the profile the card was handed off to — the `reviewer`
   booked on the card's latest `review_requested` event — plus `principal-engineer`
   as the default (card t_35134d0b, Evan's ruling 2026-12-14: changelog cards are
   reviewed by `ops`, and a decider-seat-only signer refused ops's `[ops] VERDICT:
   go` on t_5f739470 for ~15 h). The recorded reviewer signs only when the board
   corroborates it as NOT the card's author: a profile that handed the card to
   review (its `review_requested` run, or the hand-off's booked implementer) is
   rejected as a signer with a printed `REJECTED as signer` evidence line, and a
   hand-off attributing no implementer corroborates no reviewer — fail closed to
   the default signer. No flag is needed and none should be improvised:
   `--reviewer-profile` remains an operator override that names exactly one signer.
   Two signers that disagree refuse like disagreeing lanes do, citing each author.
2. The kernel carries the hand-off inside that one `kanban_complete`, so the decider
   needs no CLI call. On boards whose base-home `config.yaml` carries a
   `kanban.reviewer_roles` seat table with distinct decider and deployer rows the
   card is NOT completed: the verdict lands as a board comment authored by the
   decider, the review run closes as `completed`, and the card is reassigned to the
   deployer profile at `ready`, which spawns the deployer worker. Comment, run close
   and reassign land in one write transaction, so the ops gate can never observe a
   reassign without its verdict comment (the gate re-reads the board and refuses when
   neither lane carries a `go`). A review-seat complete whose first line is not the
   verdict is refused
   in place — the run stays open and the reviewer retries with a corrected summary;
   prose that merely mentions a verdict does not count. A no-go goes through
   `kanban_request_changes` (back to the author), never through complete. Without the
   seat table the reviewer's `kanban_complete` stays terminal, byte-for-byte old
   behaviour. `hermes kanban reassign <task> ops` remains the operator-only path
   (worker shells are fenced from CLI board mutations) and should not be needed while
   the seat table is configured.

## Ops procedure (the deployer seat)

The seat prompt is `docs/pipeline-prompts/deployer.md` (git-managed, versioned); this
runbook carries the fleet-specific steps around it.

1. **Run the gate before touching anything:**

   ```bash
   cd ~/.hermes/hermes-agent   # the live checkout this box runs
   export GH_TOKEN="$(gh auth token)"   # optional for a public repo; avoids the 60-req/h unauthenticated limit
   .venv/bin/python -m hermes_cli.deploy_gate --repo <owner>/<repo> --pr <n> --task <card-id>
   ```

   Use the checkout's own `.venv/bin/python`: the system `python3` lacks the board-DB
   dependencies, so the gate exits 3 (cannot-decide) — correct, but useless. The gate
   ships in this PR; before it lands, run it from the PR's own worktree in the canonical
   clone (`/home/claude/repos/elight/hermes-agent/.worktrees/<branch>`) with that clone's
   `.venv/bin/python`. That form was verified live on 2026-12-05 against PR #136,
   refusing correctly with no verdict on the card.

   It checks, against the live board and GitHub: latest reviewer verdict is `go`;
   GitHub's combined status is `success` at the PR's **current** head; the PR body has
   `## Rollback` with concrete steps; and — probed with `git` in the checkout you run
   from (or `--repo-dir <path>`, which must be a checkout **of the PR's repo**) — the
   freshly fetched `origin/<base>` tip is still an **ancestor** of the PR head. Ancestor
   means the merge product equals the reviewed bytes; a branch that already folded
   current main passes, a branch behind main does not: the gate then refuses with
   `[gate] main drifted <base>..<tip> since review` — fold current main into the branch,
   re-gate CI at the new head, and return the card to the reviewer for a fresh review
   (never merge on a stale base: two review chains were voided that way,
   hermes-reconciler#27 and ops-scripts#23). Exit 0 only when all four hold. Exit 2
   refuses with reasons; exit 3 (GitHub, board, or probe unreadable) is treated exactly
   like a refusal — a gate that skips on trouble gates nothing. Paste the `[gate]`
   evidence lines in a card comment either way.
2. **Merge** the reviewed head to `main` (a normal merge — never force-push, never
   rewrite the reviewed branch). Record the merge commit on the card.
3. **Deploy** following the card's `## Deploy steps`. If the card carries none, stop
   and send the card back to the reviewer: ops does not improvise deploy steps.
   On this box a hermes-agent deploy means: fast-forward the live checkout
   (`~/.hermes/hermes-agent`) to `origin/main`, then restart the gateway service.
   The live checkout is a deploy target, never an editing surface: every change is
   made in the canonical clone (`/home/claude/repos/elight/hermes-agent`, via
   worktree + PR), and `hermes update` refuses a dirty live tree by default
   (`updates.non_interactive_local_changes: refuse`).
   Root or Evan-owned paths: ops runs them itself (`sudo`, `systemctl`,
   `sudo -u evan ...`) — that is ops's unique privilege — and **logs every root
   command with its output on the card** so the deploy is auditable and reversible.
4. **Verify** every check the card lists, plus the named health check, recording
   command / expected / actual. Minimum for a code deploy: the commit hash on the
   target equals `origin/main`, and the service reports healthy. A verification you
   could not run counts as failed.
5. **Failed verification -> roll back immediately:** run the PR's `## Rollback` steps,
   post the evidence, and return the card to the reviewer
   (`hermes kanban reassign <task> principal-engineer` from the operator shell — worker
   shells are fenced from CLI board mutations — plus a comment saying what failed). Do
   not "fix forward" on a failed deploy without a fresh review.

## After a merge to main: update the stale branches (deployer + authors)

Every merge to `main` moves the base out from under every other open PR.
While CI ran, the Woodpecker clone held only the PR's own ref, so an open PR
whose branch predates the merge was **behind**: its `divergence-guard` step
printed `note: PR branch does not contain base <sha> (behind main)` and —
since card t_97702c9c — judged the PR's own merge-base diff instead of dying.
Per-PR CI ended 2026-12-15 (t_7c616cfd), but the update rule stands, now for
the checks that replaced CI: the health ratchet measures against pins main may
have moved, and reviewer-run `scripts/check` plus targeted tests must run at a
head that contains current main. Deployer/author step after any main merge, for
each open PR that must ship next:

```bash
gh pr update-branch --repo elight/hermes-agent <n>   # GitHub-side merge of main into the PR branch
# or, from the author's worktree (never a rebase of a reviewed head):
git merge origin/main && git push
```

Landing a guard/gate fix on `main` does NOT unstick older open PRs by itself: each
PR runs the CI steps from **its own tree**, so the update above is what moves a
stale PR onto the fixed bytes. The branch update moves the head, so the poller
re-gates it on its own — no nudge needed.

## The Rollback rule (CI-enforced)

Every PR body carries a `## Rollback` heading with **concrete steps** — at least one
list item or one fenced code block. "Revert the PR" as bare prose fails: a step is
something you can run.

An irreversible data migration must declare the marker `IRREVERSIBLE DATA MIGRATION`
and fill four labelled fields (all required, CI-checked):

```
## Rollback
IRREVERSIBLE DATA MIGRATION — rewrites the kanban task_links rows.
- Data store: kanban.db (the shared board database)
- Backup command: `sqlite3 kanban.db ".backup /srv/backups/kanban-pre.db"`
- Backup lands: `/srv/backups/` on llmbox
- Restore command: stop the gateway, `cp /srv/backups/kanban-pre.db kanban.db`, restart
```

Take the backup **before** deploying. A backup counts as a rollback only once a
restore from it has actually worked.

Known backup gaps (cards `t_1299686d`, `t_0aa2eb7f`): the Hermes nightly backup
(`llmbox-hermes-backup`, the job on llmbox — the server at 192.168.1.97 — that copies
this VM's `~/.hermes` to disk and then to the NAS) does **not** carry `~/.ssh`, user
systemd units, Hindsight's Postgres under `~/.pg0`, or repos outside `~/.hermes`. A
deploy whose rollback depends on any of those has no backup to fall back on, and its
PR must say so in the Rollback section.

## What ops must not do

- Deploy anything but `main`.
- Merge without a passing `deploy_gate` run on the card.
- Invent or repair deploy steps mid-deploy — missing or broken steps go back to the
  reviewer, who is the only seat allowed to change them.
- Touch production data (migrations, row edits, credential changes) beyond what the
  card's deploy steps literally say.
