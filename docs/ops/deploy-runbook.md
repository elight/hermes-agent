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
| `.woodpecker/gate.yaml` step `rollback-plan` → `scripts/check_pr_rollback.py` | CI check that fails a PR whose GitHub body has no concrete `## Rollback` section | A prompt-only rule gets skipped by cheaper models about a third of the time (Evan, 2026-12-04), so the rule is enforced in CI, not asked politely |
| `python -m hermes_cli.deploy_gate` | ops's pre-merge gate: exit 0 = merge-go, 2 = refused, 3 = cannot-decide (treated as refused) | The reviewer's verdict, GitHub's CI state, and the rollback rule are re-checked mechanically at merge time — a stale green does not survive a pushed fix |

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
   verdicts supersede earlier ones, and prose mentions never count — only line 1.)
2. The kernel carries the hand-off inside that one `kanban_complete`, so the decider
   needs no CLI call. On boards whose base-home `config.yaml` carries a
   `kanban.reviewer_roles` seat table with distinct decider and deployer rows the
   card is NOT completed: the verdict lands as a board comment authored by the
   decider, the review run closes as `completed`, and the card is reassigned to the
   deployer profile at `ready`, which spawns the deployer worker. Comment, run close
   and reassign land in one write transaction, so the ops gate can never observe a
   reassign without its verdict comment (the gate re-reads the board and refuses
   without it). A review-seat complete whose first line is not the verdict is refused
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
   `## Rollback` with concrete steps. Exit 0 only when all three hold. Exit 2 refuses
   with reasons; exit 3 (GitHub or board unreadable) is treated exactly like a refusal —
   a gate that skips on trouble gates nothing. Paste the `[gate]` evidence lines in a
   card comment either way.
2. **Merge** the reviewed head to `main` (a normal merge — never force-push, never
   rewrite the reviewed branch). Record the merge commit on the card.
3. **Deploy** following the card's `## Deploy steps`. If the card carries none, stop
   and send the card back to the reviewer: ops does not improvise deploy steps.
   On this box a hermes-agent deploy means: fast-forward the live checkout
   (`~/.hermes/hermes-agent`) to `origin/main`, then restart the gateway service.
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

## PR-completion contracts and GitHub plan tiers

A card's completion contract decides what `kanban_complete` proves against GitHub
(`hermes_cli/kanban_pr_acceptance.py`). Pick the spelling by what the target repo can
actually prove — the repository-required check set is read from the branch-rules API,
which GitHub **Free-plan private repos** do not have: even a repo admin gets
`403 "Upgrade to GitHub Pro or make this repository public to enable this feature."`
That response is treated as FEATURE_UNAVAILABLE (the GraphQL `branchProtectionRule`
source keeps feeding required checks), but with no protection configured either, the
zero-required fail-closed refusal stands and the URL arm can never go green.

| Repo shape | Spell the contract as | Why |
| --- | --- | --- |
| Public or paid-plan repo with required checks (`elight/hermes-agent`) | `OWNER/REPO` (binds to the PR URL on first publication) | Exact-head acceptance verifies the repository-required set |
| Free-plan private repo (`elight/llmbox`, `elight/ops-scripts`) | `pr-merged` | No ruleset/branch-protection feature exists; completion gates on the PR's `mergedAt` alone |
| No GitHub deliverable | `local-only` | No GitHub gate at all |

A card already bound to a PR URL on a plan-locked repo is not a dead end: from an
**operator shell** (worker shells are fenced from CLI board mutations) re-spell it:

```bash
hermes kanban edit <task-id> --completion-contract pr-merged
```

The value validates through the same `validate_contract` as creation; the rewrite is
recorded as an `edited` task event, and the next completion attempt follows the new
arm.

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
