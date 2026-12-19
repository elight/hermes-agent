# Fork patch ledger: every change `elight/main` carries that upstream does not

One row per non-merge commit in `upstream/main..origin/main`. The roll-forward
process (`docs/upstream-roll-forward.md`) walks this list group by group and
records a merge verdict per row against it.

Since 2026-12-05 the upstream delta is landed by a staged train (card
`t_ab25e0fd`): ~300 upstream commits per PR, merged into `origin/nmm`, never
the whole delta at once. Per-step merge verdicts are summarized in
"Step-train merge verdicts" at the bottom of this file.

## Measurement basis

### Row-set basis (the 31 rows below)

| fact | value |
| --- | --- |
| measured | 2026-12-04 |
| fork tip | `origin/main` = `921517a242` (Merge PR #102) |
| upstream tip | `upstream/main` = `94485992ec` (NousResearch/hermes-agent) |
| merge base | `e169b184f8` (2026-11-28) |
| non-merge commits ahead | **31** (`git rev-list --count --no-merges upstream/main..origin/main`) |
| total commits ahead incl. merges | 41 |

Known drift (measured 2026-12-06): `origin/nmm` carries 112 non-merge commits
(184 incl. merges) that `origin/upstream-main` does not — the 31 rows cover
fork work only up to PR #102. The maintenance rule owed a row per later PR;
the merge-day regeneration at the end of the step train is the tripwire that
reconciles it. Do not read "31" as the live fork delta.

### Step-train basis (where the train lands: nmm)

The train's upstream side is the mirror branch `origin/upstream-main`
(pure fast-forward of NousResearch main), not `upstream/main`.

| fact | value (measured 2026-12-06) |
| --- | --- |
| fork landing tip | `origin/nmm` = `58954a7201` |
| upstream mirror tip | `origin/upstream-main` = `081854ff2b` |
| merge base | `bcda26ea60` (= step-1 cut, 2026-11-25) |
| gap `nmm..upstream-main` | 4666 |
| step 1 landed | 298 upstream commits via PR #141, merge `262b9f48fb` |

Remote names: the canonical clone (`/home/claude/repos/elight/hermes-agent`)
uses `origin` = `elight/hermes-agent` (fork), `upstream` =
`NousResearch/hermes-agent`. Card text that spells the range as
`origin/main..elight/main` refers to the same pair.

Regenerate the row set (re-run on merge day and reconcile):

    git fetch origin upstream
    git log --no-merges --format='%h %ad %s' --date=short upstream/main..origin/main
    git rev-list --count --no-merges upstream/main..origin/main

## Column legend

- **card** — kanban card id; `(#NN)` = the elight/hermes-agent PR that landed it.
- **proof test** — test file(s) added or modified by the commit; `untested` = the
  commit touched no test file.
- **verdict** — `ours` (upstream has no equivalent: `git cherry` patch-id shows
  no match, and grep of the upstream tree finds none of the feature's names) or
  `drop candidate` (upstream already provides the feature — their sha is cited).
- **churn** — number of upstream commits since base `e169b184f8` that touch any
  file this commit touches (measured 2026-12-04). High churn = expect conflicts.

## Group tally

| group | rows | drop candidates | untested |
| --- | --- | --- | --- |
| kanban | 16 | 1 | 0 |
| gateway | 2 | 0 | 0 |
| matrix | 2 | 0 | 0 |
| providers | 3 | 0 | 0 |
| cron | 1 | 0 | 0 |
| ci | 2 | 0 | 1 |
| deploy tooling | 3 | 0 | 2 |
| logging | 2 | 0 | 0 |
| **total** | **31** | **1** | **3** |

## kanban — deliverable gate (16 rows, group part 1/2)

All eight landed via PR #45 (merge commit `340af541d4`), all card `t_e1b48743`.

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `1dc810e10b` | t_e1b48743 (#45) | Deliverable gate: `complete_task`/`request_review` refuse, before any state change, when the run shows no durable work product; a fenced `deliverables:` manifest must verify entry-for-entry, else the `deliverable: none` sentinel exempts | tests/hermes_cli/test_kanban_deliverable_gate.py | ours · churn 4 |
| `7726c69c96` | t_e1b48743 (#45) | A card parked in `review` past 4h logs a `review_stale` event | tests/hermes_cli/test_kanban_review_staleness.py | ours · churn 9 |
| `d703f8fc76` | t_e1b48743 (#45) | The live-claim fence runs before the deliverable gate; 7 transition test files adapted | tests/hermes_cli/test_kanban_complete_live_claim_guard.py (+6) | ours · churn 4 |
| `6011290150` | t_e1b48743 (#45) | Gate F1: the sentinel counts only as a standalone line, never as a prose quote | tests/hermes_cli/test_kanban_deliverable_gate.py | ours · churn 0 |
| `c8db9eb94d` | t_e1b48743 (#45) | Gate F2: only a fenced `deliverables:` block counts as a contract | tests/hermes_cli/test_kanban_deliverable_gate.py | ours · churn 0 |
| `3dcdb6cb36` | t_e1b48743 (#45) | Gate F3 + PR-contract deferral + F4 declared-artifact checks | tests/hermes_cli/test_kanban_deliverable_gate.py | ours · churn 0 |
| `2719cc052f` | t_e1b48743 (#45) | Bare-completion lifecycle fixtures adapted to the gate (9 test files; test-only change) | tests/hermes_cli/test_kanban_block_kinds.py (+8) | ours (test-only) · churn 3 |
| `cf5de6c1a4` | t_e1b48743 (#45) | Keeps test_kanban_db.py at its FILE_LINES cap (test-only change) | tests/hermes_cli/test_kanban_db.py | ours (test-only) · churn 3 |

## kanban — respawn guard, healer, review lane, notifier (group part 2/2)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `8b630b1b3c` | t_4765f873 (#84) | Healer: cards blocked by crashes self-heal; shared-failure groups clustered and passed back for re-dispatch | tests/hermes_cli/test_kanban_healer.py, tests/hermes_cli/test_kanban_healer_pass.py | ours · churn 7 |
| `3de70b1ac7` | t_b13a4839, t_36d25d62 (#89) | Respawn guard split into its own module (file-line ratchet); `blocker_auth` judged from the latest run's error; review loop no longer deadlocks on guard stamps | tests/hermes_cli/test_kanban_respawn_guard/test_blocker_auth_stamp.py (+2), tests/e2e/core/kanban/test_kanban_rate_limit_review.py | drop candidate — upstream has its own respawn guard with blocker-auth judging: `2a2aa9670b` (#550; follow-ups `fdd1960b59`, `00bfbe9828`, `a1b4dcb98d`). Same file path, same feature, different implementation (blob diff 72+/80−) · churn 8 |
| `d5e0706400` | t_46dd2811 (#94) | Review-lane skills are advisory (an unloadable skill does not fail the worker); skill crashes self-diagnose onto the board | tests/gateway/test_kanban_result_exit.py, tests/gateway/test_session_kanban_skill_degradation.py | ours · churn 5 |
| `c42b0634df` | t_327353f1 (#96) | A review kickback never routes back into the reviewer's own run | tests/hermes_cli/test_kanban_review_lifecycle.py | ours · churn 4 |
| `965f76a162` | t_e6c1ade0 (#93) | A released shared-failure group re-arms only on fresh crash evidence | tests/hermes_cli/test_kanban_healer.py | ours · churn 0 |
| `83e977a65d` | t_d63d98a8 (#95) | Healer fingerprints the worker error tail; shared-failure clustering gated by park age (no cluster from stale evidence) | tests/hermes_cli/test_kanban_healer.py | ours · churn 5 |
| `d9f3dbc6d9` | t_a4202026 (#98) | A receipt refused by a final check is permanent for its wake lineage; the notifier unsubscribes instead of rewinding forever | tests/gateway/test_kanban_notifier_lineage_refused.py | ours · churn 6 |
| `ea3ca574ef` | t_f96d1f02 (#73) | `skills=` is resolved against the assignee's profile at card create/assign; a crash at preload aborts spawn with a diagnostic instead of running workerless | tests/hermes_cli/test_kanban_skill_preload_guard.py, tests/gateway/test_session_kanban_skill_degradation.py | ours · churn 0 |

## gateway

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `dad61432ad` | t_7e97179b (#41) | A beat pinned to a reset Bot Chat's dead generation lands: the by-title walk crosses the reset instead of refusing every cron `deliver: bot-chat` with `admission_conflict` forever | tests/gateway/test_bot_chat_delivery_after_local_reset.py | ours · churn 1 |
| `2daee1bd84` | t_a4202026 (carried on the #98 branch) | Repairs notifier/wake test fixtures broken by the deliverable gate (12 files; test-only change) | tests/gateway/test_busy_wake_admission.py, tests/gateway/test_kanban_notifier_apiserver_wake.py (+10) | ours (test-only) · churn 0 |

## matrix

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `3fc9188852` | PR #32 (review card t_9dddfd95) | Outbound bare `@handle` text is resolved to real MSC3952 `m.mentions` entries and pills (the adapter morphs what it sends) | tests/plugins/platforms/matrix/test_bare_mention.py | ours · churn 28 |
| `ec25880d61` | t_7370d17a (#77) | An inbound `@room` (`m.mentions.uses`) counts as a mention of this bot; `room_mention_wake` knob, default on | tests/gateway/test_matrix_mention.py | ours · churn 37 |

## providers

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `cb887d6a05` | t_3f010da1 (#43, supersedes #24) | Per-path provider locks: a persistently failing routed egress path stops being dialed fleet-wide; `providers` CLI + dashboard locks panel | tests/agent/test_provider_locks.py (+5) | ours · churn 89 |
| `1b07a934ae` | t_0a9bee09 (#97) | `relay_catalog` catches `httpx.InvalidURL` inside the dial check instead of letting it escape | tests/agent/test_provider_locks.py | ours · churn 0 |
| `0d2c6f493f` | t_66e8cf1a (#102) | Classifier unwraps prose relay envelopes (quota refusals inside 500s) and parses wall-clock reset windows | tests/agent/test_error_classifier_nested_status.py (+2) | ours · churn 22 |

## cron

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `c04a909ac7` | t_dec50558 (#90) | Never-dispatched engine-wake refusals retry in-run on a ladder; the failure is booked only after the ladder is exhausted | tests/cron/test_engine_wake_retry.py | ours · churn 29 |

## ci

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `40b8ed882e` | t_4b01347d (#46) | The fork is gated on the house Woodpecker server (llmbox): `uv sync --frozen` + `scripts/check` on every PR | untested | ours · churn 0 |
| `68d53d3065` | t_766f760e (#99) | Suite scratch prefers tmpfs, GC is bounded and prefix-scoped, runs end zero-residue | tests/scripts/test_suite_scratch.py (+4) | ours · churn 9 |

## deploy tooling

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `b4029b5cf3` | t_e75dadef (PR #50) | Recovers the test-Hermes (:10119) deploy tooling onto main: `deploy/deploy-test.sh`, `deploy/qa_gateway.py`, RUNBOOK | tests/ci/test_runbook_script_executability.py | ours · churn 0 |
| `8a3c01a674` | t_e75dadef (PR #50) | deploy-test.sh: fork remote is `origin` in the canonical clone; self-heal copy made unconditional | untested | ours · churn 0 |
| `c01b113cb2` | t_b9d3c3f4 (PR #50) | deploy-test.sh deploys a tag, not only a branch (`REF=`); SOAK.json + soak probe | untested | ours · churn 0 |

## logging

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `0777478457` | t_1ec1601f (#21) | One journal record per record (no duplicate handlers); idle SSE announce logs once then backs off | tests/gateway/test_stderr_formatting.py (+3) | ours · churn 16 |
| `ce5ce01274` | t_68927ab4 (#25) | Provider backpressure observed before delivery logs one WARNING, not an ERROR traceback | tests/agent/test_stream_pre_delivery_log_level.py | ours · churn 8 |

## How drop candidates were determined

`git cherry upstream/main origin/main` marks all 31 commits `+` (no patch-id
match upstream), so no patch was cherry-picked verbatim. Feature-level checks
(2026-12-04, against `upstream/main@94485992ec`): grep of upstream for each
patch's file names, function names, config knobs and subject text found no
upstream implementation, with one exception — `hermes_cli/kanban_db_respawn_guard.py`
exists upstream (`2a2aa9670b`, author date 2026-11-07, merged after base
`e169b184f8`) implementing the same respawn-guard/blocker-auth feature with a
different body. That is the single `drop candidate` row.

## Maintenance rule

Any PR that adds a non-merge commit to `elight/main` that upstream does not
carry must add a row here in the same PR (or the roll-forward will find a row
count mismatch, which is its tripwire).

## Step-train merge verdicts (staged upstream landing, card t_ab25e0fd)

Evan's rule (2026-12-05): land upstream in ~300-commit steps, one PR each into
`nmm`, each green in the Woodpecker gate at the exact head before merge; never
merge the whole delta; never resolve a conflict by deleting one side
(`docs/upstream-roll-forward.md` law — every side's INTENT must survive; a
deleted body must be a verified-absorbed duplicate). Full resolution verdicts
live in each step's merge-commit message; this ledger keeps the summary row.
These rows are NOT part of the 31-row fork-commit set above and do not count
toward the row-count tripwire.

| step | cut (upstream) | PR | merge on nmm | conflicted files | verdict summary |
| --- | --- | --- | --- | --- | --- |
| 1 | `bcda26ea60` (2026-11-25) | #141 | `262b9f48fb` | `hermes_cli/kanban_db/__init__.py` | Fork facade kept. Fork `_project_from_source_task` body dropped only after verifying absorption by upstream's superset `kanban_db_project_link.project_from_source_task` (zero call sites left). Upstream's inline `_normalize_task_skills` dropped as verbatim twin of fork's `task_skills.py` extraction (facade re-export kept; inline copy would shadow it). Dropped upstream `get_toolset_names` import had 0 refs in the merged file (self-imported at `task_skills.py:12`). |
| 2 | `c9e055019a` (2026-11-05 author; topologically after step 1's cut) | #167 | pending (branch head at this row's commit) | `tools/process_registry.py`, `tools/skills_hub.py` | `process_registry`: upstream moved the `process_manage` tool verbatim to `tools/process_manage_tool.py`; took theirs, fork-only `wrap_first_use` handler wrap (t_3d306600) ported to the new registration seam. Fork first-use test green 5/5 AFTER its import was ported (`_handle_process` now imported from `tools.process_manage_tool`; assertions unchanged — the test is edited by this PR, not untouched). `skills_hub`: union — kept fork `mkdir_under_hermes_home` import+6 uses (anti-poison-mkdir), took upstream's canonical `utils.url_safety` path (`tools/url_safety.py` is upstream's generated shim forwarding there). 4 payload-brought PLC0415 ratchet findings got sanctioned `# health: allow` exceptions instead of hoisting upstream imports. Manual-resolution census vs the automerge replay (exactly 9 files; every other payload file byte-identical to automerge): `tools/process_registry.py` (upstream blob taken; the sole fork hunk ported out), `tools/process_manage_tool.py` (wrap ported into upstream's new file), `tools/skills_hub.py` (import union), `tools/approval.py` + `tools/environments/local.py` + `tools/tts_tool.py` (allow-tags; upstream three-way elsewhere), `tools/environments/local_env_policy.py` (one inline PLC0415 tag), `agent/managed_worker.py` (one comment line moved to the moved seam), `tests/tools/test_process_recovery_first_use.py` (import split for the seam). |

## Fork-sync recovery verdicts (main→nmm conflict resolutions, fork-sync.md exit-10 runbook)

Rows for conflict resolutions performed under the `docs/fork-sync.md` Recovery
runbook (main → nmm). As in the step train, full resolution verdicts live in the
merge commit message; this ledger keeps the summary row. These rows are NOT part
of the 31-row fork-commit set and do not count toward the row-count tripwire.

| date | card | PR | merge on nmm | main × nmm | conflicted files | verdict summary |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-12-14 | t_c5903965 | #411 | pending (merge commit `a4d2a42c78`) | `df9c0e3996` × `6c70697c30` | `tools/kanban_tools_schemas.py` | keep-both union in the overlapping `KANBAN_LIST_SCHEMA` description + properties block. main (PR #382 feature-tag program): `feature` filter and `feature` output row in `kanban_list`, tightened feature-slug wording in `kanban_create`, feature-tag rule prose in `kanban_link`. nmm (schema-default program): `KANBAN_LIST_DEFAULT_LIMIT` (50) / `KANBAN_LIST_MAX_LIMIT` (200) constants and `default`/`maximum` keys on include_archived/limit/initial_status/goal_mode/completion_contract with prose numbers removed. No side deleted. Two-directional receipts, SHA-pinned: `git diff 6c70697c30..a4d2a42c78` = 9 files (main's payload only, zero smuggle); `git diff df9c0e3996..a4d2a42c78` = 2374 files (nmm-side content only — the standing fork delta; the merged schema file appears there carrying only nmm-side edits). A/B `tests/tools/test_kanban_tools.py`: 6F/55P at head vs 6F/54P on clean nmm `6c70697c30` — the 6 failures are the pre-existing deliverable-gate family (identical set), +1 passing test from the merge, zero new failures. |
| 2026-12-15 | t_309a2a60 | #455 | pending (merge commit `3452fd1d2b2`) | `eefcd04116` × `995d8ce779` | `hermes_cli/kanban_db/__init__.py`, `hermes_cli/kanban_db_project_link.py`, `tests/scripts/test_code_health_cli.py`, `tests/tools/test_process_registry/test_systemd_scope.py`, `tools/process_registry.py` | Split resolution per file, both sides' intent kept, no side deleted wholesale. The 3 kanban_db/code-health files adopt PR #451's adjudicated union byte-identically (blobs `41dcee046e39` / `bd30ebf90942` / `ade238306b8b`; zero main delta on them across `b3e2b0fb31..eefcd04116`): `kanban_db_project_link.py` = nmm's public helpers + main's `resolve_project_link` rewired to raise-on-unresolvable (drift `c3f9278dada`); `kanban_db/__init__.py` = main's move-out (facade byte-identical to main tip); code-health test = #450's mutation-adjudicated blob. `tools/process_registry.py` + `tests/tools/test_process_registry/test_systemd_scope.py` resolve to nmm's split (byte-equal to nmm; 2173 lines vs main's 2618 — FILE_LINES ratchet inert): main's CPUWeight payload is PORTED into nmm's home instead — `gateway/systemd_scope.py` gains the `*cpu_weight_properties()` argv fragment in `_systemd_scope_argv` and main's `range(3)` probe drop-retry (`expand-environment` first, then `note_cpu_weight_rejection`, else break), importing from `tools.process_registry_cgroup`; main's parallel carve `tools/process_registry_bus_env.py` is DROPPED as a duplicate of the `gateway/systemd_scope` derivation (zero importers at head, grep-verified). Main's new CPUWeight test `tests/tools/test_process_registry/test_cpu_weight_scope.py` is retargeted from `pr.*` seams to `gateway.systemd_scope` (13P). Round 2: `tests/hermes_cli/test_kanban_project_link.py` adopts PR #451's adjudicated adapted test (blob `1491b32f7ecd` — the 4 parametrized negatives now assert `create_task` raises `ValueError` "does not resolve … Refusing to degrade silently" with atomic refusal, plus a new positive pinning same-dir dir-child inheritance); the adopted raise had made nmm's degrade-to-unlinked assertions dead (merge head measured 4F/3P vs 7P at untouched base). Absorption: PR #451 (t_9fdb672e, main `b3e2b0fb31`) and PR #450 (t_254784fc, main `d6dfbae612`) are absorbed here — both main SHAs are ancestors of `eefcd04116`, the 3 shared resolution blobs are byte-equal, `merge-tree` rc=0 against each sibling both directions; merge exactly one (#455), close both siblings as absorbed. Receipts: round-2 delta vs `afb7817a04c` = `tests/hermes_cli/test_kanban_project_link.py` + this file only (0 bytes on every other file); landing scope `git diff --name-only 995d8ce779..<head>` = 30 files; per-file at fixed head `test_kanban_project_link.py` 8P, `test_kanban_board_project.py` 9P. Full verdicts in merge commit `3452fd1d2b2` + the round-2 fix commit. |
| 2026-12-16 | t_596e11dc | #467 | pending (merge commit `91e0416dbde`) | `66239cfa36` × `995d8ce779` | `hermes_cli/kanban_db/__init__.py`, `hermes_cli/kanban_db_project_link.py`, `tests/scripts/test_code_health_cli.py`, `tests/tools/test_process_registry/test_systemd_scope.py`, `tools/process_registry.py`, `tools/registry.py` | Absorption-first merge: branch rooted at PR #455's head (`afb4a6971b3`; #455's merge `3452fd1d2b2` has parents = this card's nmm `995d8ce779` × `eefcd04116`), so #455's 5-file resolution — and via its round-2 blob adoptions PR #451 (t_9fdb672e) and PR #450 (t_254784fc), whose every changed file is byte-equal inside #455 and whose verdicts #455's row above already carries — lands inside this PR by ancestry, whole, no re-derivation. Receipt: `git diff origin/pr-455 HEAD` empty on all five inherited files; `eefcd04116..66239cfa36` carries zero main delta on those paths (`git log --name-only` measured empty). Sole new conflict: `tools/registry.py` — nmm's static `_TOOL_MODULES` discovery WINS the layout (main's AST-scan helpers `_module_registers_tools`/`_tool_module_candidates`, already deleted by nmm, stay deleted; zero references at head), main's perf payload `06dc3ead024` PORTED onto nmm's rewritten `discover_builtin_tools()` (`import turn_legs` + `@turn_legs.legged("tool_registry")`); resolved blob = pr-455 blob + exactly those two lines (`git diff` receipt). `tools/process_registry_bus_env.py` stays DROPPED (main did not re-add it across `eefcd04116..66239cfa36`; measured empty). FILE_LINES: `agent/conversation_loop.py` took a line-1 allowance directive — merged file 2010 lines: at CI base `66239cfa36` the file is 1972, the nmm lane adds net +38 and the main lane +19 over their merge base (additive union); this merge's own hand-written diff on the file is zero; precedent `tui_gateway/methods_tools.py` (t_933652c3); package split carved to a follow-up card. Reviewer: merge exactly one of #455/#467 — merging #467 closes #450/#451/#455 as absorbed (cross-linked on all three). Receipts at final head: `scripts/check --base 66239cfa36` 1966 files 0 blocking / 2 pre-existing advisories, 23 checks ok; divergence-guard rc=0 (11 ledger paths, `Annotation: upstream-touched`); rollback-plan rc=0; key suites 85/85 (turn_legs 13✓, turn_leg_wiring 10✓, tree_layout 2✓, code_health_cli 43✓, project_link 8✓, board_project 9✓); payload batch 41 files → 3 failures, all A/B-identical on untouched `66239cfa36` (env-sensitive: `test_session_client_env.py` 2F Nous-Portal unconfigured, `test_environment_build.py` 1F uv-symlink `XPASS(strict)`); `check_tool_discovery` OK. Full verdicts in merge commit `91e0416dbde` + fix commit `31bf6e09906`. |
| 2026-12-16 | t_3e32c67d | #473 | pending (merge commit `1faaeda1e22`) | `921ac1d67b` × `995d8ce779` | `cron/scheduler.py` (the card's other 6 files auto-merge clean against #467 head; `merge-tree` measured) | Absorption-first successor on PR #467's head (`3039adf1be0`): #467/#455/#451/#450 payloads land by ancestry, main's 29-commit delta `66239cfa36..921ac1d67b` (8 first-parent) merges on top. Sole conflict `cron/scheduler.py`: main's external-worker move (`b7059a1ef5c` → `cron/scheduler_external_launch.py`) wins the layout; nmm's `tools.process_registry`→`gateway.systemd_scope` redirect ported into the new home; receipts: resolved-vs-main = ONLY nmm's out-of-region edits (`failure_type` incidents, `tools.mcp.*` package moves, `_origin_unresolved` extraction), resolved-vs-#467-head = ONLY main's move (+8/−459). Smuggle fixes (main bytes written against main's layout; the systemd-scope family lives in `gateway/systemd_scope.py` on nmm — the old attributes do not exist): redirects ported into `cron/scheduler_external_launch.py`, `gateway/session_worker_spawn.py`, `gateway/worker_scope_reaper.py` (3 imports + mint prose), and 3 main-side tests' seams retargeted onto the module the code reads (`test_process_registry_scope_mirror`, `test_session_scoped_spawn`, `test_worker_scope_reaper`); `hermes_cli/review_fanout.py` old-home ref left alone (untouched base-nmm bytes — PR #367's lane). `tools/process_registry_bus_env.py` stays DROPPED (delta carries zero commits touching it; measured). Carries gate-fix card t_b0f28935's sanctioned payload as an additive commit: two `# health: allow PLC0415` trailing comments (`tools/approval_detection.py`, `tools/process_registry_cgroup.py` — main-side bytes that main's own 29 commits (8 first-parent) do NOT fix, measured byte-identical/unchanged, so #467's gate red is inherited by any merge of this base), same sanctioned shape as the in-file line-38 precedent; merging #473 absorbs t_b0f28935. Round 2 (retry verification of crashed attempt): `tests/cron/test_worker_main_entry.py` (main-new via `44f1cb00529`/PR #469 — no nmm copy existed to conflict) had 3 tests patching `tools.process_registry.restart_safe_gateway_child_argv`/`systemd_user_bus_env`, attributes absent on nmm; seams retargeted onto `gateway.systemd_scope` (same smuggle class as the 3 files above), 6P per-file. Third `# health: allow PLC0415` allowance at `tools/process_registry_cgroup.py:132` (`op_daemon_guard_env`, arrived `a5c24e7a750`, same deliberate-lazy family as lines 38/71; the gate-fix covered only the two sites ops measured on #467 head). Reviewer: merge exactly one of #467/#473 — #473 is the leg that can pass the nmm-based check at main tip. |
| 2026-12-18 | t_986c644f | #498 | pending (merge commit `94a040dace9`) | `5601b4e4fe1` × `c4dcc2958e9` | `tools/process_registry.py` | Reverse-move keep-both, t_309a2a60 precedent. Card filed at main `bd20bb6c9fc`; second parent taken as main tip `5601b4e4fe1` (6 commits newer): `merge-tree` forecasts at BOTH shas give the identical single-file conflict and `git log bd20bb6c9fc..5601b4e4fe1 -- tools/process_registry.py` is empty, so one merge closes the whole 10-commit gap instead of minting a new-key card at the next automation tick. Conflicted file resolves byte-identical to nmm (nmm's move of the systemd-scope family to `gateway/systemd_scope.py` wins the layout); main's PR #481 (t_3d265682) `OOMPolicy=continue` edits PORTED onto the moved home — argv builder, probe drop-retry, both docstrings now call `optional_scope_properties()`/`note_scope_property_rejection()`. `tools/process_registry_cgroup.py` clean-merges main's new oom-policy helpers while KEEPING `cpu_weight_properties`/`note_cpu_weight_rejection` as internals, so nmm's `test_cpu_weight_scope.py` passes unchanged (13P). Main's new probe suite `tests/tools/test_process_registry/test_oom_policy_scope.py` retargeted from `pr.*` seams to `gateway.systemd_scope` (both monkeypatch forms; 11P). `tools/process_registry_bus_env.py` stays DROPPED (zero importers, grep-verified). Receipts at head: payload batch 10 files 120P/0F per-file; `scripts/check --only health --base origin/nmm` 19 files 0 blocking/0 advisory; divergence-guard predicted 0/19 ledger paths (no annotation); rollback-plan PASS; parents exactly `c4dcc2958e9` × `5601b4e4fe1`. |
| 2026-12-19 | t_c4551171 | #507 | pending (merge commit `c928684d707`) | `8e60c8b5cf` × `03dd04f430` | `cli.py`, `gateway/run_busy.py`, `hermes_cli/commands.py`, `ui-tui/src/app/slash/commands/session.ts`, `website/docs/developer-guide/gateway-command-parity.md`, `website/docs/reference/slash-commands.md` | Six keep-both unions on the slash-command surfaces hit by main's `/force` payload (PR #503, t_79075937 — recovery twin of `/model`: fail-open picker, dispatched mid-run). Card second-parent override: merged main TIP `8e60c8b5cf` (card sha `1153c04239`), forecasts measured identical 6-file sets at both shas and `git log 1153c04239..8e60c8b5cf` touches zero conflicted paths → one merge closes the whole 10-commit gap; tip delta carries only `.upstream/divergence.yaml` + `scripts/check` (tygate rows), which arms the divergence guard (bare `Annotation: upstream-touched`, live leg rc=0). Python files: main's entries land on nmm's layouts (`force` dispatch pair after `model` in `cli.py`; `force` appended to nmm's `_BUSY_DISPATCH_COMMANDS`; `force` CommandDef directly after nmm's expanded folded-hints `/model` row). `session.ts`: move-in-conflict — main extracted the `/model` run body into shared `runModelCommand` (+`force` entry); nmm had edited that body in place (`cmd` param, `/model --runtime` slash.exec branch); nmm's edits PORTED into the extracted function, both entries delegate. Both generated artifacts regenerated at the merged tree and byte-identical to the merge product: `gen_gateway_command_parity.py` → parity doc (91/26/18/47), `dump_desktop_slash_registry.py` → registry JSON; `check_docs_drift.py` rc=0. Crashed-attempt salvage: attempt 1 died (disk full) with a fully staged merge; every verdict re-derived from base-vs-parent diffs, merge re-run at tip. Receipts: resolved-vs-nmm = main's payload only on all six; payload suites 10/10 green (force busy dispatch, force picker recovery, gateway command parity, docs drift) + registry-surface sweep 54/54 (discord ×2, telegram forum, context fallback); full-surface `scripts/check --base origin/main` 1976 files 0 blocking / 2 pre-existing advisories, 23 legs 22 ok — sole red `footguns` is ambient poison (`tools/skill_rot_gate.py:357` utf-8 BOM read, blob `f0d2253565d` byte-identical at nmm tip, main tip AND merge head; A/B: `--only footguns --base origin/nmm` red too), fix owned by sibling cards t_e904568e/t_3aa214c9/t_d48f600e on MAIN — deliberately NOT fork-patched here. ui-tui vitest lane not run (no node_modules; install would write ~1 GB on a 98%-full disk — the class that killed attempt 1); TS union verified statically both directions, python parity contract green. Full verdicts in merge commit `c928684d707`. |
| 2026-12-18 | t_63b4dbb5 | #500 | pending (merge commit `cf514073d37`) | `f98f33f3271` × `1e6dc5a734d` | `tui_gateway/command_discovery.py` | Union keep-both: upstream's bounded-staleness `commands.catalog` response cache (PR #466 / t_65026a17) wins the conflict block wholesale — per-scope TTL/key/signature, deep-copied invalidated response, `HERMES_COMMAND_CATALOG_CACHE_TTL_S` kill switch, invalidation hooks in `agent/skill_commands.py` + `hermes_cli/plugins.py`, `cache=True` at the two request-path call sites — and the fork's two extra response keys (`plugin_busy_commands`, `retired`) are re-appended INSIDE the cached `response` dict so the cache stores the fork's full payload. No side deleted. Both directions measured: `git diff origin/nmm HEAD` = main's 7-file payload only (131 lines on the conflicted file, zero nmm-side content); `git diff origin/main HEAD` = nmm's fork slash-command edits only (53 lines, zero main-side content). Integration seam: main's new `tests/tui_gateway/test_command_catalog_cache.py` stubs `hermes_cli.commands` as a SimpleNamespace predating the fork's `retired_command_notices()`, so the merged `retired` key raised AttributeError — proven RED (15F) then the STUB retargeted (`retired_command_notices=dict`), production code untouched, 17/17 green. Payload batch 9 files green per-file (cache 17, plugin-discovery 3, slash-exec verdicts 2, retired TUI 1, verbose-mode 3, skill reload 2, install-root lint 4, ws-server `-k` 17, gateway plugin commands 36) + import smoke. `scripts/check --only health --base origin/nmm` 0 blocking/0 advisory; divergence-guard predicted 0/44 ledger paths (no annotation); rollback-plan PASS; parents exactly `1e6dc5a734d` × `f98f33f3271`. |
