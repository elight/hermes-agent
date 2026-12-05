# Fork patch ledger: every change `elight/main` carries that upstream does not

One row per non-merge commit in `upstream/main..origin/main`. The roll-forward
process (`docs/upstream-roll-forward.md`) walks this list group by group and
records a merge verdict per row against it.

## Measurement basis

| fact | value |
| --- | --- |
| measured | 2026-12-04 |
| fork tip | `origin/main` = `921517a242` (Merge PR #102) |
| upstream tip | `upstream/main` = `94485992ec` (NousResearch/hermes-agent) |
| merge base | `e169b184f8` (2026-11-28) |
| non-merge commits ahead | **31** (`git rev-list --count --no-merges upstream/main..origin/main`) |
| total commits ahead incl. merges | 41 |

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


## Catch-up 2026-12-05 (t_270dc545): post-ledger rows, added per the Maintenance rule

Measured on the roll-forward branch `code-monkey/t_270dc545-roll-forward` after
merging upstream tips `9bb4034647` + `78d8571396` + `0aa55f9bb5` and fork tip
`cd6d87225c`. The 31 rows above all survived this catch-up (none absorbed
upstream — `git cherry` re-check at merge time), and every merge reached zero
git conflicts; 32 files carried semantic resolutions in merge `99f444099b`
(replay-verified; per-row verdicts are recorded on card `t_270dc545`).

`git rev-list --count --no-merges upstream/main..HEAD` on this branch = **68**:
31 original rows + 34 rows below + 3 known rowless commits —
the commit that adds this section (self-reference, same as `1db47eeddc` was for
the original measurement), and the CI red-probe pair (probe + revert, net-zero
content; shas and CI evidence in the catch-up PR).

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `54482def4a` | t_bd031f52 (#124) | complete the roster-preview invalidation set | tests/tui_gateway/test_profile_roster_invalidation_wiring.py | ours · catch-up merged clean |
| `092b8dfaf0` | t_bd031f52 (#124) | move invalidation wiring to one dispatch choke point | tests/tui_gateway/test_profile_roster_invalidation_wiring.py | ours · catch-up merged clean |
| `6eeda80e38` | t_bd031f52 (#124) | invalidate session previews where this process writes the store | tests/tui_gateway/test_profile_roster_invalidation_wiring.py | ours · catch-up merged clean |
| `f3e1bb9bd7` | t_787881bd (#118) | fixture card carries the deliverable: none sentinel | tests/cron/test_cron_kanban_env_isolation.py | ours · catch-up merged clean |
| `6f67824ab0` | t_787881bd (#118) | restore module bindings after importlib.reload pollution | tests/_fixtures/module_state.py (+10) | ours · catch-up merged with semantic fix (99f444099b) |
| `67fc219f52` | t_787881bd (#118) | scrub MATRIX_HOME_ROOM and the remaining channel-shaped vars | tests/_fixtures/env_filter.py | ours · catch-up merged clean |
| `feceb02fb2` | t_2c353f83 (#117) | never-started dispatch claims terminalize as missed, not unknown | tests/cron/test_dead_owner_claim_reclaim.py (+2) | ours · catch-up merged with semantic fix (99f444099b) |
| `240fc27005` | t_4e83d94a (#115) | heal_archived_parent warns once per state; repeats at DEBUG | tests/hermes_cli/test_kanban_healer.py | ours · catch-up merged with semantic fix (99f444099b) |
| `ddeb16d44b` | t_8f8033d8 (#113) | restore ensure CLI JSON path; pin refusal branch | tests/hermes_cli/test_profiles_root_home_guard.py | ours · catch-up merged clean |
| `3d3f476531` | t_6b58ad7b (#114) | package split, config-scoped roster TTL, honest staleness record | tests/hermes_cli/test_profiles.py (+2) | ours · catch-up merged clean |
| `69d4dcd58a` | t_8f8033d8 (#113) | close poisoned-boot mkdir leaks at resolver, boot lock, detached child | tests/hermes_cli/test_profiles_root_home_guard.py | ours · catch-up merged clean |
| `3ffd4d3e4a` | t_6b58ad7b (#114) | one roster walk per TTL and per-method RPC latency accounting | tests/conftest.py (+8) | ours · catch-up merged clean |
| `bb5716a636` | t_8f8033d8 (#113) | poisoned boots get one refusal, never create-profile advice | tests/hermes_cli/test_profiles_root_home_guard.py | ours · catch-up merged clean |
| `6c4e86b62b` | t_8f8033d8 (#113) | refuse any home materialization at the profiles container | tests/hermes_cli/test_profiles_root_home_guard.py | ours · catch-up merged with semantic fix (99f444099b) |
| `5a8011a27b` | t_25a0538e (#85) | wire reviewer roles — skills, mapping, canonical format, gates | tests/skills/test_reviewer_role_skills.py | ours · catch-up merged clean |
| `f4aa4ee22b` | t_69607cbc (#101) | attribute_held no longer doubles the board slug | tests/hermes_cli/kanban_db_dispatch/test_suppression.py | ours · catch-up merged clean |
| `35859f1db1` | t_69607cbc (#101) | repoint hook-site table at the kanban_db_dispatch package | untested | ours · catch-up merged clean |
| `442e544f01` | t_69607cbc (#101) | kanban_db_dispatch package per review round 1 | tests/hermes_cli/kanban_db_dispatch/test_cap_double_spawn_leak.py (+1) | ours · catch-up merged with semantic fix (99f444099b) |
| `74240f4ff0` | t_3f79b4b7 (#88) | BOM-tolerant disk parse; split identity fixture past the CC gate | tests/hermes_cli/test_gateway_runtime_service.py | ours · catch-up merged clean |
| `f88d12865c` | t_704fb54c (#111) | date-close the roll-forward doc's RUNBOOK drift note | untested | ours · catch-up merged clean |
| `ed0af7cdc4` | t_704fb54c (#111) | repoint deploy-test.sh's CANON_DIR default and the unit Description | untested | ours · catch-up merged clean |
| `8a8014b444` | t_704fb54c (#111) | point the RUNBOOK at the canonical clone's real path | untested | ours · catch-up merged clean |
| `c873ee5219` | t_4cfd1800 (#110) | an approval card's receipt is not its delivery — probe once, fall back loudly | tests/gateway/test_matrix_approval_delivery_probe.py | ours · catch-up merged with semantic fix (99f444099b) |
| `03b6a2ec70` | t_fe07a02e (#109) | quota guards read the diagnostic wrapper, never the worker's quoted tail | tests/hermes_cli/test_kanban_healer.py | ours · catch-up merged with semantic fix (99f444099b) |
| `21a20eb297` | t_4cfd1800 (#107) | carry the restart-cancelled notice into the 16 shipped locales | untested | ours · catch-up merged clean |
| `b002e44414` | t_4cfd1800 (#107) | a restart used to forget live gates; now they cancel loudly | tests/gateway/test_approval_restart_orphan.py | ours · catch-up merged clean |
| `5c73c0d81f` | t_a570069c (#105) | date the closed production drift window; record repointed remotes | untested | ours · catch-up merged clean |
| `fe1ee60a7c` | t_4cfd1800 (#106) | gate cards open with the human they need; timeouts always leave a trace | tests/gateway/test_approval_attention.py (+1) | ours · catch-up merged with semantic fix (99f444099b) |
| `7cb091fdb2` | t_a570069c (#105) | the standing upstream roll-forward process, step by step | untested | ours · catch-up merged clean |
| `1db47eeddc` | t_d284a4e9 (#104) | ledger of the 31 non-merge commits ahead of upstream | untested | ours · catch-up merged clean |
| `2633652fc9` | t_69607cbc (#101) | name the per-profile cap in stuck-dispatcher warnings; honest cap source; cap-override reporting | tests/hermes_cli/test_kanban_cap_double_spawn_leak.py (+2) | ours · catch-up merged clean |
| `6b2e59fe66` | t_3f79b4b7 (#88) | corroborate identity refusals against disk; one reload before final | tests/hermes_cli/test_gateway_runtime_service.py | ours · catch-up merged clean |
| `0e17f8328c` | t_3f79b4b7 (#88) | name the fired identity rule and re-read before refusing | tests/hermes_cli/test_gateway_runtime_service.py | ours · catch-up merged clean |
| `0826da1d2a` | t_270dc545 (catch-up PR) | Catch-up gate resolution: restore the cron-fixture `import hermes_constants` the first merge dropped (F821), and carry `health: allow` waivers for upstream-authored lines that meet the stricter fork ratchet only after the catch-up import (PLC0415/BLE001/F811/CC), plus an honest provenance FILE_LINES waiver for agent/error_classifier.py (1835→1996 upstream + ~76 fork-carried rows) | tests/cron/test_jobs_shrink_merge.py | ours (catch-up mechanics) · churn 0 |

## Maintenance rule

Any PR that adds a non-merge commit to `elight/main` that upstream does not
carry must add a row here in the same PR (or the roll-forward will find a row
count mismatch, which is its tripwire).
