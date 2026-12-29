# Fork patch ledger: every change the fork carries that upstream does not

One row per non-merge commit in `upstream/main..origin/nmm`. The roll-forward
process walks this list group by group and records a merge verdict per row. The
upstream delta lands by a staged train into `origin/nmm` — cuts of a few hundred
commits, one PR each, gates green at the exact head before merge; `main` is
production and receives `nmm` only at update time (`docs/fork-sync.md` is the
model that runs; `docs/upstream-roll-forward.md` carries the step procedure).
The ledger is the tripwire: a step that lands upstream commits must leave every
row it touched verdicted, and the row count must match the pinned measurement.

## Measurement basis (the row-count tripwire)

- measured 2026-12-19 against live tips; re-pin and re-count on every ledger update.
  (This re-pin belongs to roll-forward step 1/9, card t_42bcc3a6; see the
  Walk log at the foot of this file.)
- fork landing tip `origin/nmm` = `50dd1b54a02` ("Merge refs/remotes/origin/main into nmm (fork-sync)").
- fork main tip `origin/main` = `caf436e57c6` ("Merge pull request #521 from elight/hermes-agent/t_1ac87af8-soak-probe.sh-soak-idle-exits-0-and-neve").
- upstream tip `upstream/main` = `22acdf5ce7d` ("chore(plugin-catalog): pin amd-tokenlab-provider 1.0.1 with ").
- merge base of `origin/nmm` and `upstream/main` = `c9e055019a` (nmm's upstream lineage).
- **non-merge commits `upstream/main..origin/nmm` = 595 → 595 rows.** Split:
  595 on main's stack (`upstream/main..origin/main`) + 0 nmm-only house commits —
  the 23 house commits that the 2026-12-17 pin found nmm-only have since been
  folded onto `main` by fork-sync.
- total commits incl. merges: 1397.
- target: the latest official release tag `v1.0.6` = `bfc3c81caa` (2026-12-16 13:12 -0800); gap
  `c9e055019a..v1.0.6` = 11,978 commits (9,194 first-parent).
  The current upstream tip stands 14463 commits past the merge base.
- landing surface: `nmm` (the staged train), NOT `main`. The ledger measures
  `upstream/main..origin/nmm`; main's stack is the subset fork-sync folds into
  `nmm` every 15 minutes, plus 23 house commits that live only on nmm.

## Regenerating the row set

Two remotes, two fetches — `git fetch origin upstream` reads "upstream" as a
ref of remote `origin` and fails; each remote needs its own fetch:

```
git fetch origin
git fetch upstream
git rev-list --count --no-merges upstream/main..origin/nmm
git log --no-merges --format='%h %ad %s' --date=short upstream/main..origin/nmm
```

## Columns

- **commit** — short sha of a non-merge commit in `upstream/main..origin/nmm`.
- **card** — kanban card id; `(#NN)` = the elight/hermes-agent PR that landed
  it. Card ids are recovered from the commit subject, the PR branch name and
  the merged PR body; `—` = none found.
- **what it changes** — the 31 curated rows keep their hand-written
  descriptions (measured 2026-12-04); regenerated rows carry the commit subject
  verbatim.
- **proof test** — the test files the commit touches (`tests/**`), or
  `untested`.
- **verdict** — one of:
  - `ours` — no patch-identical commit upstream (`git cherry` shows `+`) and
    none of the files the commit adds exists in the upstream tree: the
    feature's home is fork-only.
  - `ours — verify` — a file the commit adds exists upstream; the step walk
    must compare implementations before keeping or dropping (4 regenerated
    rows).
  - `drop candidate` — upstream provides the feature; their sha is cited
    (1 curated row).
  - `empty` — no tree change: a CI re-gate nudge commit. Its patch-id is the
    empty diff, so `git cherry`'s `-` mark against it is an artifact, not
    evidence (all 36 `-` rows are empty commits).
- **churn** (inside the verdict cell) — number of non-merge upstream commits
  since the merge base `c9e055019a` that touch any file this commit touches
  (measured 2026-12-17). "Touches" counts both sides of a rename: a
  commit that moves `a` to `b` touches `a` and `b`, upstream-side and
  row-side alike. The 31 curated rows' churn numbers are recomputed
  against this base; their verdict text is unchanged.

## Group tally

`flagged` = verdicts that are not plain `ours · cherry+` (verify + empty + drop
candidate). Groups are mechanical: the most common top-level area of the files
the commit touches (test-only commits group under `tests/<subdir>`), so the
tally regenerates exactly.

| area | rows | flagged | untested |
| --- | --- | --- | --- |
| hermes_cli | 140 | 2 | 15 |
| gateway | 45 | 0 | 8 |
| (empty commits) | 39 | 39 | 39 |
| (root) | 37 | 0 | 18 |
| docs | 37 | 0 | 18 |
| tui_gateway | 33 | 1 | 9 |
| tests/hermes_cli | 27 | 0 | 0 |
| tests/tui_gateway | 25 | 0 | 0 |
| persistence | 19 | 2 | 4 |
| tests/gateway | 20 | 0 | 0 |
| tools | 24 | 0 | 5 |
| agent | 15 | 0 | 4 |
| cron | 16 | 0 | 2 |
| scripts | 13 | 0 | 1 |
| apps | 12 | 1 | 9 |
| plugins | 11 | 0 | 2 |
| deploy | 8 | 0 | 5 |
| tests/tools | 8 | 0 | 0 |
| .upstream | 9 | 0 | 5 |
| website | 7 | 0 | 2 |
| .woodpecker | 6 | 0 | 5 |
| tests/persistence_sqlite | 5 | 0 | 0 |
| optional-skills | 4 | 0 | 1 |
| pm | 4 | 0 | 0 |
| tests/smoke | 4 | 0 | 0 |
| tests/unit | 4 | 0 | 0 |
| locales | 3 | 0 | 1 |
| tests/_fixtures | 3 | 0 | 0 |
| tests/fixtures | 4 | 0 | 0 |
| modeld | 2 | 0 | 0 |
| tests/agent | 2 | 0 | 0 |
| tests/cron | 2 | 0 | 0 |
| tests/pm | 2 | 0 | 0 |
| .github | 1 | 0 | 0 |
| tests/acp_adapter | 1 | 0 | 0 |
| tests/contracts | 1 | 0 | 0 |
| tests/scripts | 1 | 0 | 0 |
| tests/skills | 1 | 0 | 0 |
| **TOTAL** | **595** | **45** | **153** |

## hermes_cli (140 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `1fe9486cfe` | t_3e32c67d (+2) #38/#473 | fix(kanban): cut new card branches from origin/main, not the clone's HEAD | `test_kanban_worktree_base_main.py`, `test_kanban_worktree_teardown.py`, +1 more | ours · cherry+ · churn 33 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `c3f9278dad` | t_3e32c67d (+2) #38/#473 | fix(kanban): raise on unresolvable project links instead of scratch-degrade | `test_kanban_board_project.py` | ours · cherry+ · churn 10 · walk4 359e9b10448: applies clean |
| `5c7aba37f3` | t_3e32c67d (+2) #38/#473 | feat(kanban): flag full clones in task workspaces at completion | `test_kanban_full_clone_flag.py` | ours · cherry+ · churn 2 · walk5 8bef4ccb93: applies clean |
| `a364f840cf` | t_3e32c67d (+2) #38/#473 | fix(kanban): cut card branches with --no-track | `test_kanban_worktree_base_main.py` | ours · cherry+ · churn 2 · walk5 8bef4ccb93: applies clean |
| `9f07f655f5` | t_3e32c67d (+2) #38/#473 | fix(kanban): scope the full-clone scan, bound the size walk | `test_kanban_full_clone_flag.py` | ours · cherry+ · churn 2 · walk5 8bef4ccb93: applies clean |
| `2b9457e4a7` | t_3e32c67d (+2) #38/#473 | refactor(kanban): extract project-link resolution; narrow fetch catch | untested | ours — verify: added path exists upstream (`hermes_cli/kanban_db_project_link.py`); step walk must compare implementations · cherry+ · churn 14 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `1dc810e10b` | t_e1b48743 (#45) | Deliverable gate: `complete_task`/`request_review` refuse, before any state change, when the run shows no durable work product; a fenced `deliverables:` manifest must verify entry-for-entry, else the `deliverable: none` sentinel exempts | `test_kanban_deliverable_gate.py` | ours · churn 6 · walk4 359e9b10448: applies clean |
| `7726c69c96` | t_e1b48743 (#45) | A card parked in `review` past 4h logs a `review_stale` event | `test_kanban_review_staleness.py` | ours · churn 17 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `d703f8fc76` | t_e1b48743 (#45) | The live-claim fence runs before the deliverable gate; 7 transition test files adapted | `test_kanban_complete_live_claim_guard.py`, `test_kanban_core_functionality.py`, +5 more | ours · churn 10 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean |
| `6011290150` | t_e1b48743 (#45) | Gate F1: the sentinel counts only as a standalone line, never as a prose quote | `test_kanban_deliverable_gate.py` | ours · churn 0 |
| `c8db9eb94d` | t_e1b48743 (#45) | Gate F2: only a fenced `deliverables:` block counts as a contract | `test_kanban_deliverable_gate.py` | ours · churn 0 |
| `3dcdb6cb36` | t_e1b48743 (#45) | Gate F3 + PR-contract deferral + F4 declared-artifact checks | `test_kanban_deliverable_gate.py` | ours · churn 0 |
| `4d60e633fa` | t_70c31f1b (+2) #223/#48 | fix(kanban): reap every pid a terminal run recorded, not just the broker | `test_kanban_terminal_worker_reaper.py` | ours · cherry+ · churn 13 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `6ef5c6b8cf` | t_1659b1cf (+2) #56 | fix(kanban): the decomposer prompt carries the canonical-clone worktree rule | `test_kanban_decompose.py` | ours · cherry+ · churn 0 |
| `8b630b1b3c` | t_4765f873 (#84) | Healer: cards blocked by crashes self-heal; shared-failure groups clustered and passed back for re-dispatch | `test_kanban_healer.py`, `test_kanban_healer_pass.py` | ours · churn 23 · walk2 6092fa72a3a: conflict fixed (hermes_cli/kanban_db_connect.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/kanban_db_connect.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `0e17f8328c` | t_3f79b4b7 (+1) #88 | fix(gateway): name the fired identity rule and re-read before refusing (t_3f79b4b7) | `test_gateway_runtime_service.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `6b2e59fe66` | t_3f79b4b7 (+1) #88 | fix(gateway): corroborate identity refusals against disk; one reload before final (t_3f79b4b7) | `test_gateway_runtime_service.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `3de70b1ac7` | t_b13a4839, t_36d25d62 (#89) | Respawn guard split into its own module (file-line ratchet); `blocker_auth` judged from the latest run's error; review loop no longer deadlocks on guard stamps | `test_kanban_rate_limit_review.py`, `__init__.py`, +2 more | drop candidate — upstream has its own respawn guard with blocker-auth judging: `2a2aa9670b` (#550; follow-ups `fdd1960b59`, `00bfbe9828`, `a1b4dcb98d`). Same file path, same feature, different implementation (blob diff 72+/80−) · churn 16 · walk1 8c82dfbf0dc: conflict fixed (`kanban_db_respawn_guard.py`, `test_kanban_rate_limit_review.py`) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `965f76a162` | t_e6c1ade0 (#93) | A released shared-failure group re-arms only on fresh crash evidence | `test_kanban_healer.py` | ours · churn 1 |
| `c42b0634df` | t_327353f1 (#96) | A review kickback never routes back into the reviewer's own run | `test_kanban_review_lifecycle.py` | ours · churn 7 · walk4 359e9b10448: applies clean |
| `83e977a65d` | t_d63d98a8 (#95) | Healer fingerprints the worker error tail; shared-failure clustering gated by park age (no cluster from stale evidence) | `test_kanban_healer.py` | ours · churn 13 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `ea3ca574ef` | t_f96d1f02 (#73) | `skills=` is resolved against the assignee's profile at card create/assign; a crash at preload aborts spawn with a diagnostic instead of running workerless | `test_session_kanban.py`, `test_session_kanban_skill_degradation.py`, +1 more | ours · churn 6 · walk1 8c82dfbf0dc: conflict fixed (`task_skills.py`)  · walk7 02709f58c8a: applies clean |
| `2633652fc9` | t_69607cbc (+2) #101 | fix(kanban): name the per-profile cap in stuck-dispatcher warnings; honest cap source; cap-override reporting | `test_kanban_cap_double_spawn_leak.py`, `test_kanban_dispatch_claim_allowlist.py`, +1 more | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `03b6a2ec70` | t_fe07a02e (+2) #109 | fix(healer): quota guards read the diagnostic wrapper, never the worker's quoted tail | `test_kanban_healer.py` | ours · cherry+ · churn 0 |
| `74240f4ff0` | t_3f79b4b7 (+1) #88 | fix(gateway): BOM-tolerant disk parse; split identity fixture past the CC gate (t_3f79b4b7) | `test_gateway_runtime_service.py` | ours · cherry+ · churn 4  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `442e544f01` | t_69607cbc (+2) #101 | refactor(kanban): kanban_db_dispatch package per review round 1 (t_69607cbc) | `test_kanban_cap_double_spawn_leak.py`, `test_cap_double_spawn_leak.py`, +2 more | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py, hermes_cli/kanban_db_dispatch/worker_argv.py, cron/scheduler_worker_env.py) — structural supersession proved; upstream flat-module commits 9e9b07a3af3 and 610eb918da3 retained in package/topic destinations; tests/hermes_cli/test_kanban_worker_argv.py + tests/hermes_cli/test_kanban_db.py + tests/cron/test_restart_safe_worker.py · walk5 8bef4ccb93: applies clean |
| `f4aa4ee22b` | t_69607cbc (+2) #101 | fix(kanban): attribute_held no longer doubles the board slug (t_69607cbc) | `test_suppression.py` | ours · cherry+ · churn 0 |
| `6c4e86b62b` | t_8f8033d8 (+1) #113 | fix(home): refuse any home materialization at the profiles container (t_8f8033d8) | `test_profiles_root_home_guard.py` | ours · cherry+ · churn 47 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `69d4dcd58a` | t_8f8033d8 (+1) #113 | fix(home): close poisoned-boot mkdir leaks at resolver, boot lock, detached child (t_8f8033d8) | `test_profiles_root_home_guard.py` | ours · cherry+ · churn 63 · walk1 8c82dfbf0dc: conflict fixed (`environments.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `3d3f476531` | t_6b58ad7b #114 | refactor(profiles): package split, config-scoped roster TTL, honest staleness record (t_6b58ad7b) | `test_profiles.py`, `test_profiles_list_cache.py`, +1 more | ours · cherry+ · churn 60 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `ddeb16d44b` | t_8f8033d8 (+1) #113 | fix(home): restore ensure CLI JSON path; pin refusal branch (t_8f8033d8) | `test_profiles_root_home_guard.py` | ours · cherry+ · churn 6 · walk5 8bef4ccb93: applies clean |
| `240fc27005` | t_4e83d94a #115 | fix(kanban): heal_archived_parent warns once per state; repeats at DEBUG (t_4e83d94a) | `test_kanban_healer.py` | ours · cherry+ · churn 0 |
| `037616d169` | t_3d536715 (+1) #130/#150 | Cache discovery manifest names across processes (#t_3d536715) | `test_declaration_cache.py` | ours · cherry+ · churn 2 · walk5 8bef4ccb93: applies clean |
| `9407d85fbf` | t_fce58510 (+1) #133 | fix(kanban): book an owner-wire loss as infrastructure, exit 79 (t_fce58510) | `test_kanban_owner_wire_loss.py`, `test_owner_wire_loss_classification.py` | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: conflict fixed (`managed_worker.py`, `runtime_session_store.py`, `session_managed_worker.py` +2 more)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_kanban.py, hermes_cli/kanban_worker_client.py) — scripts/check + code_health + affected tests |
| `f732d73a58` | t_80a878f7 (+2) #131 | fix(review): timeout on git history lookup in launch-log seam (HX006) | untested | ours · cherry+ · churn 0 |
| `bc9eff8085` | t_de6b1691 #134 | fix(update): void owed restart rows whose profile can never run again (t_de6b1691) | `test_update_restart_obligation_expiry.py` | ours · cherry+ · churn 10 |
| `0741b91c20` | t_de6b1691 #134 | fix(update): satisfy the health gate on the expiry rule's fail-closed catch-alls | untested | ours · cherry+ · churn 10 |
| `d6ca8d915b` | t_c5701324 (+2) #136 | feat(ops): mechanical ship gates — rollback-plan CI check + pre-merge deploy gate (t_c5701324) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `b40f5ac9b4` | t_c5701324 (+2) #136 | fix(ops): BLE001 waiver on the deploy-gate board-read seam (fail closed by design) | untested | ours · cherry+ · churn 0 |
| `c42c8b4185` | t_fc47ec59 #137 | fix(update): discharge undischargeable update debts (unreachable SHA, superseded profile gateway) | `test_update_fleet_sha_reach.py`, `test_update_posix_pause_supersession.py` | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/update_cmd_posix_pause.py) · walk4 359e9b10448: applies clean |
| `d4f3390e8e` | t_c5701324 (+2) #136 | fix(ops): commit->PR lookup uses the /pulls endpoint (pipeline 150 dogfood caught 422) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `1228e4ad02` | t_fc47ec59 #137 | fix(update): fold fleet module into package; harden SHA proof and supersession probe | `test_update_fleet_sha_reach.py`, `test_update_posix_pause_supersession.py` | ours · cherry+ · churn 20 · walk1 8c82dfbf0dc: conflict fixed (`install_root_lint_baseline.json`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/update_cmd_posix_pause.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `1ed9a433a1` | t_a390d5b8 (+2) #145/#150 | fix(kanban): a worker can close the card its own block parked (t_a390d5b8) (#145) | `test_kanban_self_closed_card.py`, `test_delegate_kanban_isolation.py`, +1 more | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`microhelpers.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `8263012d9c` | t_bfb4e0b8 (+2) #148 | refactor(serve): relocate cached identity matchers + liveness probe to topic modules (t_bfb4e0b8) | `test_web_server_status_topology_cache.py` | ours · cherry+ · churn 17 · walk1 8c82dfbf0dc: conflict fixed (`status.py`, `status_inline_source.py`)  · walk7 02709f58c8a: conflict fixed (gateway/status.py) · walk4 359e9b10448: conflict fixed (gateway/status.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `d64d803aee` | t_ff797608 (+2) #155 | fix(ws): close half-open legs a pinging client went silent on (t_ff797608) | `test_ws_ping_idle.py` | ours · cherry+ · churn 69  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `da27744c4d` | t_fa5d1f82 #158 | perf(plugin-catalog): parse the catalog once per file change, not per invocation | `test_plugin_catalog_parse_memo.py` | ours · cherry+ · churn 10  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/plugin_catalog.py) — scripts/check + code_health + affected tests |
| `5d8ab33571` | t_09402976 (+1) #160 | fix(gateway_runtime): a reconnecting client outwaits a booting multiplexer root | `test_gateway_runtime_ensure.py`, `test_gateway_runtime_progress.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `1732380054` | t_7dcb7881 (+2) #163 | fix(kanban): defer spawns whose assignee profile is parked | `test_kanban_dispatch_parked_profile.py` | ours · cherry+ · churn 17 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `plugins.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/plugins.py) — scripts/check + code_health + affected tests |
| `e574caf824` | t_fa5d1f82 #158 | perf(default-plugins): sign the live cache by content so the settled fast path survives refreshes | `test_settled_sig_stability.py` | ours · cherry+ · churn 22  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/default_plugins.py, hermes_cli/plugin_catalog.py) — scripts/check + code_health + affected tests |
| `397487cc87` | t_45e76d45 (+1) #173 | fix(update): drop paused-gateway custody whose recorded checkout was deleted | `test_update_pause_deleted_checkout.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: applies clean |
| `0bec884a33` | t_7dcb7881 (+2) #163 | refactor(kanban): move the spawnability gates out of the dispatcher facade | untested | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py, hermes_cli/kanban_db_dispatch/spawnability.py) |
| `e0216f4be1` | t_6e91f690 (+2) #184 | healer: recognize owner-fault crash loops, route incidents to ops, auto-release on clear (t_6e91f690) | `test_kanban_healer_owner_fault.py` | ours · cherry+ · churn 0 |
| `a551a7d7c9` | t_6e91f690 (+2) #184 | healer: persist the evidence-gated owner-fault verdict at open (t_6e91f690) | `test_kanban_healer_owner_fault.py` | ours · cherry+ · churn 0 |
| `fbf5150ac8` | t_3c111494 (+2) #183/#223 | feat(kanban): wire the deployer seat — VERDICT go hands off to ops, completion gates on mergedAt | `test_deployer_seat_chain.py` | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `199d221218` | t_c026612c (+1) #178 | feat(dashboard): TCP_USER_TIMEOUT half-open reaper for dashboard legs (t_c026612c) (#178) | `_tcp_user_timeout_child.py`, `test_web_server_tcp_user_timeout.py` | ours · cherry+ · churn 113 · walk1 8c82dfbf0dc: conflict fixed (`web_server_lifecycle.py`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/config_defaults/__init__.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/config_defaults/__init__.py) · walk4 359e9b10448: conflict fixed (website/docs/user-guide/configuration.md) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `c74a74a84e` | t_b670a34c (+1) #187 | feat(kanban): merge ready+review lanes into one priority queue; add review-lane park/dedup/escalation gates (t_b670a34c) | `test_kanban_host_cap.py`, `test_kanban_review_queue_merge.py` | ours · cherry+ · churn 18 · walk1 8c82dfbf0dc: conflict fixed (`microhelpers.py`, `__init__.py`, `plugins.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/plugins.py) — scripts/check + code_health + affected tests |
| `b04a948226` | t_1f2a243c (+2) #190 | feat(kanban): programmatic reviewer fan-out and code-only review auditor (t_1f2a243c) | `test_review_auditor.py`, `test_review_fanout.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `review_fanout.py`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/config_defaults/__init__.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/config_defaults/__init__.py, hermes_cli/kanban_db_dispatch/__init__.py) |
| `e5c5d3d641` | t_04714e3c #191 | feat(upstream): divergence ledger + CI guard + narrowed auto-merge | `test_upstream_divergence.py` | ours · cherry+ · churn 28 · walk1 8c82dfbf0dc: conflict fixed (`managed_worker.py`, `kanban_db_respawn_guard.py`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/update_cmd_posix_pause.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/spawnability.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/kanban_worker_client.py) — scripts/check + code_health + affected tests |
| `b4459cddf7` | t_1f2a243c (+2) #190 | refactor(kanban): pass scripts/check on the fan-out PR (t_1f2a243c) | `test_review_auditor.py`, `test_review_fanout.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `review_fanout.py`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/config_defaults/__init__.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/config_defaults/__init__.py, hermes_cli/kanban_db_dispatch/__init__.py) |
| `b27676905e` | t_5c732c6d (+2) #198 | Kill first, boot clean, build later: survive memory pressure at stop and boot | `test_cgroup_cleanup.py`, `test_venv_sync_pressure.py` | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: conflict fixed (`cgroup_cleanup.py`, `test_cgroup_cleanup.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `153219194e` | t_055dd556 (+2) #200/#205 | feat(kanban): reap run-owned jobs when their run ends; cap their lifetime | `test_kanban_worker_run_jobs_sweep.py`, `test_kanban_run_jobs_reaper.py`, +1 more | ours · cherry+ · churn 21 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `run_jobs.py`, `test_kanban_run_jobs_reaper.py` +4 more)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk5 8bef4ccb93: conflict fixed (gateway/session_kanban.py) — scripts/check + code_health + affected tests |
| `21f88627cc` | t_1f2a243c (+2) #190 | fix(kanban): review round 1 must-fixes MF1-MF6 on the fan-out (t_1f2a243c) | `test_kanban_review_fanout_dispatch.py`, `test_review_auditor.py`, +2 more | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `review_fanout.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` |
| `51d06a5aa7` | t_3c111494 (+2) #183/#223 | fix(kanban): clear the five gate findings from pipeline 316 (deployer seat) | untested | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `f2a96dffe0` | t_3c111494 (+2) #183/#223 | fix(kanban): deliver the deployer seat prompt under the key the context reads | `test_deployer_seat_chain.py` | ours · cherry+ · churn 0 |
| `57d75e8b3c` | t_b1f635f3 #222 | feat(modeld): picker reads warm lists from the daemon, direct probe as fallback | `test_client.py`, `test_fetch_splice.py` | ours · cherry+ · churn 38 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `ff5602d4f5` | t_a2333c15 #233 | feat(updates): stage pre-update backups on a configured volume | `test_backup_staging_dir.py` | ours · cherry+ · churn 72 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/config_defaults/__init__.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/config_defaults/__init__.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `4b07ff7bf3` | #226 | fix(kanban): boards list reports per-board DB paths and counts under pinned envs (#226) | `test_kanban_boards.py` | ours · cherry+ · churn 2  · walk7 02709f58c8a: applies clean |
| `f50f3177db` | t_ab9fa6f0 (+1) #232 | fix(kanban): staleness scanner counts the real reopen kind review_reopened | `test_kanban_review_staleness.py` | ours · cherry+ · churn 0 |
| `659108b3cd` | t_9d198d93 #185 | perf(serve): session browse reads share one pooled store handle (#185) | `conftest.py`, `test_browse_read_single_connection.py`, +1 more | ours · cherry+ · churn 52 · walk1 8c82dfbf0dc: conflict fixed (`test_browse_read_single_connection.py`)  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/_holder.py, tests/conftest.py) · walk4 359e9b10448: conflict fixed (persistence/sqlite/_holder.py, tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (persistence_assembly.py, tests/conftest.py) — scripts/check + code_health + affected tests |
| `f6a0735770` | t_b8d85cb2 (+1) #240 | fix(browse): a store missing only session_model_usage stays browsable | untested | ours · cherry+ · churn 39 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/_schema.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (persistence_assembly.py) — scripts/check + code_health + affected tests |
| `d5f56abf05` | t_b8d85cb2 (+1) #240 | fix(persistence): answer the browse drift-gap probe at the assembly door | untested | ours · cherry+ · churn 39 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/_schema.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (persistence_assembly.py) — scripts/check + code_health + affected tests |
| `12401c7791` | t_fa5d1f82 #225 | perf(launch): stamp the venv once per boot instead of twice across a worker child (#225) | `test_check_runtime_launch_reuse.py`, `test_client_venv_direct_first.py` | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `5ac23d9cd6` | t_3ed53b2b (+2) #255 | fix(kanban): back off the third dispatch after two owner-attach deaths on a card | `test_kanban_attach_backoff.py`, `test_kanban_healer.py` | ours · cherry+ · churn 21 · walk1 8c82dfbf0dc: conflict fixed (`kanban_db_respawn_guard.py`, `kanban.md`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `ea7a7c80d8` | t_08f15124 (+2) #259 | feat(kanban): release the active_pr hold by PR state; auto-route green PRs to review (t_08f15124) | `test_kanban_pr_hold.py` | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `kanban.md`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `9c16c7e3a2` | t_58084f5a (+1) #260 | fix(kanban): label reviewer seats "oneshot" so session.create accepts them | `test_review_fanout.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`review_fanout.py`) |
| `46147348c9` | t_3c111494 #261 | fix(kanban): balance the pr-merged GraphQL query; parse refusals classify bad_query | `test_kanban_pr_acceptance.py` | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |
| `a2ce0d29a7` | t_08f15124 (+2) #259 | fix(kanban): pr_hold escalation logs a refused block instead of swallowing it (t_08f15124) | untested | ours · cherry+ · churn 0 |
| `eef772a54f` | t_327591bb (+1) #262 | fix(ci): divergence guard judges the PR's own side, not main's tip | `test_upstream_divergence.py` | ours · cherry+ · churn 0 |
| `750b9787f5` | t_1f62519a (+1) #269 | fix(deploy_gate): ci_state_at_head must union commit statuses AND check-runs | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `f859e1e0b1` | t_16f07cdb (+1) #273 | fix(launchers): a torn checkout never boots the store interpreter's own tree | `test_update_recovery_closure.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `c2bf43204f` | t_97702c9c (+2) #277/#307 | style(footguns): encoding= on the text=True line — the line-based scanner cannot see continuation lines | `test_upstream_divergence.py` | ours · cherry+ · churn 0 |
| `e50f03ea8c` | t_2b57ec5f (+2) #283/#290 | refactor(persistence): route the reasoning reclaim through the StoreAdmin contract | `test_reasoning_reclaim.py` | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `4dd932ae36` | t_faaafaf3 (+2) #284 | perf(status): render /api/status JSON off the loop; bound per-poll session-list + gateway-config cost | `test_status_render_off_loop.py` | ours · cherry+ · churn 31 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/status.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `95c16a6f57` | t_faaafaf3 (+2) #284 | fix(status): render exotic dict keys and mirror encoder value shapes off the loop | `test_status_render_off_loop.py` | ours · cherry+ · churn 24 · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/status.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `19712d4a2c` | t_b99db248 #293 | fix(gateway): name -y as the live-session flag in restart refusal and --force help | `test_gateway_lifecycle_guards.py` | ours · cherry+ · churn 14 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `2a0f890016` | t_bf3a5f0f (+2) #297/#473 | feat(dispatch): pace worker fan-out on host CPU load (t_bf3a5f0f) | `conftest.py`, `test_cpu_dispatch_hold.py`, +4 more | ours · cherry+ · churn 39 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `test_systemd_scope.py`, `process_registry.py` +1 more)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py, tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `e7c9c68668` | t_15099569 #281 | fix(backup): sibling pre-update snapshots skip tombstoned profile homes (#281) | `test_backup_all_profiles.py` | ours · cherry+ · churn 36 · walk1 8c82dfbf0dc: applies clean · walk5 8bef4ccb93: applies clean |
| `5339f24bf1` | t_3c31b07e (+1) #312 | fix(update): settle a guaranteed parked-branch SKIP before the heavy phases | `test_update_parked_branch_guard.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `5e29208ddd` | t_9dbdf1af (+2) #313 | fix(kanban): never gate a deployer-seat dispatch on the open PR it exists to merge | `test_deployer_seat_release.py` | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: conflict fixed (`kanban_db_respawn_guard.py`) |
| `9922bed5ab` | t_9dbdf1af (+2) #313 | fix(kanban): auto-route books its synthesized run dispatcher-origin | `test_kanban_pr_hold.py` | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `1e90305419` | t_bc8e2598 (+2) #316 | fix(gates): the ambient daemon reads GitHub via its gh login; unreadable reads name their cause (t_bc8e2598) | `test_deploy_pipeline_gates.py`, `test_kanban_pr_hold.py` | ours · cherry+ · churn 0 |
| `5646ac5f99` | t_bc8e2598 (+2) #316 | fix(gates): clear the two judge findings on the gh-token fallback (t_bc8e2598) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `188b919c10` | t_d7366009 #317 | fix(kanban): hard deletes leave a durable audit row; dashboard DELETE enforces archive-first (t_d7366009) | `test_kanban_delete_audit.py`, `test_kanban_dashboard_plugin.py` | ours · cherry+ · churn 21  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `66e8ff808f` | t_ef55bc22 #321 | fix(gateway): interrupt consent is real; unconfirmed profile acks exit 1 | `test_gateway_lifecycle_guards.py`, `test_gateway_multiplex_lifecycle.py`, +2 more | ours · cherry+ · churn 95 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `89646a8e3e` | t_b32bfc4d #325 | feat(telemetry): declared long-polls record as stream aggregates, not slow requests (8959) | `test_perf_telemetry.py` | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `9630e08d27` | t_defe0b51 (+1) #326 | profiles.list: serve rosters stale-while-revalidate; polls never wait on store walks | `test_profiles_list_cache.py`, `test_profile_roster_recompute_floor.py`, +1 more | ours · cherry+ · churn 0 |
| `22f9606b28` | t_eb749f12 (+1) #329 | fix(sessions-search): root-walk waves must fetch the parent each walk is about to test | untested | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `ec083eb0af` | t_eb749f12 (+1) #329 | fix(sessions-search): cap the accept pass before appending, not after | `test_web_server_session_search.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `eaa16affc4` | t_defe0b51 (+1) #326 | profiles.list SWR: satisfy the health ratchet (HX012 x2, HX013 x10) | `test_profiles_list_cache.py`, `test_profile_roster_recompute_floor.py`, +1 more | ours · cherry+ · churn 0 |
| `f10a860c99` | t_defe0b51 (+1) #326 | profiles.list round 3: guard the refresh kicks; close the generation-guard window | `test_profiles_list_cache.py`, `test_profile_roster_recompute_floor.py` | ours · cherry+ · churn 0 |
| `6cb057c25f` | t_f5008e7b #331 | perf(web): bounded-staleness response cache on the three session-list paths (8919) | `test_dashboard_sessions.py`, `test_api_sessions_cache.py`, +4 more | ours · cherry+ · churn 43 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py, tui_gateway/methods_config.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `d5eaf24296` | t_eb749f12 (+1) #329 | fix(lint): clear the health-gate S110s and ruff dict-kwargs the gate caught | `test_web_server_session_search.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `8fecdf9217` | t_5ef4f318 (+1) #333 | perf(web): read the profile sessions fan-out on a process pool (8909) | `test_profile_scan_pool.py`, `test_profiles_sessions_fanout.py`, +2 more | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `c4a6544a54` | t_8cc4d425 (+2) #335 | fix(kanban): runtime-parked profile refusals ride the infra exit; healer sees the runtime park (t_8cc4d425) | `test_kanban_healer_owner_fault.py`, `test_kanban_worker_socket_recovery.py` | ours · cherry+ · churn 1 · walk5 8bef4ccb93: conflict fixed (hermes_cli/kanban_worker_client.py) — scripts/check + code_health + affected tests |
| `a9f6cca422` | t_d89c2055 (+1) #338 | perf(oauth): book the OAuth long-poll parks in the stream family (t_d89c2055, prio 8959) | `test_desktop_signin_long_poll.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `d0ab8f9d4c` | t_5fb601f5 (+2) #346/#356 | fix(kanban): keep the worker-spawn cwd off the child's sys.path (t_5fb601f5) | `test_kanban_db.py`, `test_kanban_gateway_restart_handoff.py`, +2 more | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py, tests/hermes_cli/test_kanban_db.py) — fork-superset: upstream `89538dc51d9` prunes a `/opt/hermes/bin/hermes` argv case that is a live seam on the fork (spawnability argv resolution); the fork's two-case pin is a superset · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_kanban_db.py) — scripts/check + code_health + affected tests |
| `145bac0f68` | t_15ff704c (+2) #355 | perf(sidebar): fold the session-list sidebar onto the shared bounded-staleness cache (t_15ff704c) | `test_profiles_sidebar_cache.py`, `test_profiles_sidebar_failed_load.py`, +1 more | ours · cherry+ · churn 15 · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, tests/hermes_cli/test_profiles_sidebar_cache.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `5734049a96` | t_38098310 (+1) #358 | perf(worker): stop the one-turn worker probing PM for an update it cannot owe (t_38098310) | `test_managed_worker_boot_timing.py`, `test_plugin_catalog.py`, +1 more | ours · cherry+ · churn 35 · walk1 8c82dfbf0dc: conflict fixed (`managed_worker.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/plugin_catalog.py) — scripts/check + code_health + affected tests |
| `e567342591` | t_6e458d8a (+1) #360 | fix(pm): a checkout that never had a dependency env now installs one on boot instead of walling | `test_early_recovery.py` | ours · cherry+ · churn 20 · walk1 8c82dfbf0dc: conflict fixed (`environments.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `59f19d1fd1` | t_50207eb5 #364 | feat(kanban): feature tag on cards, inherited on breakdown (t_50207eb5) | `test_kanban_feature_tag.py`, `test_kanban_tools.py` | ours · cherry+ · churn 35 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/kanban_db_connect.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/kanban_db_connect.py, hermes_cli/kanban_output.py, website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `3f3393b981` | t_d8d5889d (+1) #366 | perf(dashboard): the sidebar signs on the deltas gate, not the state.db stat (8915 v3, fourth surface) | `test_profiles_sidebar_shared_cache.py` | ours · cherry+ · churn 15 · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `cef5d08e5a` | t_5491f1b5 #371 | feat(kanban): file a changelog-entry card when a feature's last card closes | `test_kanban_changelog_prompt.py` | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `4b149ca705` | t_23b58d2f (+2) #382/#411 | kanban: enforce the feature tag in link, fix slug-class wording, list by feature | `test_kanban_feature_tag.py`, `test_kanban_tools.py` | ours · cherry+ · churn 29 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/features/kanban.md) — scripts/check + code_health + affected tests |
| `35736bd6c9` | t_990f9134 (+1) #384 | t_990f9134: fold GET /api/profiles/projects/tree onto the shared session_list_cache | `test_profiles_projects_tree_shared_cache.py`, `test_profiles_sidebar_cache.py` | ours · cherry+ · churn 15 · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, tests/hermes_cli/test_profiles_sidebar_cache.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `b00b8e6ad7` | t_28a431d3 (+1) #386 | fix(venv_sync): the warm spare entry point is a one-turn worker too | `test_venv_sync_worker_launch.py` | ours · cherry+ · churn 15 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `b9af4d6aa8` | t_2a9952c2 #390 | update: refuse a dirty checkout by default instead of autostashing (t_2a9952c2) | `test_update_refuses_dirty_checkout.py`, `test_update_target_identity.py` | ours · cherry+ · churn 29 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk4-fixup eb482f701593: conflict fixed (cli-config.yaml.example) — tests/hermes_cli/test_config_edit_seed.py + tests/hermes_cli/test_shared_metrics_config_off_default.py |
| `06750235f2` | t_6abdbfc2 (+1) #403 | kanban: enforce the feature rule on decompose sibling edges; root fan-in exempt | `test_kanban_feature_tag.py` | ours · cherry+ · churn 0 |
| `93eacf3d97` | t_2a9952c2 #390 | update: refusal message lists dirty paths and names the canonical clone (review round 1) | `test_update_refuses_dirty_checkout.py` | ours · cherry+ · churn 13  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `490ec98180` | t_c93037b5 #407 | fix(dashboard): bounded fan-out lane, deadline degrade policy, convoy gauges (t_c93037b5) | `serve_handler_ledger.json` | ours · cherry+ · churn 80 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py, tests/hermes_cli/serve_handler_ledger.json)  · walk7 02709f58c8a: conflict fixed (tests/hermes_cli/serve_handler_ledger.json) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, tests/hermes_cli/serve_handler_ledger.json) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py, tests/hermes_cli/serve_handler_ledger.json) — scripts/check + code_health + affected tests |
| `205579f016` | t_ad761505 (+2) #423 | feat(kanban): serialise changelog-entry prompt cards behind open siblings | `test_kanban_changelog_prompt.py` | ours · cherry+ · churn 0 |
| `e17061ba08` | t_fd733cdd (+2) #424 | feat(deploy_gate): also read the verdict from the completion summary lane | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `8c0180b567` | t_bf3a5f0f (+2) #297/#473 | feat(dispatch): pace worker fan-out on host CPU load (t_bf3a5f0f) | `conftest.py`, `test_cpu_dispatch_hold.py`, +4 more | ours · cherry+ · churn 39 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`, `test_systemd_scope.py`, `process_registry.py` +1 more)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py, tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `8f05d5d7e9` | t_e93030ef #434 | perf(sidebar): bound the scan, degrade the answer, split the wait (card t_e93030ef) | `test_fanout_lane.py`, `test_profiles_sidebar_budget.py`, +3 more | ours · cherry+ · churn 38 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `29453c4185` | t_7c616cfd (+1) #437 | feat(kanban): reviewer-attestation green for no-CI repos (kanban.pr_hold.no_ci_repos) | `test_deploy_pipeline_gates.py`, `test_deployer_seat_chain.py`, +2 more | ours · cherry+ · churn 0 |
| `969439ab6d` | t_efa01e15 (+1) #438 | fix(kanban): recycle workspaces past empty board-db stubs; stop creating them | `test_kanban_boards.py`, `test_kanban_dispatch_claim_allowlist.py`, +1 more | ours · cherry+ · churn 11 · walk2 6092fa72a3a: conflict fixed (hermes_cli/kanban_db_connect.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (hermes_cli/kanban_db_connect.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `b7ee0546b3` | t_efa01e15 (+1) #438 | style(kanban): waive the HX015 advisory on _snapshot_db's read-only source open | untested | ours · cherry+ · churn 0 |
| `8e3de1d199` | t_1f8bfc8c #441 | docs(sessions): tell the truth about cycles in _lineage_roots; pin the cycle answer (card t_1f8bfc8c) | `test_web_server_session_search.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `66722ee25f` | t_7c616cfd (+1) #437 | fix(kanban): attestation evidence names author/kind/review-state; drop vacuous test assertion | `test_kanban_pr_hold.py`, `test_pr_pipeline_attestation.py` | ours · cherry+ · churn 0 |
| `b9c3c0bf9c` | t_3e32c67d (+2) #446/#473 | fix(update): dead-pid custody self-heals; fleet-restart catch-up is bounded | `test_dead_update_custody_reclaim.py`, `test_fleet_restart_pass_bound.py` | ours · cherry+ · churn 16 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `ada6d3d620` | t_3e32c67d (+2) #436/#473 | fix(cli): pin utf-8 on the five text-mode subprocess calls the #55658 ratchet caught | untested | ours · cherry+ · churn 18 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/update_cmd_posix_pause.py) · walk4 359e9b10448: applies clean |
| `481e5c7bf0` | t_3e32c67d (+2) #436/#473 | fix(observability): the v4 schema lost backup_staging_unavailable | untested | ours · cherry+ · churn 22  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `ae3e77718e` | t_3e32c67d (+2) #436/#473 | fix(cli): the last two un-pinned text-mode calls in pr_pipeline | untested | ours · cherry+ · churn 0 |
| `5d73b16f27` | t_3e32c67d (+2) #436/#473 | fix(update): the distribution contract outranks the venv-repair retarget | `test_update_streaming.py`, `test_gateway_service.py`, +2 more | ours · cherry+ · churn 34 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `06bf3c03ce` | t_3e32c67d (+2) #436/#473 | refactor: pay the FILE_LINES ratchet the branch grew | `__init__.py`, `test_unit_anchored_service_identity.py`, +1 more | ours · cherry+ · churn 32 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `1d0d4a95bf5` | — | kanban CLI: fail the no-flag shape closed too; correct the three website docs | untested | ours · cherry+ · churn 31 · walk1 8c82dfbf0dc: conflict fixed (`__init__.py`)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` |
| `6c6b4d09464` | — | feat(kanban): changelog prompt fires only for features that shipped a changeset | `test_kanban_changelog_prompt.py` | ours · cherry+ · churn 18 · walk1 8c82dfbf0dc: conflict fixed (`kanban.md`)  · walk7 02709f58c8a: applies clean |
| `8b5db7523da` | — | kanban CLI: fail the cross-board gate closed when own-board identity is unknown | `test_kanban_board_path_priority.py`, `test_kanban_boards.py`, +1 more | ours · cherry+ · churn 21  · walk7 02709f58c8a: applies clean |
| `97af1c05b0e` | t_79075937 | Add /force: the model picker that survives a dead probe and a busy turn (t_79075937) | `test_force_command_busy_dispatch.py`, `test_force_model_picker_recovery.py` | ours · cherry+ · churn 114 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `bb81289fc12` | t_5e200bf8 | Enforce the cross-board ruling in the CLI gate (t_5e200bf8) | `test_delegate_kanban_isolation.py`, `test_kanban_cross_board_ruling.py` | ours · cherry+ · churn 18 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/kanban_db_connect.py)  · walk7 02709f58c8a: applies clean |
| `d1045eac0d2` | — | fix(kanban): run-job reaper resolves its board the way the spawn stamps it | `test_kanban_run_jobs_reaper.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`run_jobs.py`, `test_kanban_run_jobs_reaper.py`) |

## gateway (45 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `0777478457` | t_1ec1601f (#21) | One journal record per record (no duplicate handlers); idle SSE announce logs once then backs off | `test_signal.py`, `test_stderr_formatting.py`, +2 more | ours · churn 41 · walk1 8c82dfbf0dc: conflict fixed (`web_server_lifecycle.py`, `test_web_server_listener_logging.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `dad61432ad` | t_7e97179b (#41) | A beat pinned to a reset Bot Chat's dead generation lands: the by-title walk crosses the reset instead of refusing every cron `deliver: bot-chat` with `admission_conflict` forever | `test_bot_chat_delivery_after_local_reset.py` | ours · churn 10 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `d5e0706400` | t_46dd2811 (#94) | Review-lane skills are advisory (an unloadable skill does not fail the worker); skill crashes self-diagnose onto the board | `test_kanban_result_exit.py`, `test_session_kanban_skill_degradation.py` | ours · churn 19 · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_kanban.py) — scripts/check + code_health + affected tests |
| `d9f3dbc6d9` | t_a4202026 (#98) | A receipt refused by a final check is permanent for its wake lineage; the notifier unsubscribes instead of rewinding forever | `test_kanban_notifier_lineage_refused.py` | ours · churn 18 · walk1 8c82dfbf0dc: conflict fixed (`session_local_recovery.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_local_recovery.py) — scripts/check + code_health + affected tests |
| `fe1ee60a7c` | t_4cfd1800 (+1) #106 | fix(approval): gate cards open with the human they need; timeouts always leave a trace | `test_approval_attention.py`, `test_approval_timeout_trace.py` | ours · cherry+ · churn 107 · walk1 8c82dfbf0dc: conflict fixed (`base.py`, `run_turn_runner.py`, `adapter.py`)  · walk7 02709f58c8a: conflict fixed (gateway/run_turn_runner.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `b002e44414` | t_4cfd1800 (+1) #107 | fix(approval): a restart used to forget live gates; now they cancel loudly | `test_approval_restart_orphan.py` | ours · cherry+ · churn 105 · walk1 8c82dfbf0dc: conflict fixed (`approval_pending_ledger.py`, `run_turn_runner.py`, `test_approval_restart_orphan.py`)  · walk7 02709f58c8a: conflict fixed (gateway/run_turn_runner.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `93b7072f5a` | t_bfb4e0b8 (+2) #148 | fix(serve): keep the status path off the event loop: cached liveness walks, bounded identity LRUs, stale-while-revalidate topology (t_bfb4e0b8) | `test_status_command_line_identity_caches.py`, `test_process_identity_canonical_matchers.py`, +2 more | ours · cherry+ · churn 17 · walk1 8c82dfbf0dc: conflict fixed (`status.py`, `status_inline_source.py`)  · walk7 02709f58c8a: conflict fixed (gateway/status.py) · walk4 359e9b10448: conflict fixed (gateway/status.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `9009afabb0` | t_3d306600 (+2) #152 | fix(gateway): hosted-service watcher tick skips scope rebuild when service is prepared | `test_session_hosted_service.py` | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: conflict fixed (`session_hosted_service.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `9330ce1818` | t_3d306600 (+2) #152 | perf(gateway): kanban run_task reads run off the owner event loop | `test_kanban_finite_admission.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_kanban.py) — scripts/check + code_health + affected tests |
| `27f3c40bf5` | t_a2028186 (+2) #161 | fix(gateway): stall-flap must never kill kanban-owned managed workers | `test_stall_flap_worker_survival.py`, `test_orphan_reaper_kanban_stall.py` | ours · cherry+ · churn 89 · walk1 8c82dfbf0dc: conflict fixed (`session_runtime_workers.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/server.py)  · walk7 02709f58c8a: conflict fixed (gateway/session_runtime_workers.py) · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `2fd6b1ad6a` | t_960da3ad (+1) #165 | fix(gateway): ManagedWorker.interrupt honours the hard-interrupt arity | `test_profile_retire_stops_turns.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: conflict fixed (`session_managed_worker.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `cd80518655` | t_7c5ed02d #179 | gateway: never hold SessionStore._lock across routing persistence I/O | `test_secondary_route_fence_scope.py`, `test_session_store_lock_discipline.py` | ours · cherry+ · churn 157 · walk1 8c82dfbf0dc: conflict fixed (`run_turn_runner.py`, `session_local_recovery.py`)  · walk7 02709f58c8a: conflict fixed (gateway/run_turn_runner.py, gateway/session.py, gateway/slash_commands_session.py) · walk7-fixup b8331bcc0ad: behaviour repair on the slash_commands_session.py resolution — upstream's adopt_compression_child owns the off-lock routing save; removed the caller's duplicate _save_entries (PR #537 round-4 F-1). telegram topic 12/12, lock discipline 12/12, compress-command 12/12, compression-failure sync 2/2 green at b8331bcc0ad · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session.py, gateway/session_lifecycle.py, gateway/session_local_recovery.py +1 more) — scripts/check + code_health + affected tests · round3 6a3e752bed2: conflict fixed (gateway/session_local_recovery.py, gateway/session_persistence.py, gateway/session_lifecycle.py) — tests/gateway/test_session_merge_review_regressions.py (4 tests) |
| `4dfc7be3ff` | t_7c5ed02d #179 | gateway: drop the +1 comment line in run_shutdown.py (FILE_LINES pin 2150) | untested | ours · cherry+ · churn 21 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `f8200937e9` | t_7c5ed02d #195 | fix(gateway): bound the warm re-claim store lock with the runtime_busy deadline | `test_session_store_lock_discipline.py` | ours · cherry+ · churn 10 · walk1 8c82dfbf0dc: conflict fixed (`session_local_recovery.py`)  · walk7 02709f58c8a: applies clean · walk7-fixup f3dc8190daf: behaviour repair on the session_local_recovery.py resolution — inline lock acquisition keeps the fork's 2 s runtime_busy deadline while upstream's MemoryLock attributes the critical section; local-route + lock-discipline family green in r4_affected_green.log (9 files, 124 tests) · walk5 8bef4ccb93: conflict fixed (gateway/session_local_recovery.py) — scripts/check + code_health + affected tests |
| `842481cfba` | t_0deb97a1 (+1) #197 | feat(gateway): memory guard — measure the whole gateway cgroup, attribute per-PID, warn then contain (#197) | `test_memory_guard.py`, `test_memory_guard_e2e.py` | ours · cherry+ · churn 73 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/configuration.md) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `95a8c80b35` | t_879893b0 (+1) #204 | fix(gateway): deliver the Stop latch to a settling managed worker handle | `test_park_stale_managed_interrupt.py` | ours · cherry+ · churn 10 · walk1 8c82dfbf0dc: conflict fixed (`run_runtime.py`)  · walk7 02709f58c8a: applies clean |
| `0fe70c9d87` | t_a37aa38f (+1) #205 | fix(health): two directives for pre-existing nmm debt surfaced by the gate base flip | untested | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`systemd_scope.py`, `methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `8890abb5b3` | t_29986836 (+1) #229 | fix(gateway): fast-path routing publishes persist off SessionStore._lock (t_29986836) (#229) | `test_active_turn_recovery.py`, `test_session_store_lock_discipline.py` | ours · cherry+ · churn 55 · walk1 8c82dfbf0dc: conflict fixed (`session_local_recovery.py`)  · walk7 02709f58c8a: conflict fixed (gateway/session.py) · walk5 8bef4ccb93: conflict fixed (gateway/session.py, gateway/session_lifecycle.py, gateway/session_local_recovery.py +2 more) — scripts/check + code_health + affected tests · round3 6a3e752bed2: conflict fixed (gateway/session_local_recovery.py, gateway/session_persistence.py, gateway/session_lifecycle.py) — tests/gateway/test_session_merge_review_regressions.py (4 tests) |
| `e2d2a50576` | t_5970daf8 (+1) #243 | fix(gateway): pre-filter must over-hold bare-form gateway command lines | `test_cgroup_cleanup.py` | ours · cherry+ · churn 10 · walk1 8c82dfbf0dc: conflict fixed (`cgroup_cleanup.py`, `test_cgroup_cleanup.py`) · walk5 8bef4ccb93: applies clean |
| `08e08e97b3` | t_aebdf250 (+1) #245 | test(gateway): memory-guard tests cannot leave a live guard unit behind | `conftest.py`, `test_memory_guard.py`, +1 more | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `244d32ac5a` | t_0c01fe9e #247 | fix(multiplex): rescan reports a profile's live adapters, not its new ones | `test_profile_rescan_adapter_count.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `52250b9378` | t_8c32070b (+1) #280 | gateway: a chat turn that dies mid-flight tells its chat instead of going silent | `test_midturn_failure_notices_chat.py` | ours · cherry+ · churn 68 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `1756d8fa00` | t_8c32070b (+1) #137027/#280 | gateway: the mid-turn failure notice asks the bot-peer rule (#137027) | `test_midturn_failure_notices_chat.py` | ours · cherry+ · churn 68 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `8afd281a91` | t_d1a7ca0c #206 | fix(fold): satisfy the folded-in main health ratchet at the fold base | untested | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`systemd_scope.py`, `methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `e74a326fad` | t_ff7cda4b (+1) #289 | refactor(gateway): move hygiene helpers to run_turn_hygiene for the run_turn FILE_LINES ratchet | untested | ours · cherry+ · churn 46 · walk1 8c82dfbf0dc: conflict fixed (`run_turn.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `8a4025e0f9` | t_ff7cda4b (+1) #289 | fix(telemetry): stamp api_server SSE frames at prepare, not after handler return | `test_perf_telemetry.py` | ours · cherry+ · churn 43 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `75a20a4518` | t_ff9c6e49 #309 | feat(gateway): one-shot visible-silence floor for live-but-silent turns | `test_display_config.py`, `test_visible_silence_notice.py` | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: conflict fixed (`run_turn.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `92d0593fc5` | t_ff9c6e49 #309 | fix(gateway): silence floor must survive the real agent-binding order (review round 1) | `test_visible_silence_notice.py` | ours · cherry+ · churn 3 |
| `8fc7326e65` | t_01d82e41 (+1) #304 | fix(matrix): scope the status-send drop to the lifecycle family (opt-in to deliver) (#304) | `test_matrix_non_conversational_status.py` | ours · cherry+ · churn 145 · walk1 8c82dfbf0dc: conflict fixed (`run_turn_runner.py`, `adapter.py`)  · walk7 02709f58c8a: conflict fixed (gateway/run_turn_runner.py) · walk4 359e9b10448: conflict fixed (website/docs/reference/environment-variables.md) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `96958e50a0` | t_8561ac10 #330 | fix(gateway): bot-relay verbs must accept the profile-routing envelope | `test_bot_relay_profile_envelope.py` | ours · cherry+ · churn 10 · walk1 8c82dfbf0dc: conflict fixed (`test_bot_relay_profile_envelope.py`) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `202737d5a6` | t_4dfe2c3b (+2) #334 | fix(gateway): watcher re-offers the stuck-Stop park; re-drive gets a full settle grace | `test_stuck_stop_park_redrive.py` | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: conflict fixed (`run_runtime.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `53e2d21512` | t_5d970881 #337 | api_server: carry the stored cwd on /api/sessions rows | `test_session_api.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `ca483b3f08` | t_6fd3748f (+2) #377 | fix(persistence): a provably-absent local receipt refuses final not_found (t_6fd3748f) | `bindings.py`, `test_bindings_contract.py`, +2 more | ours · cherry+ · churn 16 · walk1 8c82dfbf0dc: conflict fixed (`session_local_recovery.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_local_recovery.py) — scripts/check + code_health + affected tests |
| `5f1b5f24ff` | t_3ad993af (+2) #378 | fix(gateway): shutdown watchdog kills wedged phases, not progressing stops | `test_cron_drain_floor.py`, `test_gateway_shutdown.py`, +2 more | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: conflict fixed (`run_runtime.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `754bc25bc7` | t_3ad993af (+2) #378 | gateway: dedupe the lock-release rationale comment in the watchdog fire path | untested | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `bb3445f6af` | t_28a431d3 (+1) #386 | feat(workers): warm per-profile spares so a chat session starts from a ready process | `test_safe_worker_policy.py`, `test_warm_worker.py`, +1 more | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`run_runtime.py`, `session_managed_worker.py`) · walk2 6092fa72a3a: conflict fixed (tests/agent/test_safe_worker_policy.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `eb617be2d6` | t_28a431d3 (+1) #386 | fix(pool): drain a warm spare's stderr from birth; one handle per spare for life | `test_warm_worker_pool.py` | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: conflict fixed (`session_managed_worker.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `0ad723d496` | t_28a431d3 (+1) #386 | feat(pool): follow the profile set between sweeps — create warms, delist drains | `test_warm_worker_pool.py` | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/configuration.md) — scripts/check + code_health + affected tests |
| `f2b9742387` | t_28a431d3 (+1) #386 | refactor(warm): fold the prime into take; gate-compliant roots and CC target | untested | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: conflict fixed (`session_managed_worker.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `28adb4feae` | t_28a431d3 (+1) #386 | feat(pool): log the take — the warm hand-off is an operator-visible event | untested | ours · cherry+ · churn 0 |
| `3641d692d3` | t_28a431d3 (+1) #386 | feat(pool): name the silent refusals — the take gate now logs why it said no | untested | ours · cherry+ · churn 0 |
| `84592c0915` | t_28a431d3 (+1) #386 | fix(warm): wait out the retire grace — a warm-quit'd spare must not be SIGTERMed mid-flight | `test_warm_worker_pool.py` | ours · cherry+ · churn 0 |
| `18a67f6b34` | t_e3f92064 (+1) #415 | gateway: whole-index routing save skips byte-identical sessions.json mirror | `test_sessions_json_mirror_gate.py` | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/session_persistence.py) — scripts/check + code_health + affected tests |
| `a5c24e7a75` | t_7ecb3de3 (+2) #468/#473 | feat(gateway): run session sidecars in weighted scopes; reap leaked worker scopes (t_7ecb3de3) | `test_restart_safe_worker.py`, `test_session_scoped_spawn.py`, +2 more | ours · cherry+ · churn 79 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`, `session_managed_worker.py`, `__init__.py` +2 more)  · walk7 02709f58c8a: conflict fixed (hermes_cli/kanban_db_dispatch/__init__.py) — absorbed-not-kept: the sole upstream hunk to the flat `kanban_db_dispatch.py` this walk (`isinstance(kanban, dict)` narrowing) landed byte-identical in the fork's package destination `spawnability.py` · walk4 359e9b10448: conflict fixed (cron/scheduler_worker_env.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (cron/scheduler.py) — scripts/check + code_health + affected tests |
| `cd6750a8b5` | t_2cf22d06 #478 | perf(gateway): kanban.run dispatch skips the banner inventory | `test_canonical_session_inventory.py`, `test_session_kanban.py` | ours · cherry+ · churn 45 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (gateway/session_controls.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (gateway/session_kanban.py) — scripts/check + code_health + affected tests |

## (empty commits) (39 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `7b4fddc567` | t_1d138688 (+1) #135 | ci: re-trigger gate; tree unchanged, PR body gained the required ## Rollback plan (t_1d138688) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `3c4285caef` | t_bc64c1fc (+1) #159 | ci: re-gate PR #159 (body-only fix; tree identical to 908f3dd7c0) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `63d6d7c61a` | t_09402976 (+1) #160 | regate: empty commit so the rollback-plan gate re-runs on the amended PR body | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `dc8d9c3fc7` | t_8945b06e (+2) #143 | chore(ci): re-fire gate after adding ## Rollback to PR #143 body | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `f16fe7d1a2` | t_a2028186 (+2) #161 | ci: re-gate head after adding the PR ## Rollback section | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `455dc7f287` | t_2aceacfe (+2) #166 | rollback-plan: PR body now carries concrete rollback steps (gate red at 72f420dd3) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `b7fde94524` | t_7dcb7881 (+2) #163 | chore(ci): re-gate same bytes after adding the PR body Rollback section | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `9f7ae58517` | t_7c5ed02d #179 | gate: re-gate after adding the PR body ## Rollback section | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `1a6193e272` | t_c7b1f66e (+1) #194 | chore(ci): re-gate — PR body Rollback section fixed to concrete steps (gate leg rollback-plan FAIL was a real body defect, verified by anonymous check_pr_rollback replay; tree unchanged) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `0f36348e47` | t_c7b1f66e (+1) #194 | chore(ci): re-gate — PR body now carries the upstream-touched annotation for the update-pause-guard ledger path (divergence-guard leg; body edits do not move head so the poller needs this nudge; tree unchanged) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `3b05aaa222` | t_1f2a243c (+2) #190 | chore(ci): re-gate — PR body now carries the upstream-touched annotation line (divergence-guard leg; body edits do not move head so the poller needs this nudge; tree unchanged) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `f9c70b2074` | t_0f322c6f (+2) #210/#216 | chore: nudge CI after adding upstream-touched annotation | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `467c0208d2` | t_3c111494 (+2) #183/#223 | chore(gate): re-trigger gate with upstream-touched label applied | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `95575082ce` | t_70c31f1b (+2) #223/#48 | ci: re-gate after PR body gained ## Rollback + upstream-touched annotation | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `c0f8c36226` | t_70c31f1b (+2) #223/#48 | ci: re-gate reaper branch (disclosed empty nudge) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `e999498495` | t_ff797608 (+2) #155 | ci: re-gate (previous gate check step exit 1 with no retrievable log; CI-parity local repro 22/22 ok) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `1832be60b4` | t_47075c94 (+1) #224 | ci: re-gate checkci-pending branch (disclosed empty nudge, upstream-touched annotation added to PR body) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `9529cbe77d` | t_113a6e14 | MANUAL: re-gate nmm after dead suite build (t_113a6e14) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `90503b825f` | t_ff797608 (+2) #155 | chore(ci): re-trigger gate — pipeline 573 canceled by infra, head content unchanged (569 green at parent) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `d6c14b2855` | t_faaafaf3 (+2) #284 | chore(gate): empty commit to re-run the rollback-plan leg after the PR body step-list fix | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `84f63d4ae5` | t_ef55bc22 #321 | ci: re-gate (PR body now carries concrete rollback steps for the rollback-plan leg) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `359c30a49e` | t_b32bfc4d #325 | re-gate: GitHub quota false-red on pipeline 793 (core rate limit 0/5000 box-wide at run time) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `85f91f9b56` | t_defe0b51 (+1) #326 | chore(ci): re-gate — PR body Rollback section given concrete steps for the rollback-plan leg (no code change) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `16f5b0cf0d` | t_eb749f12 (+1) #329 | chore(ci): re-gate after main fold (no checks fired on 9f65cac000f) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `8837f35c50` | t_8561ac10 #330 | ci: re-gate 96958e50a0 unchanged — pipeline 812 false-red on box GitHub quota | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `cc62d7a2d2` | t_eb749f12 (+1) #329 | chore(ci): re-gate — PR body now carries concrete ## Rollback steps (rollback-plan leg was red) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `39d8cf0a01` | t_3e32c67d (+2) #473/#80 | ci: re-gate on fresh queue item (CI queue starved; empty commit, tree identical to ba1821ac41) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `e53047cdcd` | t_9d1433b7 (+2) #401 | perf(telemetry): re-gate — PR body now carries the ## Rollback plan (no content change) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `35f007d5d5` | t_8fe6583c #404 | fix(scripts/move): re-gate — PR body now carries the ## Rollback plan at h2 (no content change) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `dd4fa0f969` | t_1975c114 (+2) #408 | chore(ci): empty commit to re-trigger the fork gate after adding the ## Rollback plan section (t_1975c114) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `255667a392` | t_1975c114 (+2) #408 | chore(ci): empty commit, second gate re-trigger — heading must be exactly '## Rollback' (regex ^##\\s+Rollback\\s*$), body fixed (t_1975c114) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `9f2066d448` | t_984868ae #429 | chore: nudge Woodpecker gate (poller fires on head movement) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `c7b0e8cb40` | t_7c616cfd (+1) #437 | chore: empty commit to re-gate PR #437 after adding the upstream-touched ack (body + label) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `d0b62d305b` | t_3e32c67d (+2) #436/#473 | ci: re-gate after upstream-touched ack (tree byte-identical to 6396c935) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `81baa51eda` | t_3e32c67d (+2) #370/#473 | Empty commit: nudge Woodpecker poller to enumerate fold head 383e9a2f5b6 (poller silently missed both pushes at 01:22Z/01:47Z; no journal lines, no 403s; tree identical, zero payload effect) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `d38656f9f2` | t_8629b38a (+2) #465/#473 | Empty commit: nudge Woodpecker poller to enumerate branch head b08c8fb4d46 (repo4 watch fires zero auto-builds since 2026-12-16; house recipe per t_8629b38a receipt, zero payload effect) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `3bacf0f0ea8` | t_8629b38a | chore(ci): re-gate (woodpecker poller missed branch head 5ac6afff6af) [t_8629b38a] | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `417d3d4c8f2` | — | chore: empty commit to re-arm the Woodpecker poller (missed this branch head 19ff43a4d76; tree unchanged, gate must run on this head) | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |
| `6c860fcf29e` | — | nudge(ci): empty commit to fire the Woodpecker poller on this PR head | untested | empty — no tree change (CI re-gate nudge; its patch-id is the empty diff, so the cherry `-` mark is an artifact, not evidence) |

## (root) (37 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `25a4538466` | t_85b97f17 #35 | fix(activate): Windows activation falls back to the account store | `activation_support.py`, `test_activate_scripts.py`, +1 more | ours · cherry+ · churn 0 |
| `bb5716a636` | t_8f8033d8 (+1) #113 | fix(home): poisoned boots get one refusal, never create-profile advice (t_8f8033d8) | `test_profiles_root_home_guard.py` | ours · cherry+ · churn 40 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk7-fixup f3dc8190daf: behaviour repair on the venv_sync.py resolution — completion_retry_state includes _completion_attempts_path in its OSError/ValueError fallback, so ProfilesRootContainerError cannot escape a second time and poison the clean refusal; profiles-root + PM launch families green in r4_venv_sync_fix.log (3 files, 87 tests) · walk5 8bef4ccb93: applies clean |
| `908f3dd7c0` | t_bc64c1fc (+1) #159 | test(kanban): sweep the systemd-scope spawn tests into dispatch_baseline_env | `test_kanban_boards.py`, `test_kanban_core_functionality.py`, +2 more | ours · cherry+ · churn 24 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `eecf5c1f9a` | t_9ce6f00d #172 | tests: stop hub-path patches from freezing tools.skills_hub across tests | `conftest.py`, `test_pr_6656_regressions.py` | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `7b0da9b5ab` | t_9ce6f00d #207 | tests(conftest): fold the hub-path guard into the only pytest_runtest_protocol | `conftest.py` | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `7a00b79bd8` | t_2da7da36 (+1) #295 | chore(smoke): track tests/smoke/package-lock.json so `npm ci` works as documented | `README.md`, `package-lock.json`, +1 more | ours · cherry+ · churn 7 · walk5 8bef4ccb93: applies clean |
| `d0fee5837d` | t_208de21a (+2) #306 | feat(perf): always-on bounded Prometheus metrics via the node textfile collector (ADR-293 D7) | `test_perf_telemetry.py` | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `deda641a62` | t_326db8ba (+1) #324 | perf_metrics: stop-latch so the writer-thread test cannot leak a live writer | `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `e2dd24694e` | t_e6042319 (+2) #341 | fix(telemetry): each daemon exports its own perf textfile, proc label (t_e6042319) | `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `b7503c3e86` | t_d3ed71a9 (+1) #347 | perf: fold base64url-opaque segments out of telemetry op (t_d3ed71a9) | `test_desktop_signin_long_poll.py`, `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `9cf290f0d8` | t_af61cac4 #383 | feat(perf): name the error class on raw telemetry records (err_code) | `test_perf_telemetry.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `4d1d2a2d24` | t_e145383a (+1) #393 | feat(perf): session_id= on tui_gateway RPC perf rows (raw-log half) | `test_perf_telemetry.py` | ours · cherry+ · churn 5 · walk4 359e9b10448: conflict fixed (tui_gateway/rpc_dispatch.py) — scripts/check + code_health + affected tests |
| `7850b285c3` | t_564409b9 (+1) #396 | perf raw log: keep the ADR-293 stream in ONE file — profile routing scattered 87% of it (t_564409b9) | `test_perf_telemetry.py` | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean |
| `0635dfa357` | t_dae96861 (+1) #398 | feat(perf): extend latency histogram ladder from 30 s to 300 s | `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `f2725cdfc7` | t_fade5292 #405 | fix(telemetry): quote logfmt values on the formatter's whole scrub class (t_fade5292) | untested | ours · cherry+ · churn 0 |
| `cff9c9083f` | t_703a9069 (+2) #410 | docs(changelog): open CHANGELOG-elight.md at 1.0.1 with the read-only kanban watch fix (t_703a9069) | untested | ours · cherry+ · churn 0 |
| `f385ce1926` | t_1db2eb8c (+2) #410 | docs(changelog): add the dormant upstream release-tooling entry (t_1db2eb8c) | untested | ours · cherry+ · churn 0 |
| `b49ca15871` | t_d836b36e (+2) #410 | docs(changelog): add the Eastern-time-in-prose rule entry (t_d836b36e) | untested | ours · cherry+ · churn 0 |
| `773c8f0ea6` | t_079ec4cd (+2) #410 | docs(changelog): add the humanize doctrine rescue-fold + live land entry (t_079ec4cd) | untested | ours · cherry+ · churn 0 |
| `aaa409133e` | t_1db2eb8c (+2) #410 | docs(changelog): scope the dormant-tools claim to the six named robots (t_1db2eb8c) | untested | ours · cherry+ · churn 0 |
| `87c16cad29` | t_2a9952c2 (+2) #410 | docs(changelog): add the dirty-checkout update refusal entry (t_2a9952c2) | untested | ours · cherry+ · churn 0 |
| `dc60847ea2` | t_73e5a9ab (+2) #410 | docs(changelog): add the matrix-liveness lost-state blackout entry (t_73e5a9ab) | untested | ours · cherry+ · churn 0 |
| `0bb82c6d02` | t_8fe6583c (+2) #410 | docs(changelog): add the config_keys() package-read fix entry (t_8fe6583c) | untested | ours · cherry+ · churn 0 |
| `a315880f90` | t_8fe6583c (+2) #410 | docs(changelog): date the t_8fe6583c tail in Eastern like its sibling riders | untested | ours · cherry+ · churn 0 |
| `5cf523e33f` | t_4a216c7b (+2) #410 | docs(changelog): add the matrix sender-identity fence entry (t_4a216c7b) | untested | ours · cherry+ · churn 0 |
| `e1fd8dbdd3` | t_6dc30213 (+2) #412 | fix(telemetry): name the raw log by process identity; no raw writer for non-daemons (t_6dc30213) | untested | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean |
| `c026493379` | t_182eb2a6 (+2) #427/#473 | docs(changelog): link feature-tag entry (t_182eb2a6, PR #382) joins 1.0.1 Fixed | untested | ours · cherry+ · churn 0 |
| `ac668d309c` | t_a02fffcd (+2) #428/#473 | docs(changelog): add the differential routing-save entry (t_a02fffcd) | untested | ours · cherry+ · churn 0 |
| `978c17f09e` | t_e6386ba6 (+2) #433 | perf(cron): serve the /api/cron/jobs poll fan-out from the shared response cache | `test_cron_jobs_list_cache.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `1f62d01809` | t_e93030ef #434 | style(health): fold the gate check leg — perf-telemetry package shape + HX011 allow on the ladder head | `__init__.py`, `test_dispatch_wait.py`, +2 more | ours · cherry+ · churn 0 |
| `799c95952f` | t_3e32c67d (+2) #370/#473 | docs(perf): state first_token_wait as the container leg in the turn-leg HELP | untested | ours · cherry+ · churn 0 |
| `790d786815` | t_e3f92064 (+2) #452/#473 | docs(changelog): add sessions.json mirror-gate entry (t_e3f92064) joins 1.0.1 Fixed | untested | ours · cherry+ · churn 0 |
| `eea452e8eb` | t_ad761505 (+2) #464/#473 | docs(changelog): add the changelog-lane serialisation entry (t_ad761505) | untested | ours · cherry+ · churn 0 |
| `b08c8fb4d4` | t_10431cf3 (+2) #465/#473 | feat(gateway): name ws clients and export the ws lane wait (t_10431cf3) | `test_client_identity_hello.py`, `test_tui_gateway_ws.py`, +2 more | ours · cherry+ · churn 46  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/methods_voice.py, tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk4-fixup eb482f701593: conflict fixed (tui_gateway/connection_capabilities.py) — tests/tui_gateway/test_client_identity_hello.py · walk5 8bef4ccb93: conflict fixed (tests/tui_gateway/test_client_identity_hello.py) — scripts/check + code_health + affected tests |
| `25975c62b6` | t_02f8ad06 (+2) #476 | fix(telemetry): install() resolves the unit's process home, immune to profile routing (t_02f8ad06) | untested | ours · cherry+ · churn 0 |
| `c013cb1e0e` | t_3fe745ab (+2) #477 | fix(telemetry): writer identity from the unit's cgroup placement, not the argv token (t_3fe745ab) | `test_ws_dispatch_wait.py`, `test_dispatch_wait.py`, +2 more | ours · cherry+ · churn 0 |
| `c8c80b9b607` | — | test(harness): shut down per-test event loops so asyncio workers are reclaimed | `asyncio_thread_guard.py`, `conftest.py`, +9 more | ours · cherry+ · churn 32 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) |

## docs (37 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `1db47eeddc` | t_d284a4e9 (+1) #104 | docs(fork-patches): ledger of the 31 non-merge commits ahead of upstream | untested | ours · cherry+ · churn 0 |
| `7cb091fdb2` | t_a570069c (+2) #105 | docs: the standing upstream roll-forward process, step by step | untested | ours · cherry+ · churn 0 |
| `5c73c0d81f` | t_a570069c (+2) #105 | docs(roll-forward): date the closed production drift window; record repointed remotes | untested | ours · cherry+ · churn 0 |
| `f88d12865c` | t_704fb54c (+1) #111 | docs: date-close the roll-forward doc's RUNBOOK drift note (t_704fb54c) | untested | ours · cherry+ · churn 0 |
| `a383e03e2a` | t_b1bf1bd3 (+1) #120 | fix(review): complete test-viewer rename in spec examples, checker mirror, correctness refs | `test_reviewer_role_skills.py` | ours · cherry+ · churn 0 |
| `3e8f8c4ce1` | t_80a878f7 (+2) #131 | feat(review): fixed git-managed pipeline prompts + shared severity ladder (t_80a878f7) | `test_review_launch_log.py`, `test_pipeline_prompts.py`, +1 more | ours · cherry+ · churn 0 |
| `9ab6ffaf27` | t_1d138688 (+1) #135 | feat(pipeline): PM spec and spec-check seats with Evan-approved severity ladder (t_1d138688) | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `2f76cb3eb0` | t_c5701324 (+2) #136 | docs(ops): runbook names a dependency-complete interpreter for the gate (live-probed) | untested | ours · cherry+ · churn 0 |
| `af00069f49` | t_08d4ac5f (+2) #140 | docs(fork-sync): re-measure branch-lock semantics on a fresh probe | untested | ours · cherry+ · churn 0 |
| `7147b6d39c` | t_c8119c41 (+2) #131 | fix(review): re-set reviewer ladder to must-fix/should-fix/nit in pipeline prompts (t_c8119c41) | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `fec0fd993b` | t_c8119c41 (+1) #135 | fix(pipeline): scope reviewer-side ladder gates per t_c8119c41 revert ruling (t_1d138688 round 2) | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `883f0cc72c` | t_ab25e0fd (+2) #167 | docs(fork-patches): reconcile ledger basis for the nmm step train; record step-1 verdicts | untested | ours · cherry+ · churn 0 |
| `0baf18dc11` | t_ab25e0fd (+2) #167 | docs(fork-patches): record step-2 verdict row (PR #167) in the step-train ledger | untested | ours · cherry+ · churn 0 |
| `bc22ae920c` | t_ab25e0fd (+2) #167 | docs(fork-patches): correct step-2 row per review round 2 (PR #167) | untested | ours · cherry+ · churn 0 |
| `28dfcc5c1a` | t_0f322c6f #174 | pm-weekly-retro-cron: prompt for the PM's Monday spec-retro seat | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `efbb6b2df4` | t_dd916d85 (+1) #169 | fix(review): seat profiles = live reviewer profiles; prompts retagged (t_dd916d85) (#169) | `test_pipeline_prompts.py`, `test_reviewer_role_skills.py`, +1 more | ours · cherry+ · churn 0 |
| `d4c4bd563f` | t_0f322c6f (+2) #210/#216 | fix(spec-retro): make Monday paging mean damage; scan the root board | `test_spec_retro_collect.py` | ours · cherry+ · churn 0 |
| `d84be2dc03` | t_d368bbd5 (+2) #218/#223 | feat(pipeline): PM test-plan template + clause-only coverage gate (t_d368bbd5, replaces #164) (#218) | `test_check_spec_test_plan.py`, `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `e752be3274` | t_d339b694 (+2) #244 | fix(fork-sync): key conflict cards on the standing conflict, not the main SHA | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `8beb30ab6f` | t_97702c9c (+2) #277/#307 | fix(divergence-guard): fetch the PR base before diffing it | `test_upstream_divergence.py` | ours · cherry+ · churn 0 |
| `e5cdb7a16d` | t_6eac3308 (+2) #323 | docs(pipeline): pin verification-worktree placement to the canonical clone | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `358337550f` | t_33578d23 #340 | docs(pipeline): forbid mid-step CI-agent restarts in the deployer seat | `test_pipeline_prompts.py` | ours · cherry+ · churn 0 |
| `5a193e5bc4` | t_2e52e27b (+1) #352 | adopt rebased tree (t_2e52e27b; tree-identical to 5b07f64f5c) | `test_pipeline_prompts.py`, `test_kanban_tools_fenced_board_arg.py`, +1 more | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `cc09118065` | t_1db2eb8c (+1) #399 | docs(fork-sync): name the dormant release machinery and CI tools | untested | ours · cherry+ · churn 0 |
| `82e182b716` | t_1db2eb8c (+1) #399 | docs(fork-sync): correct release-test churn to 139 with the matching pathspec | untested | ours · cherry+ · churn 0 |
| `f13c44f6f3` | t_c5903965 #411 | docs(fork-patches): record t_c5903965 fork-sync recovery verdict row (PR #411) | untested | ours · cherry+ · churn 0 |
| `98583c2c02` | t_c5903965 #411 | docs(fork-patches): SHA-pin the recovery-row receipts per measurement basis rule | untested | ours · cherry+ · churn 0 |
| `b33cd03219` | t_7c616cfd #439 | ci: exit per-PR CI — delete .woodpecker configs, pin house-deleted, move docs to the attestation gate (t_7c616cfd) | `test_tool_gates.py`, `tool_gates.py` | ours · cherry+ · churn 6  · walk7 02709f58c8a: conflict fixed (scripts/check) · walk5 8bef4ccb93: applies clean |
| `6574125681` | t_8234ba65 (+1) #439 | docs(ci-exit): PE round-1 F2.2+F4 — tripwire sentence in the attestation paragraph; drift leg disclosed as dark until re-homed (t_8234ba65) | untested | ours · cherry+ · churn 0 |
| `e141b61cf1` | t_8234ba65 (+2) #447/#473 | feat(gates): re-home the divergence-ledger drift check into scripts/check [t_8234ba65] | `test_code_health_cli.py` | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (scripts/check, tests/scripts/test_code_health_cli.py) · walk5 8bef4ccb93: applies clean |
| `afb4a6971b` | t_309a2a60 (+2) #473 | fork-sync(t_309a2a60) round 2: adopt adjudicated project-link test; ledger verdict row | `test_kanban_project_link.py` | ours · cherry+ · churn 0 |
| `3039adf1be` | t_596e11dc (+2) #473 | docs(fork-sync t_596e11dc): verdict row for #467 — absorption-first merge of main 66239cfa36; registry turn-legs ported onto nmm static discovery; #455/#451/#450 absorbed by ancestry | untested | ours · cherry+ · churn 0 |
| `80b025ea1d` | t_3e32c67d (+1) #473 | Round 2: retarget worker-boot test seams onto gateway.systemd_scope + third PLC0415 allowance (t_3e32c67d) | `test_worker_main_entry.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`process_registry_cgroup.py`) |
| `01ce445a443` | t_63b4dbb5 | fork-sync: append t_63b4dbb5 verdict row for PR #500 (tui_gateway/command_discovery.py keep-both) | untested | ours · cherry+ · churn 0 · walk4-fixup eb482f701593: conflict fixed (tools/skills_tool.py) — tests/tui_gateway/test_command_catalog_cache.py + tests/tools/test_skills_signature_settling.py |
| `721d6b54616` | t_35134d0b | fix(deploy_gate): a recorded reviewer that acted on the card never signs (t_35134d0b) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `9ac9c241aea` | t_986c644f | docs(fork-patches): record t_986c644f fork-sync recovery verdict row (PR #498) | untested | ours · cherry+ · churn 0 |
| `a4ebf5dc736` | t_c4551171 | docs(fork-patches): recovery verdict row for main 8e60c8b5cf x nmm 03dd04f430 (t_c4551171, PR #507) | untested | ours · cherry+ · churn 0 |

## tui_gateway (33 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `3ffd4d3e4a` | t_6b58ad7b #114 | feat(rpc): one roster walk per TTL and per-method RPC latency accounting (t_6b58ad7b) | `conftest.py`, `test_session_group_controls.py`, +7 more | ours · cherry+ · churn 76 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py)  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, tests/conftest.py, tui_gateway/rpc_dispatch.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `6eeda80e38` | t_bd031f52 (+1) #124 | fix(roster): invalidate session previews where this process writes the store | `test_profile_roster_invalidation_wiring.py` | ours · cherry+ · churn 29 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `092b8dfaf0` | t_bd031f52 (+1) #124 | roster: move invalidation wiring to one dispatch choke point | `test_profile_roster_invalidation_wiring.py` | ours · cherry+ · churn 21 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `54482def4a` | t_bd031f52 (+1) #124 | fix(tui_gateway): complete the roster-preview invalidation set (t_bd031f52 round 2) | `test_profile_roster_invalidation_wiring.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `c648d6f59d` | t_fa5d1f82 #158 | perf(notifications): cache ownership decisions for a few seconds | `test_notification_ownership_cache.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: applies clean |
| `5328eb498a` | t_c137161f #175 | fix(ws): answer bare `ping` on the reader, not behind the dispatch lane | `test_tui_gateway_ws.py` | ours · cherry+ · churn 45  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/methods_voice.py, tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `800f57e3ef` | t_37db4569 (+1) #177 | fix(gateway): approval RPCs and process.kill never wait on an agent build (#177) | `test_approvals_do_not_wait_for_agent.py` | ours · cherry+ · churn 58 · walk1 8c82dfbf0dc: conflict fixed (`test_approvals_do_not_wait_for_agent.py`, `methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py) — VOID at walk2: the file was byte-identical to the cut (process.kill back on live_session) · walk3 b9c12bdeffc: conflict fixed (tui_gateway/methods_tools.py — process.kill restored to _sess_building; upstream MB->cut never touched this handler) · test_approvals_do_not_wait_for_agent.py 17/17  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/methods_prompt.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `da09d1af0d` | t_19d1fd72 (+2) #202 | ci(health): offset methods_tools.py past FILE_LINES by moving _plugin_rows to its topic module | untested | ours · cherry+ · churn 52 · walk1 8c82dfbf0dc: conflict fixed (`methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `76de2ae85e` | t_55558e4f #209 | t_55558e4f: tui_gateway nmm CI fix - split MCP helpers out of methods_tools (FILE_LINES) (#209) | untested | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`methods_tools.py`, `methods_tools_mcp_servers.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `358d4d7fdd` | t_ff797608 (+2) #155 | fix(ws): extract watchdog start/cancel helpers so handle_ws stays in CC budget | untested | ours · cherry+ · churn 20  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `e05bd4fe00` | t_4cb0b4be #230 | fix(gateway): no inline RPC waits on the agent build anymore (#230) | `test_approvals_do_not_wait_for_agent.py`, `test_ephemeral_profile_override.py` | ours · cherry+ · churn 45 · walk1 8c82dfbf0dc: conflict fixed (`test_approvals_do_not_wait_for_agent.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/server.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/methods_prompt.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `1236be88ff` | t_aa83c959 (+1) #253 | chore(tui_gateway): retire the FILE_LINES waiver on methods_tools.py | untested | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (tui_gateway/methods_tools.py)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_tools.py) — scripts/check + code_health + affected tests |
| `3900436441` | t_61cb279e (+2) #258/#270 | perf(notify): share the poller board sweep across sessions (t_61cb279e) | `test_kanban_notify_poller_board_enum_cache.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: applies clean |
| `bf02114536` | t_ff797608 (+2) #155 | fix(ws): stop the poller at grace=0 via detached-idle quiescence (review round 1) | `test_poller_detached_quiesce.py`, `test_ws_ping_idle.py` | ours · cherry+ · churn 31 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `b77f4f5964` | t_991488ec #288 | docs(tui_gateway): correct ping-blindness dump census to the measured 166/204 | untested | ours · cherry+ · churn 20  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `86127ae5f8` | t_ff7cda4b (+1) #289 | feat(telemetry): per-request perf telemetry on HTTP/WS/relay/gateway turns, knob-gated (ADR-293) | `__init__.py`, `test_perf_telemetry.py` | ours · cherry+ · churn 140 · walk1 8c82dfbf0dc: conflict fixed (`ws_transport.py`, `run_turn.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/rpc_dispatch.py, tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `0ddf6693e4` | t_2e52e27b (+1) #352 | perf(tui_gateway): stale-while-revalidate + write-side bust on projects.tree (8919 increment) | `test_api_sessions_cache.py`, `test_profiles_sessions_list_cache.py`, +2 more | ours · cherry+ · churn 46 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: conflict fixed (gateway/session_mutations.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (gateway/session_mutations.py, tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `0dd126d37b` | t_2e52e27b (+1) #352 | refactor(tui_gateway): move the pet topic to methods_session_pets for the FILE_LINES ratchet | untested | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `e47a479de8` | t_2e52e27b (+1) #352 | fix(tui_gateway): bind_profile_scope on the tree build; waive the two deliberate cache boundaries | untested | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `a1e8442c0a` | t_2e52e27b (+1) #352 | perf(tui_gateway): stale-while-revalidate + write-side bust on projects.tree (8919 increment) | `test_api_sessions_cache.py`, `test_profiles_sessions_list_cache.py`, +2 more | ours · cherry+ · churn 46 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: conflict fixed (gateway/session_mutations.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (gateway/session_mutations.py, tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `323d6c5636` | t_2e52e27b (+1) #352 | refactor(tui_gateway): move the pet topic to methods_session_pets for the FILE_LINES ratchet | untested | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `1000bbde53` | t_2e52e27b (+1) #352 | fix(tui_gateway): bind_profile_scope on the tree build; waive the two deliberate cache boundaries | untested | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `74824c312b` | t_2e52e27b (+1) #352 | fix(tui_gateway): an unopenable profile store stays the transient empty tree | `test_projects_tree_cache.py` | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `467e214cf6` | t_2e52e27b (+1) #352 | fix(tui_gateway): session.title renames bust the tree cache same-request | `test_projects_tree_cache.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `8329dcfff6` | t_2e52e27b (+1) #352 | fix(tui_gateway): background refresh stamps the pre-compute signature | `test_session_list_cache.py` | ours · cherry+ · churn 0 |
| `31c058eceb` | t_2c08f409 (+1) #363 | fix(tui_gateway): aim the archive/set_hidden tree bust at the owning profile home | `test_projects_tree_cache.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `6ce1acd19c` | t_9d1433b7 (+2) #401 | perf(tui_gateway): start the request timer at frame receive, not handler start | `test_tui_gateway_ws.py`, `test_perf_telemetry.py` | ours · cherry+ · churn 28 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/rpc_dispatch.py, tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `326e923c42` | t_9b6e840a (+1) #402 | perf(telemetry): a request id (rid) follows every request end to end (t_9b6e840a) | `test_tui_gateway_ws.py`, `test_perf_telemetry.py` | ours · cherry+ · churn 46 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/ws.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `53a34ada98` | t_984868ae #429 | perf(tui_gateway): batch subagent.roster owner resolution into one read per poll | `test_subagent_roster.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: conflict fixed (`test_subagent_roster.py`) · walk2 6092fa72a3a: conflict fixed (tests/tui_gateway/test_subagent_roster.py, tui_gateway/methods_subagents.py)  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_subagents.py) · walk7-fixup f3dc8190daf: behaviour repair on the methods_subagents.py resolution — upstream's raw status/started_at serialization retained beside the fork's batched owner resolution and profile fencing; roster families green in r4_roster_fix.log (2 files, 12 tests) |
| `2ad5d4c8bb` | t_45e40e59 (+1) #440 | perf(groups): refuse a list poll fast while the gateway boots (t_45e40e59) | `test_groups_owner_forward.py` | ours · cherry+ · churn 1 |
| `4bbdb6778e` | t_45e40e59 (+1) #440 | perf(resume): ledger every session.resume with its phase split (t_45e40e59) | `test_resume_trace.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `68aa43e96a1` | — | perf(commands.catalog): serve the built catalog from a bounded-staleness response cache | `test_command_catalog_cache.py` | ours — verify: added path exists upstream (tests/tui_gateway/test_command_catalog_cache.py) · cherry+ · churn 74 · walk1 8c82dfbf0dc: conflict fixed (`plugins.py`, `methods_tools.py`) · walk2 6092fa72a3a: conflict fixed (agent/skill_commands.py, tui_gateway/methods_tools.py) — VOID at walk2: the commands.catalog call site was byte-identical to the cut, cache=True dropped · walk3 b9c12bdeffc: conflict fixed (tui_gateway/methods_tools.py — cache=True restored at the commands.catalog request path; upstream MB->cut never touched the line) · test_command_catalog_cache.py 17/17  · walk7 02709f58c8a: applies clean |
| `d5dab0e006e` | t_7c11d475 | session.resume: cache the wire build; build outside the resume lock (t_7c11d475) | `test_history_bump_guard.py`, `test_resume_live_profile_scope.py`, +2 more | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |

## tests/hermes_cli (27 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `2719cc052f` | t_e1b48743 (#45) | Bare-completion lifecycle fixtures adapted to the gate (9 test files; test-only change) | `test_kanban_block_kinds.py`, `test_kanban_blocked_sticky.py`, +7 more | ours (test-only) · churn 7  · walk7 02709f58c8a: conflict fixed (tests/hermes_cli/test_kanban_db.py) — fork-superset: upstream `89538dc51d9` prunes a `/opt/hermes/bin/hermes` argv case that is a live seam on the fork (spawnability argv resolution); the fork's two-case pin is a superset · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_kanban_db.py) — scripts/check + code_health + affected tests |
| `cf5de6c1a4` | t_e1b48743 (#45) | Keeps test_kanban_db.py at its FILE_LINES cap (test-only change) | `test_kanban_db.py` | ours (test-only) · churn 4  · walk7 02709f58c8a: conflict fixed (tests/hermes_cli/test_kanban_db.py) — fork-superset: upstream `89538dc51d9` prunes a `/opt/hermes/bin/hermes` argv case that is a live seam on the fork (spawnability argv resolution); the fork's two-case pin is a superset · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_kanban_db.py) — scripts/check + code_health + affected tests |
| `06bbe11ffd` | t_bfaff697 (+1) #142 | test(hermes_cli): sandbox Path.home in the isolated-scope `homes` fixture | `test_isolated_scope_listing.py` | ours · cherry+ · churn 3 · walk5 8bef4ccb93: applies clean |
| `09bf7508a9` | — | test(kanban): make the two dispatcher-spawn tests env-independent | `conftest.py`, `test_kanban_db.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: conflict fixed (tests/hermes_cli/test_kanban_db.py) — fork-superset: upstream `89538dc51d9` prunes a `/opt/hermes/bin/hermes` argv case that is a live seam on the fork (spawnability argv resolution); the fork's two-case pin is a superset · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_kanban_db.py) — scripts/check + code_health + affected tests |
| `75c93500c7` | t_3e32c67d (+2) #38/#473 | test(kanban): opt full-clone fixtures out of the deliverable floor | `test_kanban_full_clone_flag.py` | ours · cherry+ · churn 0 |
| `6a50031c73` | t_09402976 #211 | tests(gateway_runtime): waive HX013 on the modelled boot-storm delay (t_09402976) | `test_gateway_runtime_ensure.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `557bc2127d` | t_5a29ad3c #234 | test(update-pause): pin updater checkout unknown in fleet-scoped pause tests (t_5a29ad3c) | `conftest.py`, `test_update_pause_service_rollback.py`, +2 more | ours · cherry+ · churn 1 |
| `4b3126dc00` | t_233c4d15 #235 | test(kanban): resolve plugin manager live in tick-hook tests | `test_kanban_dispatch_tick_hook.py` | ours · cherry+ · churn 0 |
| `260a20dbc1` | t_2ca40667 #239 | test(kanban): drop the hermes_cli module purges that orphan the plugin manager | `test_cap_double_spawn_leak.py`, `test_kanban_cli_dispatch_passthrough.py`, +2 more | ours · cherry+ · churn 3 · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_kanban_per_profile_cap.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `9ddbecf398` | t_b8d85cb2 (+1) #240 | fix(serve): regenerate the handler ledger for the provider-locks routes | `serve_handler_ledger.json` | ours · cherry+ · churn 40 · walk2 6092fa72a3a: conflict fixed (tests/hermes_cli/serve_handler_ledger.json)  · walk7 02709f58c8a: conflict fixed (tests/hermes_cli/serve_handler_ledger.json) · walk4 359e9b10448: conflict fixed (tests/hermes_cli/serve_handler_ledger.json) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/hermes_cli/serve_handler_ledger.json) — scripts/check + code_health + affected tests |
| `423e0e3b45` | t_b8d85cb2 (+1) #240 | test(sessions): simulate the absent sqlite3 CLI completely in the .recover refusal test | `test_session_recovery_lost_and_found.py` | ours · cherry+ · churn 0 |
| `0414301411` | t_b8d85cb2 (+1) #240 | test(browse): a legacy store without session_model_usage must stay browsable | `test_browse_schema_drift.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: conflict fixed (`test_browse_schema_drift.py`)  · walk7 02709f58c8a: applies clean |
| `e55470ad4c` | t_b8d85cb2 (+1) #240 | test(plugins): the declaration cache is home state the historic-compat snapshot may see | `test_plugin_historic_compat.py` | ours · cherry+ · churn 0 |
| `3c6633c927` | t_32ee7c18 (+2) #236 | test(hermes_cli): host-portable dir-stat tuples, pnpm and tmux skip gates (#236) | `test_tool_gates.py`, `tool_gates.py`, +5 more | ours · cherry+ · churn 4 · walk4 359e9b10448: conflict fixed (tests/hermes_cli/test_gateway_chat_commands_live.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `4229ce217a` | t_957e4f0b (+1) #348 | test(cli): poll the mid-handoff rescan to settled; latent KeyError 'added' (t_957e4f0b) | `test_gateway_snapshot_restore_live.py` | ours · cherry+ · churn 0 |
| `658de7a788` | t_16901f3c #349 | test(gateway): script stop-path discovery so TestGatewayStopCleanup never scans live processes | `test_gateway_service.py`, `test_gateway_stop_cleanup.py` | ours · cherry+ · churn 2 |
| `a7f564a030` | t_c93037b5 #407 | test(dashboard): RED — fan-out lane mechanics, deadline policy, gauges, refresh stats (t_c93037b5) | `test_fanout_lane.py`, `test_profile_scan_pool.py`, +2 more | ours · cherry+ · churn 0 |
| `fc7d3b8960` | t_3e32c67d (+2) #436/#473 | test(update): stub the launcher retarget in test_update_target_identity | `test_update_target_identity.py` | ours · cherry+ · churn 1 |
| `d2eee7094d` | t_3e32c67d (+2) #436/#473 | test(update): stub the launcher retarget in test_update_head_moved_gate | `test_update_head_moved_gate.py` | ours · cherry+ · churn 0 |
| `77a485a0b1` | t_3e32c67d (+2) #436/#473 | test(update): stub the launcher retarget at the remaining faked-root sites | `test_update_fleet_restart_pending.py`, `test_update_parked_branch_guard.py`, +1 more | ours · cherry+ · churn 1 · walk5 8bef4ccb93: applies clean |
| `451365d8f5` | t_3e32c67d (+2) #436/#473 | test(update): stub the launcher retarget in the set-channel CLI tests | `test_update_channel.py` | ours · cherry+ · churn 12 · walk5 8bef4ccb93: applies clean |
| `5736aba86b` | t_3e32c67d (+2) #436/#473 | test(profiles): anchor the lock-holder cwd at the repo root | `test_profile_delete_held_lock.py` | ours · cherry+ · churn 2 · walk5 8bef4ccb93: conflict fixed (tests/hermes_cli/test_profile_delete_held_lock.py) — scripts/check + code_health + affected tests |
| `a1754bae86` | t_3e32c67d (+2) #453/#473 | test(desktop): repair sign-in long-poll perf pins after rid pair + suite package split | `test_desktop_signin_long_poll.py` | ours · cherry+ · churn 0 |
| `0d4dc8c224` | t_3e32c67d (+2) #460/#473 | test(hermes_cli): shim process_identity and plugins_dispatch off Thread.start | `test_plugins.py`, `test_process_identity_supervisor.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `1290568a02` | t_3e32c67d (+2) #460/#473 | test: pay the FILE_LINES ratchet with the family's reviewed allow comments | `test_plugins.py`, `test_protocol.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean |
| `04dfc7bbcdd` | — | kanban: pin the fail-closed own-slug trade with a named test | `test_kanban_cross_board_ruling.py` | ours · cherry+ · churn 0 |
| `19ff43a4d76` | — | kanban tests: RED-first no-flag fail-closed suite; fold adaptations | `test_kanban_creator_origin.py`, `test_kanban_cross_board_ruling.py` | ours · cherry+ · churn 0 |

## tests/tui_gateway (25 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `e09b6d7e03` | t_158e849c #121 | test(tui_gateway): sandbox Path.home so the profiles.list fixture never reads the real home (t_158e849c) | `test_profiles_list_canonical_session.py` | ours · cherry+ · churn 0 |
| `a30e46b98b` | t_ff797608 (+2) #155 | test(ws): Vory bare-ping arm regression; condition-based waits in cadence test | `test_ws_ping_idle.py` | ours · cherry+ · churn 0 |
| `0c9836acde` | t_ff797608 (+2) #155 | test(ws): pin the watchdog arm condition to the heartbeat table | `test_ws_ping_idle.py` | ours · cherry+ · churn 0 |
| `6d769c0334` | t_ff797608 (+2) #155 | test(ws): HX013 allowance for the silence-window sleep in the arm-condition guard | `test_ws_ping_idle.py` | ours · cherry+ · churn 0 |
| `c1af60616c` | t_ff797608 (+2) #155 | test(ws): single-line HX013 allow directive + restore parked-marker assert | `test_poller_detached_quiesce.py` | ours · cherry+ · churn 0 |
| `74925f8ad2` | t_ff797608 (+2) #155 | test(ws): guard sleeps must span >=2 poller strides (mutation-caught blindness) | `test_poller_detached_quiesce.py` | ours · cherry+ · churn 0 |
| `d13a39650c` | t_1c262032 #268 | test(tui_gateway): make the process.kill build-lane test hermetic to cold state | `test_approvals_do_not_wait_for_agent.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`test_approvals_do_not_wait_for_agent.py`) |
| `6590c7611a` | t_5e5c073d (+2) #353/#359 | 8915 v3 round 3: assert the deferred-consume leg on channels the stat tick cannot hide | `test_session_list_cache_deltas_gate.py` | ours · cherry+ · churn 0 |
| `9ea85f236e` | t_5e5c073d (+2) #353/#359 | 8915 v3 fold adaptation: the two tests main's SWR change lands against the gate design | `test_projects_tree_cache.py`, `test_session_list_cache_deltas_gate.py` | ours · cherry+ · churn 0 |
| `0727e451ed` | t_b38f0229 #387 | test(tui_gateway): scope the inline-thread shim to the prompt seam; un-hang the wiring suite | `test_profile_roster_invalidation_wiring.py` | ours · cherry+ · churn 0 |
| `7f07485962` | t_b38f0229 #387 | test(tui_gateway): bind the prompt-seam patch to the module object the SUT imports | `test_profile_roster_invalidation_wiring.py` | ours · cherry+ · churn 0 |
| `511385ea4f` | t_17050a28 (+1) #395 | test(tui_gateway): scope the 9 inline-thread shims to the spawn seam, never threading | `test_ephemeral_profile_override.py`, `test_failed_turn_retention.py`, +7 more | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk7-fixup b8331bcc0ad: test-side repair on the inline-build shim resolution — upstream's new agent-error-surface test now installs the fork's server-namespaced _threading_shim_with_inline_builds after _turn_env; test_none_agent_turn_guard.py 5/5 green at b8331bcc0ad |
| `38796ed0e1` | t_17050a28 (+1) #395 | test(tui_gateway): convert the two post-card-thread-shim siblings too | `test_auto_continue.py`, `test_session_control.py` | ours · cherry+ · churn 2 |
| `bd16392fe1` | t_1975c114 (+2) #408 | tests/tui_gateway: de-hijack shared threading in the 8 knob-ON casualty files (t_1975c114) | `test_composite_carrier_rewind.py`, `test_free_tier_task_done.py`, +6 more | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |
| `4931b24aaf` | t_1975c114 (+2) #408 | tests/tui_gateway: de-hijack shared threading in test_tui_gateway_server.py (t_1975c114) | `test_tui_gateway_server.py` | ours · cherry+ · churn 11 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/tui_gateway/test_tui_gateway_server.py) · walk5 8bef4ccb93: applies clean |
| `1201cd1d52` | t_1975c114 (+2) #408 | tests/tui_gateway: convert the 6 latent-only shared-threading hijacks in-suite (t_1975c114) | `test_change_watcher_groups.py`, `test_desktop_session_row_git_meta.py`, +4 more | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |
| `c46e84cb82` | t_1975c114 (+2) #408 | tests/tui_gateway: FILE_LINES waiver on test_tui_gateway_server.py (t_1975c114) | `test_tui_gateway_server.py` | ours · cherry+ · churn 11 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/tui_gateway/test_tui_gateway_server.py) · walk5 8bef4ccb93: applies clean |
| `c90097b612` | t_6dc30213 (+2) #412 | test(telemetry): RED — per-daemon raw log names, no writer for non-daemons (t_6dc30213) | `test_profile_roster_invalidation_wiring.py`, `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `cbb7dc6b1f` | t_121ee3f4 (+2) #420 | test(tui_gateway): shim threading.Timer in the server namespace, never the shared module | `test_detached_loop_keepalive.py`, `test_detached_process_notify_keepalive.py`, +3 more | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/tui_gateway/test_tui_gateway_server.py) · walk5 8bef4ccb93: applies clean |
| `5826746ddf` | t_121ee3f4 (+2) #420 | test(tui_gateway): shim time.sleep/clocks in the module namespace, never the shared time module | `test_change_watcher_groups.py`, `test_compute_host_phase1.py`, +3 more | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean · walk3 b9c12bdeffc: extended — cut 86099dd301 moved the compute-host drain loop into agent.deadline.poll_until; the time shim in test_compute_host_phase1.py now also covers agent.deadline (same module-namespace discipline) · test_compute_host_phase1.py 9/9 |
| `6195d8b24e` | t_121ee3f4 (+2) #420 | test(tui_gateway): convert ws-orphan-race windows (Timer + fake clocks together) to namespace shims | `test_ws_orphan_races.py` | ours · cherry+ · churn 1 · walk5 8bef4ccb93: applies clean |
| `91d7d705c7` | t_71020944 (+1) #419 | test(tui_gateway): pin prompt.background test to the _sess_building admission seam | `test_launch_db_home_override_race.py` | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |
| `317c6ed4af` | t_45e40e59 (+1) #440 | style(tests): import shape the gate ruff wants (manual-from-import, t_45e40e59) | `test_resume_trace.py` | ours · cherry+ · churn 0 |
| `cfaa122cdd` | t_3e32c67d (+2) #436/#473 | test(tui): bind the quiesce globals the detached-idle check added to the poller | `test_bot_live_owner_delivery.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean |
| `6e0fc07bd1` | t_3e32c67d (+2) #460/#473 | test(tui_gateway): shim server_requests' threading instead of patching Event.wait | `test_protocol.py` | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |

## persistence (19 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `9e44fe81e4` | t_fa436d9a (+1) #238 | fix(persistence): dismiss cross-uid processes from the foreign-holder scan | `test_fts_holder_instance_scope.py`, `test_fts_runtime_rebuild.py`, +2 more | ours · cherry+ · churn 2  · walk7 02709f58c8a: applies clean |
| `1401ebbd87` | t_fa436d9a (+1) #238 | fix(persistence): judge the DAC holder-proof against the candidate's own uid | `test_fts_holder_instance_scope.py` | ours · cherry+ · churn 2  · walk7 02709f58c8a: applies clean |
| `6dbca48ee0` | t_2b57ec5f (+2) #283/#290 | perf(persistence): store each reasoning blob once — dedup the reasoning_content column at rest | `test_reasoning_dedup.py`, `test_reasoning_reclaim.py` | ours · cherry+ · churn 52 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/conversation/_store/messages.py) · walk4 359e9b10448: conflict fixed (website/docs/reference/cli-commands.md) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (persistence/sqlite/conversation/_store/messages.py) — scripts/check + code_health + affected tests |
| `ea25c013f0` | t_59d623e8 (+2) #285/#307 | perf(watcher): track the session projection with a trigger-maintained epoch | `maintenance.py`, `test_maintenance_contract.py`, +2 more | ours · cherry+ · churn 77 · walk1 8c82dfbf0dc: conflict fixed (`maintenance.py`, `maintenance.py`, `test_maintenance_parity.py` +2 more) · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/_schema_ddl.py)  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/_schema_ddl.py, persistence/sqlite/housekeeping/maintenance.py) · walk4 359e9b10448: conflict fixed (persistence/housekeeping/maintenance.py, persistence/sqlite/housekeeping/maintenance.py, tests/contracts/housekeeping/test_maintenance_contract.py, tui_gateway/change_watcher.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tui_gateway/change_watcher.py) — scripts/check + code_health + affected tests |
| `201c60dedd` | t_2b57ec5f (+2) #283/#290 | fix(persistence): symmetrize the reasoning-encoding guards (review round 1) | `transcript_store.py`, `test_messages.py`, +2 more | ours · cherry+ · churn 27 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/conversation/_store/messages.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (persistence/sqlite/conversation/_store/messages.py) — scripts/check + code_health + affected tests |
| `1984f08a55` | t_eb749f12 (+1) #329 | fix(sessions-search): batch lineage reads and bound the call with a stated budget | `test_web_server_session_search.py`, `test_compression_chain_projection.py` | ours · cherry+ · churn 47 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/conversation/_store/compression.py)  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/sessions.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `678e570cac` | t_5e5c073d (+2) #353/#359 | 8915 v3: per-profile deltas DB as stat gate (taps + holder ORDERING RULE + gateway read path) | `test_api_sessions_cache.py`, `test_profiles_sessions_list_cache.py`, +3 more | ours · cherry+ · churn 111 · walk1 8c82dfbf0dc: conflict fixed (`maintenance.py`) · walk2 6092fa72a3a: conflict fixed (hermes_cli/web_routers/profiles.py, persistence/sqlite/conversation/_store/compression.py, persistence/sqlite/gateway/routing.py) — VOID at walk2 for routing.py: byte-identical to the cut; record_session_peer had lost the repointed_ids pre-UPDATE read and the declare_lane_repoint(holder,…) verb, which raised TypeError against the fork's 3-arg hand_off_conversations · walk3 b9c12bdeffc: conflict fixed (persistence/sqlite/gateway/routing.py — fork verb restored; upstream MB->cut did not touch the region) · test_mutate_list_taps.py 9/9  · walk7 02709f58c8a: conflict fixed (hermes_cli/web_routers/sessions.py, persistence/sqlite/_holder.py, persistence/sqlite/conversation/_store/messages.py, persistence/sqlite/conversation/_store/worker_lifecycle.py, persistence/sqlite/housekeeping/maintenance.py, tui_gateway/methods_config.py) · walk7-fixup 626e618da0b: behaviour repair on the maintenance.py resolution — upstream's per-batch _do_batch restructure had left both prune sweeps' note_list_mutation taps AFTER _execute_write (documented no-op; PR #537 round-2 F-1); taps moved INSIDE _do_batch, upstream's batching kept; new tests/persistence_sqlite/housekeeping/test_prune_list_deltas.py (red 2/2 at 929c0e5e3c5, green at 626e618da0b) · walk4 359e9b10448: conflict fixed (hermes_cli/web_routers/profiles.py, hermes_cli/web_routers/sessions.py, persistence/sqlite/_holder.py, persistence/sqlite/housekeeping/maintenance.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (persistence/sqlite/conversation/_store/messages.py, persistence_assembly.py, tui_gateway/methods_config.py) — scripts/check + code_health + affected tests |
| `3c474540ae` | t_5e5c073d (+2) #353/#359 | 8915 v3 round 2: tap the four audited sites the first audit missed (review) | `test_mutate_list_taps.py` | ours · cherry+ · churn 29 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/conversation/_store/compression.py, persistence/sqlite/gateway/routing.py) — routing.py leg VOID at walk2 (file byte-identical to the cut) · walk3 b9c12bdeffc: restored with the record_session_peer verb · test_mutate_list_taps.py 9/9  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `080440f269` | t_e488f274 (+1) #365 | fix(persistence): a lane repoint declares the compression ancestors it rewrote | `test_handoff_local_receipt.py`, `test_mutate_list_taps.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/gateway/routing.py) — VOID at walk2: routing.py byte-identical to the cut, test_lane_repoint_declares_every_compression_ancestor red · walk3 b9c12bdeffc: declare_lane_repoint verb + repointed_ids pre-UPDATE read restored in routing.py · test_mutate_list_taps.py 9/9  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `9bfa01a46d` | t_1790d800 #368 | fix(hosted_rooms): cache profile-store schema readiness across poll cycles (t_1790d800) | `test_ready_cache.py` | ours · cherry+ · churn 2 |
| `754532820c` | t_1790d800 #368 | docs(hosted_rooms): docstring says the profile-placement write path shares the readiness cache (t_1790d800) | untested | ours · cherry+ · churn 2 |
| `65be77ea95` | t_a02fffcd #375 | fix(gateway): a full routing save writes only its difference | `test_routing_replace_delta.py` | ours — verify: added path exists upstream (`tests/persistence_sqlite/gateway/test_routing_replace_delta.py`); step walk must compare implementations · cherry+ · churn 12 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/gateway/routing.py, tests/persistence_sqlite/gateway/test_routing_replace_delta.py) — VOID at walk2 for the test file: byte-identical to the cut, all four fork whole-index pins deleted (unchanged-save, single-row-rewrite, key-deletion, fence-retire) · walk3 b9c12bdeffc: routing.py leg restored with the record_session_peer verb (see 678e570cac) · walk6 8fc1122fb11: conflict fixed (tests/persistence_sqlite/gateway/test_routing_replace_delta.py — the four fork pins and helpers `_entry`/`_stored` re-unioned verbatim beside upstream's `open_store` rewrite; the fork `_seed` renamed `_seed_index` to dodge upstream's corpus-seed of the same name; the row's standing compare-implementations directive now executed: upstream rewrote the same delta contract with its own corpus pins, the two test sets pass together) · test_routing_replace_delta.py 48/48  · walk7 02709f58c8a: applies clean |
| `b92bb99b04` | t_a02fffcd #375 | fix(gateway): judge a routing save's retirement in batches | untested | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/gateway/routing.py)  · walk7 02709f58c8a: applies clean |
| `2f6f440d41` | t_a02fffcd #375 | fix(gateway): a whole-index routing save runs as a few set statements, not one per route | untested | ours · cherry+ · churn 10 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/gateway/routing.py)  · walk7 02709f58c8a: applies clean |
| `7672969c01` | t_f527aee3 (+2) #391 | fix(deltas): gate file stops unlinking healthy DBs under contention (t_f527aee3) | `test_session_deltas.py` | ours · cherry+ · churn 0 |
| `7a3db2f57a` | t_8ac64f37 (+2) #397 | test(suite): the 35 local reds at main pass — lagging fixtures keep up with the epoch triggers, stale fakes retired | `storage_schema.py`, `test_api_server_bot_chat_title_fallback.py`, +8 more | ours · cherry+ · churn 16 · walk1 8c82dfbf0dc: conflict fixed (`test_browse_read_single_connection.py`, `test_browse_schema_drift.py`, `test_raw_schema_catch_up.py` +2 more)  · walk7 02709f58c8a: conflict fixed (tests/tui_gateway/test_tui_gateway_server.py) · walk5 8bef4ccb93: applies clean |
| `7184b31425` | t_29622336 #414 | docs(persistence): record the measured, accepted residual writer hold of a whole-index routing save | untested | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (persistence/sqlite/gateway/routing.py) — VOID at walk2: the comment block had been dropped with the THEIRS-identical file · walk3 b9c12bdeffc: comment block restored in persistence/sqlite/gateway/routing.py (untested — comment)  · walk7 02709f58c8a: applies clean |
| `bf8aa3bcf3` | t_4b7c3a01 (+2) #442 | fix(sidebar): metadata edits stop losing the revision fence to worker receipts (card t_4b7c3a01) | `mutation.py`, `test_rename_compressed_lineage_contract.py`, +6 more | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/authority/_mutation.py) · walk4 359e9b10448: conflict fixed (gateway/session_mutations.py, persistence/authority/runtime.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (gateway/session_mutations.py) — scripts/check + code_health + affected tests |

## tests/gateway (20 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `2daee1bd84` | t_a4202026 (carried on the #98 branch) | Repairs notifier/wake test fixtures broken by the deliverable gate (12 files; test-only change) | `test_busy_wake_admission.py`, `test_kanban_multiplex_served_profile_parity.py`, +10 more | ours (test-only) · churn 2  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `b846b6662f` | t_495a9f24 (+1) #151 | test(gateway): live park/un-serve contract for operator gateway stop/start (t_495a9f24) | `test_park_lifecycle_atomicity_live.py` | ours · cherry+ · churn 0 |
| `f9cb8b3907` | t_3d306600 (+2) #152 | style: ruff cleanup in new kanban thread test | `test_kanban_finite_admission.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `632379729b` | t_495a9f24 (+1) #151 | style(tests): waive the injected-fixture F811 the repo's own convention handles | `test_park_lifecycle_atomicity_live.py` | ours · cherry+ · churn 0 |
| `eb6ebfbb10` | t_0f1c4d07 (+2) #319 | test(matrix): pin the strict-mentions contract; hermetic gating tests | `test_matrix_mention.py` | ours · cherry+ · churn 0 |
| `b3d3907383` | t_af7d7b7e (+1) #339 | test(gateway): wait for the rescan verb to settle instead of assuming its diff (main red, card t_af7d7b7e) | `test_single_profile_host_serves_new_profile.py` | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: applies clean · walk5 8bef4ccb93: conflict fixed (tests/gateway/test_single_profile_host_serves_new_profile.py) — scripts/check + code_health + affected tests |
| `21256eb4a6` | t_2e52e27b (+1) #352 | test(gateway): live write-visibility E2E for projects.tree (t_2e52e27b acceptance receipt) | `test_projects_tree_write_visibility_e2e.py` | ours · cherry+ · churn 0 |
| `d222926b7d` | t_2e52e27b (+1) #352 | test(gateway): live write-visibility E2E for projects.tree (t_2e52e27b acceptance receipt) | `test_projects_tree_write_visibility_e2e.py` | ours · cherry+ · churn 0 |
| `d250ce4a74` | t_e50efda9 (+2) #372 | test(matrix): pin the never-silent floor for dropped authority messages | `test_matrix_requests_drop_marker.py` | ours · cherry+ · churn 0 |
| `baae1f69d3` | t_bbbc8b32 (+1) #376 | test(worker): stop the [mcp] launch case from silently losing its tool to a connect soft-fail (t_bbbc8b32) | `test_managed_worker_launch.py` | ours · cherry+ · churn 2  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `e7f62103e9` | t_62260c49 (+2) #374 | test(worker): re-spec the worker-vs-restart E2Es to the bounded-patience contract | `persistence_worker.py`, `rotation_persistence_worker.py`, +3 more | ours · cherry+ · churn 0 |
| `12d5e76320` | t_28a431d3 (+1) #386 | test(warm): pin the bounded half of the grace — a deaf spare still dies by signal | `test_warm_worker_pool.py` | ours · cherry+ · churn 0 |
| `f8c13c324e` | t_3e32c67d (+2) #436/#473 | test(gateway): give the compression-sync helper the persist method and budget the product actually uses | `test_compression_failure_session_sync.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/gateway/test_compression_failure_session_sync.py) |
| `2951b4e1c8` | t_4b7c3a01 (+2) #442 | test: re-pin every remaining stale-metadata conflict expectation to the new contract (card t_4b7c3a01) | `test_normal_runtime_boot.py`, `test_session_mutation_rpc.py`, +4 more | ours · cherry+ · churn 2 · walk5 8bef4ccb93: applies clean |
| `f183dc0cdb` | t_3e32c67d (+2) #436/#473 | test(kanban): accept the documented no-manifest warning and sentinel the owner probe | `kanban_owner_probe.py`, `test_kanban_tools.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean |
| `ede5ef8cda` | t_3e32c67d (+2) #436/#473 | test(gateway): baseline the persistence-interface campaign drifts, per-entry cited | `test_profiles_adopted_bot_chat.py`, `test_sibling_attach_while_profile_starting.py` | ours · cherry+ · churn 1 |
| `1516de65fb` | t_3e32c67d (+2) #436/#473 | test(update): baseline two more campaign decisions; opt the zip child into the wrapper seam | `test_session_client_env.py`, `test_update_streaming.py`, +1 more | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `c2f0d0524c` | t_3e32c67d (+2) #460/#473 | test(gateway,cron): namespace-shim the six shared Thread.start class hijacks | `test_cron_inactivity_timeout.py`, `test_script_claim_heartbeat.py`, +5 more | ours · cherry+ · churn 8 · walk1 8c82dfbf0dc: conflict fixed (`test_turn_executor_reuse.py`) · walk5 8bef4ccb93: applies clean |
| `0aa3038ac0` | t_3e32c67d (+2) #460/#473 | test(gateway): point two shims at their real namespace owners (head matrix caught both) | `test_runtime_writer_drain.py`, `test_session_plugin_rpc.py` | ours · cherry+ · churn 1 · walk5 8bef4ccb93: applies clean |
| `7e22968a9a0` | — | test(kanban): re-home the worktree-workspace shadow guard onto main's worker_argv | `kanban_owner_probe.py`, `test_kanban_worker_workspace_shadow.py`, +1 more | ours · cherry+ · churn 0 |

## tools (24 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `06d4fd164b` | t_3e32c67d (+2) #473/#80 | fix(cron): data-exempt the lifecycle guard on every block/prompt surface | `test_lifecycle_guard_data_argv.py` | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`test_lifecycle_guard_data_argv.py`) |
| `0b94c29709` | t_3d306600 (+2) #152 | perf(worker): defer process_registry import and recovery to first tool use | `test_process_recovery_first_use.py` | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: conflict fixed (`managed_worker.py`, `test_process_recovery_first_use.py`, `process_registry.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: applies clean |
| `271f16c2d9` | t_3d306600 (+2) #152 | refactor(process_registry): move first-use gate to the registration seam, back to line cap | `test_process_recovery_first_use.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: conflict fixed (`test_process_recovery_first_use.py`, `process_registry.py`) |
| `0f6c960639` | t_3d306600 (+2) #152 | fix(process_registry): a worker's first checkpoint write recovers before merging | `test_process_recovery_first_use.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: conflict fixed (`test_process_recovery_first_use.py`) |
| `729c97fea1` | t_c9ddff52 (+2) #157 | gate: check script for approved pipeline-profile skill installs | `test_pipeline_skills_approved.py` | ours · cherry+ · churn 0 |
| `8988f098f1` | t_13e098eb (+2) #162/#168 | perf(skills): bound skill-signature recompute with a cost-aware TTL cache | `test_skill_sig_cache.py`, `conftest.py`, +1 more | ours · cherry+ · churn 48 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (agent/skill_commands.py)  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (agent/skill_commands.py, tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (agent/skill_commands.py, tests/conftest.py) — scripts/check + code_health + affected tests |
| `49aa687451` | t_4bb51fc3 (+2) #176/#199 | fix(process): scope every gateway-cgroup background job and name memory-cap deaths (#176) | `resolution_allowlist.json`, `test_process_registry.py`, +1 more | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: conflict fixed (`test_process_registry_cgroup.py`, `process_registry.py`, `process_registry_cgroup.py`)  · walk7 02709f58c8a: conflict fixed (tests/fixtures/resolution_allowlist.json) |
| `1f53ca99f3` | t_b670a34c (+1) #187 | fix(tools): pipeline-skills gate reads utf-8-sig (main@4bfd6f8f7f footgun red) | untested | ours · cherry+ · churn 0 |
| `5bbbf9391e` | t_1f2a243c (+2) #190 | fix(tools): BOM-tolerant reads in check_pipeline_skills (utf-8-sig) | untested | ours · cherry+ · churn 0 |
| `5c1bbba0d8` | t_a37aa38f (+1) #205 | chore(fork-sync): re-gate nudge for the upstream-touched body annotation | untested | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: conflict fixed (`process_registry_cgroup.py`, `process_registry_run_jobs.py`) |
| `b9410a5202` | t_f96e9788 #227 | test(process-registry): make scope tests hermetic in gateway-cgroup sessions (t_f96e9788) (#227) | `test_process_registry.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: conflict fixed (`process_registry_cgroup.py`) |
| `0e512f1fa8` | t_99531309 (+1) #254 | refactor(process-registry): drop the dead _stop_systemd_unit twin from the cgroup module | `tools.json` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`tools.json`, `process_registry_cgroup.py`) |
| `6831a1f90e` | t_8afb9945 #299 | fix(registry): serve expired tool-availability verdicts while refreshing in background | `test_check_fn_stale_serving.py`, `test_tool_defs_memo_availability.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `abb6c36a0b` | t_8afb9945 #299 | fix(registry): keep the refresh drainer alive when a probe raises BaseException | `test_check_fn_stale_serving.py`, `test_tool_defs_memo_availability.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `498f902658` | t_1da3efda (+2) #351 | fix(kanban): name the dispatcher fence instead of a false "task not found" (t_1da3efda) | `test_kanban_tools_fenced_board_arg.py` | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `951ef3e6b5` | t_daf908d9 (+2) #354 | fix(kanban): a board-less miss names the board it actually searched (t_daf908d9) (#354) | `test_kanban_tools_board_none_miss_honest.py` | ours · cherry+ · churn 5 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `910b53d9d8` | t_b0f28935 (+1) #473 | Gate fix: two sanctioned PLC0415 allowances + fork-sync verdict row (t_b0f28935 payload, t_3e32c67d) | untested | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: conflict fixed (`process_registry_cgroup.py`) |
| `53d7f778bd` | t_2c2682df #474 | fix(env): scrub TERMINAL_* launch residue by prefix, not by name list | `test_managed_worker_profile_env.py` | ours · cherry+ · churn 27 · walk1 8c82dfbf0dc: conflict fixed (`test_managed_worker_profile_env.py`, `local.py`) · walk5 8bef4ccb93: conflict fixed (tests/gateway/test_managed_worker_profile_env.py) — scripts/check + code_health + affected tests |
| `3efd29a0c6f` | t_9f4d7230 | fix(process_registry): OOMPolicy=continue on worker scopes so a child OOM kill spares the live worker (t_9f4d7230) | `test_oom_policy_scope.py`, `test_systemd_scope.py` | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: conflict fixed (`test_oom_policy_scope.py`, `test_systemd_scope.py`, `process_registry.py` +1 more) |
| `403ca4b127b` | — | kanban: fail open on unresolvable notifier profile, never ambient-store death | `test_kanban_tools.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `82b79742303` | — | skill_rot_gate: split check_skill into four rule helpers for the CC gate | untested | ours · cherry+ · churn 0 |
| `8c90f4a1826` | — | kanban: resolve the tui liveness store by notifier profile, not ambient home | `test_kanban_tools.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `8e649e6532f` | — | kanban: refuse tui auto-subscribe when the chat key names no live session | `test_kanban_tools.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `e7a173d62c9` | — | skill rot gate: dangling links, orphan files, and hard size caps across the skill fleet | `test_skill_rot_gate.py` | ours · cherry+ · churn 0 |

## agent (15 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `ce5ce01274` | t_68927ab4 (#25) | Provider backpressure observed before delivery logs one WARNING, not an ERROR traceback | `test_stream_pre_delivery_log_level.py` | ours · churn 24 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `cb887d6a05` | t_3f010da1 (#43, supersedes #24) | Per-path provider locks: a persistently failing routed egress path stops being dialed fleet-wide; `providers` CLI + dashboard locks panel | `test_error_classifier_nested_status.py`, `test_provider_locks.py`, +4 more | ours · churn 181 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (agent/auxiliary_client.py, agent/error_classifier.py, agent/turn_failure_copy.py, agent/turn_recovery.py) · walk6 8fc1122fb11 note: agent/turn_recovery.py at 6092fa72a3a is THEIRS-identical BY SUPERSESSION (PE round-1 F3, recorded here): upstream moved the failure-copy table into agent/turn_failure_copy.py, and the fork entry `FailoverReason.provider_path_locked: "Provider path locked until cleared"` survives at agent/turn_failure_copy.py:653 — verified by git grep at the run-6 head. Not a deleted side.  · walk7 02709f58c8a: conflict fixed (agent/prompt_cache_lifecycle/warmer.py, web/src/i18n/en.ts, web/src/i18n/types.ts) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (agent/auxiliary_client.py, hermes_cli/web_server.py) — scripts/check + code_health + affected tests |
| `1b07a934ae` | t_0a9bee09 (#97) | `relay_catalog` catches `httpx.InvalidURL` inside the dial check instead of letting it escape | `test_provider_locks.py` | ours · churn 0 |
| `0d2c6f493f` | t_66e8cf1a (#102) | Classifier unwraps prose relay envelopes (quota refusals inside 500s) and parses wall-clock reset windows | `test_error_classifier_nested_status.py`, `test_error_classifier_observed.py`, +1 more | ours · churn 33 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (agent/error_classifier.py)  · walk7 02709f58c8a: conflict fixed (agent/retry_utils.py) · walk4 359e9b10448: applies clean |
| `2522eda041` | t_010dc2b8 #129 | feat(aux): mark the auxiliary lane User-Agent as hermes-aux/<version> (t_010dc2b8) | `test_aux_lane_user_agent.py`, `test_auxiliary_user_default_headers.py` | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (agent/auxiliary_client.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (agent/auxiliary_client.py) — scripts/check + code_health + affected tests |
| `965d89e57a` | t_010dc2b8 #129 | chore(health): FILE_LINES allow comment for the aux-lane UA marker (t_010dc2b8) | untested | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (agent/auxiliary_client.py)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (agent/auxiliary_client.py) — scripts/check + code_health + affected tests |
| `c3452ca89f` | t_495a9f24 (+1) #151 | fix(gateway): a settling managed turn no longer crashes profile stop/park/restart | `test_interrupt_compat.py`, `test_park_stale_managed_interrupt.py` | ours · cherry+ · churn 11 · walk1 8c82dfbf0dc: conflict fixed (`interrupt_compat.py`, `run_runtime.py`)  · walk7 02709f58c8a: applies clean |
| `19ed547005` | t_c7b1f66e (+1) #194 | fix(update-pause): a paused-gateway relaunch is retried until capped, never forever; steer workers to per-file test runs | `test_update_pause_giveup.py` | ours · cherry+ · churn 23 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `f7909c8f0c` | t_0f1c4d07 (+2) #319 | fix(streaming): name stream_max_lifetime at the tail supersession raise | untested | ours · cherry+ · churn 24 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `a9820e3042` | t_0f1c4d07 (+2) #319 | fix(streaming): fit the cap-kill naming inside the file-line cap | untested | ours · cherry+ · churn 24 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `06dc3ead02` | t_3e32c67d (+2) #370/#473 | feat(perf): per-leg turn-build histograms (hermes_perf_turn_leg_seconds) | `test_turn_leg_wiring.py`, `test_turn_legs.py` | ours · cherry+ · churn 119 · walk1 8c82dfbf0dc: conflict fixed (`managed_worker.py`, `run_turn_runner.py`, `session_managed_worker.py` +1 more)  · walk7 02709f58c8a: conflict fixed (gateway/run_turn_runner.py) · walk4 359e9b10448: applies clean · walk4-fixup eb482f701593: conflict fixed (turn_legs.py) — tests/unit/test_turn_leg_wiring.py + tests/unit/test_turn_legs.py · walk5 8bef4ccb93: conflict fixed (hermes_cli/plugins.py) — scripts/check + code_health + affected tests |
| `76b1ddaa66` | t_62260c49 (+2) #374 | fix(worker): wait out a bounded 90s gateway restart before OwnerUnavailable | `test_worker_rpc_restart_patience.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: conflict fixed (`runtime_session_store.py`) |
| `31bf6e0990` | t_596e11dc (+2) #473 | health(t_596e11dc): FILE_LINES allowance on agent/conversation_loop.py — merge advanced CI base to main@66239cfa36 (1972 lines); nmm lane had grown it to 1991, additive union 2010. Growth rides merged lanes, zero hand-written diff on this file; split takes its own card (precedent tui_gateway/methods_tools.py t_933652c3) | untested | ours · cherry+ · churn 18 · walk1 8c82dfbf0dc: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `19d6b3853f` | t_48cfee67 #472 | feat(picker): report benched models in model.options via a breaker disk shadow (t_48cfee67) | `test_model_breaker.py`, `test_model_options_model_breaker.py` | ours · cherry+ · churn 130 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/reference/environment-variables.md) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `04365606c3` | t_48cfee67 #472 | fix(picker): response-path hardening + seam pin for the breaker bump (t_48cfee67) | `test_model_breaker.py` | ours · cherry+ · churn 24 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |

## cron (16 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `b8916caec9` | t_3e32c67d (+2) #473/#80 | fix(cron): allowlist data-CLIs for flag-value masking; executed argv stays visible | `test_lifecycle_guard_data_argv.py` | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`test_lifecycle_guard_data_argv.py`) |
| `b3b8a46105` | t_3e32c67d (+2) #473/#80 | fix(cron): shadowing cannot defeat the data-CLI allowlist; mask only the real command | `test_lifecycle_guard_data_argv.py` | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`test_lifecycle_guard_data_argv.py`) |
| `5fa53a724a` | t_3e32c67d (+2) #473/#80 | guard: mask flag values only for one simple command with inert-env prefixes (Defect 4) | `test_lifecycle_guard_data_argv.py` | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`test_lifecycle_guard_data_argv.py`) |
| `c04a909ac7` | t_dec50558 (#90) | Never-dispatched engine-wake refusals retry in-run on a ladder; the failure is booked only after the ladder is exhausted | `test_engine_wake_retry.py` | ours · churn 40 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (cron/scheduler.py) — scripts/check + code_health + affected tests |
| `feceb02fb2` | t_2c353f83 (+1) #117 | fix(cron): never-started dispatch claims terminalize as missed, not unknown | `test_dead_owner_claim_reclaim.py`, `test_execution_ledger.py`, +1 more | ours · cherry+ · churn 38 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`, `test_never_started_claim.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: conflict fixed (cron/scheduler.py) — scripts/check + code_health + affected tests |
| `d0569c2015` | t_fded46dd (+2) #128 | fix(cron): ticker sleeps on a deadline grid with skip-ahead (t_fded46dd) | `test_cron_ticker_drift.py` | ours · cherry+ · churn 11 · walk1 8c82dfbf0dc: applies clean · walk5 8bef4ccb93: applies clean |
| `d229adcf7f` | t_fded46dd (+2) #128 | feat(cron): kind=late when dispatch lateness >= job cadence (t_fded46dd) | `test_dispatch_lateness_stamp.py` | ours · cherry+ · churn 16 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `dbec112e9d` | t_e192d8b5 (+2) #144 | fix(cron): keep in-window wedge/failure rows above the ledger row cap (t_e192d8b5) | `test_execution_ledger.py`, `test_restart_safe_worker_death_evidence.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `f219739f43` | t_3e32c67d (+2) #297/#473 | fix(dispatch): health-gate CC/CC/F811 paybacks for the CPU-load lanes | untested | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: conflict fixed (`process_registry.py`) |
| `09c8bc6c87` | t_3e32c67d (+2) #297/#473 | fix(dispatch): health-gate CC/CC/F811 paybacks for the CPU-load lanes | untested | ours · cherry+ · churn 14 · walk1 8c82dfbf0dc: conflict fixed (`process_registry.py`) |
| `b7059a1ef5` | t_3adfb2f2 (+2) #469/#473 | perf(cron): slim external-worker boot, defer plugin discovery, pace tick launches | `test_external_worker_deferred_lanes.py`, `test_launch_boot_pace.py`, +3 more | ours · cherry+ · churn 75 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`, `scheduler_external_launch.py`, `worker_bootstrap.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (cron/scheduler_worker_env.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (cron/scheduler.py) — scripts/check + code_health + affected tests |
| `b2381bd87b` | t_3adfb2f2 (+2) #469/#473 | health: waive deliberate catch-alls with reasons, de-sleep pace tests (scripts/check leg) | `test_launch_boot_pace.py` | ours · cherry+ · churn 0 |
| `390ca8172fe` | — | fix(cron): keep a timed-out title write from crashing cron session finalization | `test_cleanup_timeout.py` | ours · cherry+ · churn 42 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`)  · walk7 02709f58c8a: applies clean |
| `ddf384f7a32` | t_88504e07 | guard: data-sink masking refuses shadowed command words (t_88504e07) | `test_lifecycle_guard_data_argv.py` | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: conflict fixed (`test_lifecycle_guard_data_argv.py`) |
| `de38ded1719` | — | fix(cron): a gateway restart never books a fired run as the job's own failure | `test_cron_drain_stop_reason.py`, `test_cron_journal_terminal_exits.py`, +5 more | ours · cherry+ · churn 85 · walk1 8c82dfbf0dc: conflict fixed (`scheduler.py`, `run_runtime.py`, `session_runtime_workers.py`)  · walk7 02709f58c8a: conflict fixed (gateway/session_runtime_workers.py) |
| `fe26168ae2f` | — | fix(cron): the reconcile recovery write carries the cancelled verdict too | `test_gateway_stop_bookkeeping.py` | ours · cherry+ · churn 9 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |

## scripts (13 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `68d53d3065` | t_766f760e (#99) | Suite scratch prefers tmpfs, GC is bounded and prefix-scoped, runs end zero-residue | `conftest.py`, `test_run_tests_parallel.py`, +3 more | ours · churn 36 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (scripts/run_tests_parallel.py, tests/conftest.py, tests/scripts/test_run_tests_parallel.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `6fce83349b` | t_a00dc4b2 #112 | fix(dev): pre-commit hooks bootstrap through a profile-scoped HERMES_HOME | `test_activation_bootstrap_store_lookup.py` | ours · cherry+ · churn 1 |
| `3aa10304a4` | t_5059d17d (+1) #139 | fix(tests): route bare-pytest basetemps onto the GC'd scratch lane (t_5059d17d) | `conftest.py`, `test_suite_scratch.py`, +2 more | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `72f420ddd3` | t_2aceacfe (+2) #166 | fork-sync: honest logs and recovery on refused push, error CI state, crashed merge | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `9cc52330f4` | t_0f322c6f #174 | spec_retro_collect: deterministic weekly collector for major-or-worse spec failures | `test_spec_retro_collect.py` | ours · cherry+ · churn 0 |
| `f08213b137` | t_47075c94 (+1) #224 | fix(fork-sync): check-ci escalates a gate verdict that never arrived (t_47075c94) | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `1136495390` | t_37713c97 (+2) #246 | fix(test-infra): stop run_tests.sh forwarding TEMP/TMP on POSIX; wire the scratch operator knobs | `test_run_tests_shell.py` | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `42390c3cb5` | t_bb545bf5 (+1) #379 | chore: drop dangling references to retired GitHub workflows | `test_repo_guard_checks.py`, `_classic.py`, +4 more | ours · cherry+ · churn 29 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (scripts/check, scripts/ci/list_os_marked_tests.py, scripts/run_tests_parallel.py) · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `fac3953faf` | t_8fe6583c #404 | fix(scripts/move): config_keys() reads the config_defaults package and fails loudly on empty | `test_move_config_keys.py` | ours · cherry+ · churn 0 |
| `dde6f0f1ce` | t_3e32c67d (+2) #436/#473 | fix: clear the four ratchet/audit reds that drift left on main | `test_subprocess_env_guard.py`, `test_perf_telemetry.py`, +3 more | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: conflict fixed (`process_registry_cgroup.py`) · walk5 8bef4ccb93: conflict fixed (tests/test_tests_tree_layout.py) — scripts/check + code_health + affected tests |
| `0bcf22417d` | t_14b4e73d (+2) #454/#473 | feat(gates): Woodpecker wiring self-coverage — pins the two pipeline files scripts/check now depends on [t_14b4e73d] | `test_check_woodpecker_wiring.py`, `test_code_health_cli.py` | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (scripts/check, tests/scripts/test_code_health_cli.py) · walk5 8bef4ccb93: applies clean |
| `7b55c9d7a0` | t_7c616cfd #439 | ci(ci-exit): retire the Woodpecker wiring self-coverage leg with the files it pinned | `test_check_woodpecker_wiring.py`, `test_code_health_cli.py` | ours · cherry+ · churn 8  · walk7 02709f58c8a: conflict fixed (scripts/check, tests/scripts/test_code_health_cli.py) · walk5 8bef4ccb93: applies clean |
| `1a98b53cd5a` | — | chore(lint): record the command_discovery plugins-dir stat in the install-root baseline | untested | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: conflict fixed (`install_root_lint_baseline.json`) |

## apps (12 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `b1fb34291c` | t_99625c01 (+2) #181 | fix(client): probe liveness on stalled requests — cut the 45 s blind interval | untested | ours — verify: added path exists upstream (`apps/shared/src/gateway-liveness-policy.ts`、`apps/shared/src/json-rpc-channel-stall-probe.test.ts`); step walk must compare implementations · cherry+ · churn 30 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean; verify stands — the cited upstream twin paths are still absent at cut `d287c94a96` (measured), directive carries to the later cut that lands them · walk4 359e9b10448: conflict fixed (apps/shared/src/gateway-liveness-policy.ts, apps/shared/src/json-rpc-channel-stall-probe.test.ts, apps/shared/src/json-rpc-channel.ts, apps/shared/src/json-rpc-gateway.ts) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `4b54d43164` | t_99625c01 (+2) #181 | fix(shared): drop a barrel export whose member is not in this base | untested | ours · cherry+ · churn 11  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `c8c470a155` | t_99625c01 (+2) #181 | test(client): wiring receipt for the stall-probe client option and silenceMs | untested | ours · cherry+ · churn 1 · walk4 359e9b10448: conflict fixed (apps/desktop/src/lib/json-rpc-gateway-heartbeat.test.ts) — scripts/check + code_health + affected tests |
| `6849392f5b` | t_7ce0979c (+1) #350 | fix(desktop): a standing bot-relay refusal says so, instead of posing as an older backend | untested | ours · cherry+ · churn 12 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `a76167af23` | t_84047767 #361 | test(desktop): relay-budget mirror opens the config_defaults package, not the deleted .py (t_84047767) | untested | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: conflict fixed (`relay-deliver-budget.test.ts`) |
| `02c076afb4` | t_703a9069 (+1) #394 | Desktop: watched kanban-worker chats open read-only instead of re-dialling the refused live resume (4132 family) | untested | ours · cherry+ · churn 250 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts, apps/desktop/src/store/read-only-transcript.test.ts) · walk4 359e9b10448: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts, apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.ts) — scripts/check + code_health + affected tests |
| `8a2df9f9f0` | t_703a9069 (+1) #394 | PR #394 round 2 (t_703a9069 review): restore uv.lock to main; truthful read-only copy | untested | ours · cherry+ · churn 186 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts, apps/desktop/src/store/read-only-transcript.test.ts) · walk4 359e9b10448: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.test.ts, apps/desktop/src/app/contrib/hooks/use-session-tile-delegate.ts) — scripts/check + code_health + affected tests |
| `3b8babe31e` | t_12606bb9 (+1) #406 | docs(desktop): key the 4132 docblock on persisted provenance, not run liveness | untested | ours · cherry+ · churn 1 |
| `a6902cd805` | t_12606bb9 (+1) #406 | docs(desktop): key the 4132 predicate docblock on persisted provenance too | untested | ours · cherry+ · churn 1 |
| `affdd47d94` | t_b7739a48 #444 | feat(sessions): fan out per-session tombstone events; clients drop rows on the push, not the poll (t_b7739a48) | `test_session_delta_events.py`, `test_change_watcher_session_events.py` | ours · cherry+ · churn 130 · walk1 8c82dfbf0dc: conflict fixed (`change_watcher.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (tui_gateway/change_watcher.py, tui_gateway/contracts/events.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (persistence_assembly.py, tui_gateway/change_watcher.py) — scripts/check + code_health + affected tests |
| `4a244fa3800` | t_0c72253a | perf(tui_gateway): projects.tree serves stale on a gate-move miss (t_0c72253a) | `test_projects_tree_cache.py` | ours · cherry+ · churn 110 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tui_gateway/methods_config.py) |
| `a3699afb167` | — | session.create: the legacy dial carries a create identity across retries | `test_tui_gateway_server_create_idempotency.py` | ours · cherry+ · churn 10  · walk7 02709f58c8a: conflict fixed (apps/desktop/src/app/session/hooks/use-session-actions/session-create-request.ts) |

## plugins (11 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `3fc9188852` | PR #32 (review card t_9dddfd95) | Outbound bare `@handle` text is resolved to real MSC3952 `m.mentions` entries and pills (the adapter morphs what it sends) | `test_bare_mention.py` | ours · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `5858881ebb` | t_ead14519 (+1) #126 | feat(matrix): requests-room deafness gate (t_ead14519) | `test_matrix_requests_room_deafness.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `daf75af0e1` | t_01ff1d9a #132 | feat(matrix): drop alphanumeric-free inbound in 1:1 agent rooms | `test_matrix_agent_echo_guard.py`, `test_matrix_requests_room_deafness.py` | ours · cherry+ · churn 28 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean · walk5 8bef4ccb93: conflict fixed (gateway/platforms/_shared.py) — scripts/check + code_health + affected tests |
| `e3b74d7988` | t_0cec58f9 #213 | perf(memory): cache provider-dir verdicts on the module signature | `test_dir_verdict_cache.py` | ours · cherry+ · churn 7 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `946b982013` | — | matrix: wake only on real mentions; @room is the sole broadcast | untested | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `68730b474c` | t_2f2f190c #320 | feat(matrix): honour a human's 👍 — approval alias + opt-in reaction→message routing | `test_matrix_reaction_triggers.py` | ours · cherry+ · churn 25 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `cf6d99ad6e` | t_5c67e78f (+1) #344 | Fix dead Matrix bare-mention resolver: call the real mautrix API | `test_bare_mention.py`, `test_matrix_client_surface.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `3e058429c7` | t_05dbe1d3 #357 | fix(matrix): hear the authority in script-rooted REQUESTS threads (t_05dbe1d3) | `test_matrix_requests_room_deafness.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `4315e82e16` | t_e50efda9 (+2) #372 | fix(matrix): stamp a warning reaction on dropped authority messages | untested | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `560fdb28f4` | t_ed217eb1 #435 | fix(matrix): hear the owner's reply-in-thread without @mention | `test_matrix_thread_owner_bypass.py` | ours · cherry+ · churn 22 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |
| `1d1747b253f` | t_065746af | fix(matrix): learn own top-level roots from the sync echo, all rooms (t_065746af) | `test_matrix_own_root_learning.py`, `test_matrix_requests_room_deafness.py` | ours · cherry+ · churn 24 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean |

## deploy (8 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `b4029b5cf3` | t_e75dadef (PR #50) | Recovers the test-Hermes (:10119) deploy tooling onto main: `deploy/deploy-test.sh`, `deploy/qa_gateway.py`, RUNBOOK | `test_runbook_script_executability.py` | ours · churn 0 |
| `8a3c01a674` | t_e75dadef (PR #50) | deploy-test.sh: fork remote is `origin` in the canonical clone; self-heal copy made unconditional | untested | ours · churn 0 |
| `c01b113cb2` | t_b9d3c3f4 (PR #50) | deploy-test.sh deploys a tag, not only a branch (`REF=`); SOAK.json + soak probe | untested | ours · churn 0 |
| `8a8014b444` | t_704fb54c (+1) #111 | docs(deploy): point the RUNBOOK at the canonical clone's real path (t_704fb54c) | untested | ours · cherry+ · churn 0 |
| `ed0af7cdc4` | t_704fb54c (+1) #111 | fix(deploy): repoint deploy-test.sh's CANON_DIR default and the unit Description | untested | ours · cherry+ · churn 0 |
| `dd9d8054bd` | t_08d4ac5f (+2) #140 | feat(fork-sync): three-branch upstream merge automation (t_08d4ac5f) | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `9731530de7` | t_8945b06e (+2) #143 | fork-sync: one card per break for conflict, CI, and deploy failures | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `14a5093fe9` | t_e921904e (+1) #149 | fix(deploy): resident test-deploy scripts move to ~/.hermes/bin (t_e921904e) | untested | ours · cherry+ · churn 0 |

## tests/tools (8 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `7c1ebf2753` | t_d1a7ca0c #206 | test(tools): import ptyprocess in conftest so shutil.which patches can't poison it | `conftest.py` | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `bb7995a117` | t_1d91de9b (+2) #267/#270 | test(process_registry): split monolith into tests/tools/test_process_registry/ package | `test_process_registry.py`, `__init__.py`, +13 more | ours · cherry+ · churn 4 · walk1 8c82dfbf0dc: conflict fixed (`_helpers.py`, `conftest.py`, `test_checkpoint.py` +7 more) |
| `a25d2ee298` | t_d1a7ca0c #206 | chore(tests): drop .orig patch backups accidentally committed by fold merge 31c0f9dc6e | `test_redaction_hooks.py.orig`, `test_systemd_scope.py.orig` | ours · cherry+ · churn 0 |
| `cb5f7cb339` | t_8afb9945 #299 | test(registry): await the drainer in the two remaining probe-count oracles | `test_tool_defs_memo_availability.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |
| `d6d1e759ce` | t_371a504d (+2) #310 | test(process_registry): re-land the _startup_fast.project_root_str pin into the split-package conftest | `conftest.py` | ours · cherry+ · churn 0 · walk1 8c82dfbf0dc: conflict fixed (`conftest.py`) |
| `154c7ad5bc` | t_3e32c67d (+2) #436/#473 | test(kanban): declare the deliverable sentinel on the remaining fixture boards | `test_session_kanban.py`, `test_kanban_complete_parents_tool.py`, +6 more | ours · cherry+ · churn 6 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `0f92c6f3bb` | t_3e32c67d (+2) #436/#473 | test(approval): warm the scanner before the linear-time pin | `test_approval_windows.py` | ours · cherry+ · churn 1 · walk2 6092fa72a3a: VOID — the file was resolved byte-identical to the cut, the whole warm-scanner + 8 s pin deleted · walk6 8fc1122fb11: conflict fixed (tests/approval/test_approval_windows.py — warm + `perf_counter < 8` pin restored verbatim as `test_repeated_launcher_words_warm_scan_under_the_eight_second_pin` beside upstream's `assert_linear` growth-rate rewrite of the same test; both intents coexist) · test_approval_windows.py 230/230 |
| `afb7817a04` | t_309a2a60 (+2) #473 | test(fork-sync t_309a2a60): complete the pr->systemd_scope seam retarget | `test_cpu_weight_scope.py` | ours · cherry+ · churn 0 |

## .upstream (9 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `6fb5fac528` | t_d1ee6fe9 #250 | fix(ci): gate must judge nmm-targeted PRs against nmm, not main (t_d1ee6fe9) | `test_ci_gate_target.py` | ours · cherry+ · churn 0 |
| `56a144f9ed` | t_3ed53b2b (+2) #255 | chore(upstream): ledger row for the attach-backoff divergence marker | untested | ours · cherry+ · churn 0 |
| `9c2811e526` | t_08f15124 (+2) #259 | chore(upstream): ledger entries for the pr_hold handler and its suite (t_08f15124) | untested | ours · cherry+ · churn 0 |
| `23fa24442a` | t_9dbdf1af (+2) #313 | chore(upstream): ledger entries for the t_9dbdf1af divergence markers | untested | ours · cherry+ · churn 0 |
| `258fbf5d3c` | t_a4978d29 #318 | deploy_gate: refuse merge when origin/main moved past the reviewed base (t_a4978d29) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |
| `efdd7d6588` | t_61a77c18 #328 | fix(state-db): read-only holders escalate to the WAL read pool under contention (t_61a77c18) | `test_readonly_holder_read_pool.py` | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (persistence/sqlite/_holder.py) · walk7-fixup b8331bcc0ad: behaviour repair on the _holder.py resolution — snapshot-only reads stay unpooled on read-only holders so timeline retries see rewrites, while ordinary reads retain contention escalation; test_session_timeline.py 14/14 and test_readonly_holder_read_pool.py 6/6 green at b8331bcc0ad; _STABLE_READS=1 mutant red (no-hole test) · walk4 359e9b10448: conflict fixed (persistence/sqlite/_holder.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: applies clean |
| `8e884732ac` | t_5fb601f5 (+2) #346/#356 | divergence: ledger entry for worker_argv.py marker + exit-codes docstring truth (review round 1) | untested | ours · cherry+ · churn 0 |
| `5ac6afff6af` | — | check: ledger the dropped ty guard registration decision | untested | ours · cherry+ · churn 6  · walk7 02709f58c8a: conflict fixed (scripts/check) |
| `991e62b0f1b` | t_35134d0b | fix(deploy_gate): sign verdicts with the card's actual reviewer (t_35134d0b) | `test_deploy_pipeline_gates.py` | ours · cherry+ · churn 0 |

## website (7 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `ec25880d61` | t_7370d17a (#77) | An inbound `@room` (`m.mentions.uses`) counts as a mention of this bot; `room_mention_wake` knob, default on | `test_matrix_mention.py` | ours · churn 29 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/reference/environment-variables.md) — scripts/check + code_health + affected tests |
| `35859f1db1` | t_69607cbc (+2) #101 | docs(plugins): repoint hook-site table at the kanban_db_dispatch package (t_69607cbc) | untested | ours · cherry+ · churn 26 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `294793cf23` | t_1522bc69 (+1) #156 | docs(skills): regenerate catalogs for the four review skills | untested | ours · cherry+ · churn 6 · walk4 359e9b10448: applies clean |
| `979e35f564` | t_af0e689d (+1) #171 | feat(skills): add smoke-test-authoring optional skill with lint gate | `test_smoke_test_authoring_skill.py` | ours · cherry+ · churn 6 · walk4 359e9b10448: applies clean |
| `6890be7c58` | t_9adfb7c7 #257 | docs(skills): regenerate the four review pages and guard retired tags in the mirrors | `test_reviewer_seat_tags.py` | ours · cherry+ · churn 0 |
| `87ac74a39c` | t_ff9c6e49 #309 | docs(gateway): document the visible-silence floor knob; wiring-pin test for the status lane | `test_visible_silence_notice.py` | ours · cherry+ · churn 49 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/configuration.md) — scripts/check + code_health + affected tests |
| `d65e18a47f` | t_28a431d3 (+1) #386 | test(warm): pin the warm take to the cold worker's exact frame grammar | `test_warm_worker.py` | ours · cherry+ · churn 41 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: conflict fixed (website/docs/user-guide/configuration.md) — scripts/check + code_health + affected tests |

## .woodpecker (6 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `40b8ed882e` | t_4b01347d (#46) | The fork is gated on the house Woodpecker server (llmbox): `uv sync --frozen` + `scripts/check` on every PR | untested | ours · churn 0 |
| `415c3eef04` | t_08d4ac5f (+2) #140 | ci(fork-sync): run the full suite on nr-merged-main, not the fast gate (t_08d4ac5f) | untested | ours · cherry+ · churn 0 |
| `654555ba4e` | t_08d4ac5f (+2) #140 | refactor(fork-sync): name the merge branch nmm, per card t_08d4ac5f | `test_fork_sync_merge.py` | ours · cherry+ · churn 0 |
| `f6389f734b` | t_f583e573 #182 | fix(ci): rollback-plan step gets a GitHub token via from_secret | untested | ours · cherry+ · churn 0 |
| `2f72632955` | t_bdc2902e #275 | nmm-suite: install pnpm (pm/lock pin) and tmux so the host-gated tests run | untested | ours · cherry+ · churn 0 |
| `7d619ddd3d` | t_3e32c67d (+2) #436/#473 | ci(nmm-suite): install the real deps the suite needs — acp extra, jq, uv | untested | ours · cherry+ · churn 0 |

## tests/persistence_sqlite (5 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `ba64d6c372` | t_61a77c18 #328 | test(state-db): make the bounded-pool stagger event-driven, kill HX013 (t_61a77c18) | `test_readonly_holder_read_pool.py` | ours · cherry+ · churn 0 |
| `e7def48b5d` | t_1790d800 #368 | test(hosted_rooms): build the replacement file before replacing so the inode-change premise holds on ext4 (t_1790d800) | `test_ready_cache.py` | ours · cherry+ · churn 0 |
| `049d609252` | t_a02fffcd #375 | test(gateway): the card's mixed-delta case and a 10k whole-index wall bound | `test_routing_replace_diff.py`, `test_routing_replace_scale.py` | ours · cherry+ · churn 0 |
| `ef03ef5c48` | t_a02fffcd #375 | test(gateway): the untouched set in the mixed-delta case is 198 rows, not 197 | `test_routing_replace_diff.py` | ours · cherry+ · churn 0 |
| `9be7b9e792` | t_f527aee3 (+2) #391 | test(deltas): pin gate-availability law at observe time (t_f527aee3 do-3) | `test_session_deltas.py` | ours · cherry+ · churn 0 |

## optional-skills (4 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `5a8011a27b` | t_25a0538e (+2) #85 | feat(review): wire reviewer roles — skills, mapping, canonical format, gates (t_25a0538e) (#85) | `test_reviewer_role_skills.py` | ours · cherry+ · churn 0 |
| `05af5c73a4` | t_b1bf1bd3 (+1) #120 | fix(review): rename Test reviewer seat profile test -> test-viewer | `test_reviewer_role_skills.py` | ours · cherry+ · churn 0 |
| `4dfa0a98f6` | t_af0e689d (+2) #171 | docs(smoke-test-authoring): correct staging, Direwolf, and checker claims against cards t_af0e689d/t_02b117ba | untested | ours · cherry+ · churn 0 |
| `6c64f3e327` | t_a2990ee2 (+2) #208 | feat(review-skills): retag skill bodies, comment-format spec, checker examples to live seat profiles (t_a2990ee2) | `test_reviewer_role_skills.py`, `test_reviewer_seat_tags.py` | ours · cherry+ · churn 0 |

## pm (4 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `265aad5813` | t_3983ca1a (+1) #130/#150 | Cache native plugin manifest reads in the process | `test_plugin_declarations.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `a225a13fb6` | t_3983ca1a (+1) #130/#150 | Cache plugin declarations across processes | `test_declaration_cache.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `24fdccc3b7` | t_3983ca1a (+1) #130/#150 | Watch only the declaration's own inputs, not the whole tree | `test_declaration_cache.py` | ours · cherry+ · churn 0 |
| `c447e903d2` | t_3d536715 (+1) #130/#150 | Carry the parsed uv.lock closure across processes (#t_3d536715) | `test_declaration_cache.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |

## tests/smoke (4 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `4f27ac748c` | t_2a74b08b #228 | test: scripted browser smoke track for staging deploys (no LLM) | `.gitignore`, `README.md`, +7 more | ours · cherry+ · churn 0 |
| `4ad8b1702c` | t_2a74b08b #228 | smoke: gate deploys and runs on port ownership, not HTTP 200 | `README.md`, `port-owner-gate.sh`, +1 more | ours · cherry+ · churn 0 |
| `5c173af8e8` | t_8009d760 (+2) #287 | test(smoke): land VM-side deploy + smoke runner entry points in tests/smoke/vm-scripts | `README.md`, `deploy-staging.sh`, +2 more | ours · cherry+ · churn 0 |
| `c26374f9dd` | t_8009d760 (+2) #287 | fix(smoke): make vm-script entry points executable; correct fresh-VM npm step | `README.md`, `deploy-staging.sh`, +1 more | ours · cherry+ · churn 0 |

## tests/unit (4 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `95c985320a` | t_ff7cda4b (+1) #289 | test(telemetry): exempt the SSE spread sleep from HX013 (the delay is the behaviour under test) | `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `a27969bae9` | t_fade5292 #405 | test(telemetry): RED — one control char in a value mis-tokenizes the logfmt line (t_fade5292) | `test_perf_telemetry.py` | ours · cherry+ · churn 0 |
| `437fbf23e2` | t_8583819f (+1) #475 | test(perf): pin first_token_wait to one booking per managed turn (t_8583819f) | `test_first_token_wait_latch_exclusivity.py` | ours · cherry+ · churn 0 |
| `ceaddbec5c` | t_02f8ad06 (+2) #476 | test(telemetry): RED — default install() must pin the daemon home, not the first-emitting profile (t_02f8ad06) | `test_roundtrip_records.py` | ours · cherry+ · churn 0 |

## locales (3 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `21a20eb297` | t_4cfd1800 (+1) #107 | fix(locales): carry the restart-cancelled notice into the 16 shipped locales | untested | ours · cherry+ · churn 27 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `c873ee5219` | t_4cfd1800 (+1) #110 | fix(matrix): an approval card's receipt is not its delivery — probe once, fall back loudly | `test_matrix_approval_delivery_probe.py` | ours · cherry+ · churn 50 · walk1 8c82dfbf0dc: conflict fixed (`adapter.py`)  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `9c9ac5cf85` | t_0b7dcbe7 (+2) #373 | Classify owner-wire-loss deaths as owner_unavailable, stop blaming the disk | `test_turn_completion_explainer.py`, `test_neutral_helpers.py` | ours · cherry+ · churn 35 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |

## tests/_fixtures (3 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `aebb27d6d8` | t_85b97f17 (+2) #33 | test(hermetic): blank systemd unit-membership vars in the shared fixture | `env_filter.py`, `conftest.py` | ours · cherry+ · churn 28 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: conflict fixed (tests/conftest.py) · walk4 359e9b10448: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (tests/conftest.py) — scripts/check + code_health + affected tests |
| `0981c150e6` | t_85b97f17 (+2) #33 | test(hermes): correct the failure count in the systemd-scrub rationale | `env_filter.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |
| `67fc219f52` | t_787881bd (+1) #118 | test(env-filter): scrub MATRIX_HOME_ROOM and the remaining channel-shaped vars | `env_filter.py` | ours · cherry+ · churn 5  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean |

## tests/fixtures (4 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `4d3d3da228` | t_19d1fd72 (+2) #202 | fix(fixtures): retarget main's resolution-allowlist rows onto nmm's package layout | `resolution_allowlist.json` | ours · cherry+ · churn 11  · walk7 02709f58c8a: conflict fixed (tests/fixtures/resolution_allowlist.json) |
| `3fdd7b6c09` | t_19d1fd72 (+2) #203/#216 | test(resolution): allowlist memory_guard site; retarget rows for #207 module moves | `resolution_allowlist.json` | ours · cherry+ · churn 11  · walk7 02709f58c8a: conflict fixed (tests/fixtures/resolution_allowlist.json) |
| `96153bc1ea` | t_296f381d (+2) #220/#223 | test(resolution): split allowlist fixture per-package to end fork-sync conflict class | `resolution_allowlist.json`, `agent.json`, +10 more | ours · cherry+ · churn 13 · walk1 8c82dfbf0dc: conflict fixed (`agent.json`, `gateway.json`, `tools.json`)  · walk7 02709f58c8a: conflict fixed (tests/fixtures/resolution_allowlist.json, tests/fixtures/resolution_allowlist/hermes_cli.json) · walk5 8bef4ccb93: conflict fixed (tests/test_managed_runtime_resolution.py) — scripts/check + code_health + affected tests |
| `6d1b0868708` | — | test(harness): skip the executor drain when the owner's loop thread is dead | `gateway_owner.py`, `test_gateway_owner_teardown.py` | ours · cherry+ · churn 0 |

## modeld (2 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `6091aa0e5b` | t_2e2779ad (+2) #212/#223 | feat(modeld): warm-RAM model-list daemon with ETag/304 loopback face | `__init__.py`, `conftest.py`, +4 more | ours · cherry+ · churn 19 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean · walk4 359e9b10448: applies clean · walk5 8bef4ccb93: applies clean |
| `1d6ff2a2fc` | t_2e2779ad (+2) #212/#223 | modeld: echo the upstream-issued ETag on polls; harden read face | `conftest.py`, `test_adapters.py`, +1 more | ours · cherry+ · churn 0 |

## tests/agent (2 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `52b59185f4` | t_0f1c4d07 (+2) #319 | test(streaming): keep the stale floor clear of connection establishment | `test_stream_max_lifetime.py` | ours · cherry+ · churn 0 |
| `cfd8960543` | t_3e32c67d (+2) #436/#473 | test(kanban): declare the gate sentinel on fixture cards that complete | `test_workspace_release.py`, `test_kanban_notifier.py`, +1 more | ours · cherry+ · churn 8 |

## tests/cron (2 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `6f67824ab0` | t_787881bd (+1) #118 | test(cron): restore module bindings after importlib.reload pollution | `module_state.py`, `test_blueprint_catalog.py`, +9 more | ours · cherry+ · churn 3  · walk7 02709f58c8a: conflict fixed (tests/cron/test_blueprint_catalog.py, tests/cron/test_cron_empty_payload.py, tests/cron/test_cron_explicit_empty_toolsets.py, tests/cron/test_cron_no_agent.py, tests/cron/test_cronjob_gateway_liveness.py, tests/cron/test_jobs_shrink_merge.py, +2 more) — fork-superset: upstream #163766 `2edc96f9198` deletes the per-file `import hermes_constants` + reload that the fork's `snapshot_for_restore` finalizer in the same fixture requires; reload+snapshot is the fork's pooled-worker isolation contract and the merged conftest also carries upstream's monkeypatch — both intents live · walk5 8bef4ccb93: applies clean |
| `f3e1bb9bd7` | t_787881bd (+1) #118 | test(cron): fixture card carries the deliverable: none sentinel | `test_cron_kanban_env_isolation.py` | ours · cherry+ · churn 1 · walk1 8c82dfbf0dc: applies clean |

## tests/pm (2 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `47a9d22431` | t_3d536715 (+1) #130/#150 | Keep the advisory declaration cache out of the probe read-only guard (#t_3d536715) | `test_worker.py` | ours · cherry+ · churn 1 |
| `e906db3606` | t_3e32c67d (+2) #436/#473 | test: baseline the last three run-1 classes, per-entry cited; declare tests/unit | `test_environment_build.py`, `test_worker.py`, +1 more | ours · cherry+ · churn 2 · walk5 8bef4ccb93: conflict fixed (tests/test_tests_tree_layout.py) — scripts/check + code_health + affected tests |

## .github (1 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `aced339453` | t_18f5c559 (+2) #345/#362 | drop GitHub Actions; teach the divergence ledger house-deleted; KEEP-DELETED docs | `_gha_expr.py`, `desktop_release_roles.py`, +42 more | ours · cherry+ · churn 176 · walk1 8c82dfbf0dc: applies clean · walk2 6092fa72a3a: conflict fixed (tests/ci/test_stable_release_graph.py)  · walk7 02709f58c8a: conflict fixed (.github/actions/detect-changes/action.yml, .github/actions/setup-pm/README.md, .github/actions/setup-pm/action.yml, .github/actions/setup-pm/prune/action.yml, .github/actions/setup-pm/prune/index.mjs, .github/workflows/README.md, +14 more) · walk4 359e9b10448: conflict fixed (.github/workflows/README.md, .github/workflows/e2e-desktop-core.yml, .github/workflows/repo-guards.yml, tests/ci/test_channel_build_publication.py, tests/ci/test_stable_release_graph.py) — scripts/check + code_health + affected tests · walk5 8bef4ccb93: conflict fixed (.github/actions/desktop-build-cache/action.yml, .github/actions/detect-changes/action.yml, .github/actions/setup-pm/README.md +33 more) — scripts/check + code_health + affected tests |

## tests/acp_adapter (1 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `0f028d546d` | t_0f1c4d07 (+2) #319 | test(persistence): align the two reasoning-field consumers with dedup-at-rest (PR #283) | `test_session.py`, `test_reasoning_persistence_redaction.py` | ours · cherry+ · churn 2 · walk1 8c82dfbf0dc: applies clean |

## tests/contracts (1 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `01a6458702` | t_eb749f12 (+1) #329 | test(contracts): reference backend parity for the new batch verbs | `lineage.py`, `sessions.py` | ours · cherry+ · churn 3 · walk1 8c82dfbf0dc: applies clean  · walk7 02709f58c8a: applies clean |

## tests/scripts (1 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `c99d525319` | t_ef154d93 (+1) #256 | test(retro): pin the root-db dedup branch with a symlinked-board regression | `test_spec_retro_collect.py` | ours · cherry+ · churn 0 |

## tests/skills (1 rows)

| commit | card | what it changes | proof test | verdict |
| --- | --- | --- | --- | --- |
| `f843d2b61a` | t_19d1fd72 (+2) #203/#216 | test(skills): repair reviewer-role suite drift on main (t_19d1fd72) | `test_reviewer_role_skills.py` | ours · cherry+ · churn 0 |

## Step-train merge verdicts (train cut 2026-12-17; step 1/9 card t_42bcc3a6)

Vocabulary per card: `applies clean <merge-sha>` — the cut touched the row's
files and git's automerge carried both sides; `conflict fixed <merge-sha>
<files>` — the row's files were in the manual-resolution set; `upstream has it
<their-sha>` — the row is deleted, upstream carries the patch. The test for
every row on this walk is the same: `scripts/check`,
`.venv/bin/python -m scripts.code_health --base origin/nmm`, and the full
`scripts/run_tests.sh` suite, all run at the final PR head (recorded on card
t_42bcc3a6).

- Step 1/9, cut `4d9f35862c` (2026-11-30), merged as `8c82dfbf0dc` into
  `origin/nmm` = `50dd1b54a02` + main fold `caf436e57c6` (branch
  `hermes-agent/t_42bcc3a6-*`, PR against `nmm`). Census: 59 conflicted paths
  (3 `.github/**` KEEP-DELETED per step 6a; 4 structural keep-deletes whose
  upstream content was carried into the fork's folder destinations; 44
  two-sided merges; 2 fork-superset resolutions), +52 disclosed out-of-set
  propagation files (upstream moved `tools/approval.py`,
  `tools/approval_context.py`, `tools/environments/local.py`,
  `tools/process_registry.py` bodies into `approval/*` and
  `terminal_backends/*`; the fork's flat-file edits were carried into those
  new homes, incl. kanban run stamping `t_055dd556` and systemd-scope OOM
  verdict `t_0deb97a1`), +1 audit fix (`hermes_cli/kanban_db/microhelpers.py`:
  upstream's `stdin=DEVNULL` hardening for `_git_out` landed at the fork
  destination). Every other merged path is byte-identical to the automerge.
- Verdicts recorded on this walk: 111 rows conflict-fixed, 151 rows
  applies-clean (existing rows) + 19 new rows touched (10 conflict, 9 clean).
  Zero `upstream has it`: every row is `cherry+` against the merged cut — this
  cut provides no patch-identical replacement for any fork patch. No rows
  deleted.
- `3de70b1ac7` (drop candidate): the cited upstream guard `2a2aa9670b` and all
  four follow-ups (`fdd1960b59`, `00bfbe9828`, `a1b4dcb98d`) ARE inside this
  cut; the resolution of `hermes_cli/kanban_db_respawn_guard.py` merges both
  implementations and keeps the fork's blocker-auth/review-loop behaviour
  under the fork's tests. Row kept (conflict fixed); the drop question is
  re-opened for the reviewer, with both implementations now in one blob.
- `2b9457e4a7` verify note: `hermes_cli/kanban_db_project_link.py` existed at
  the merge base already (upstream-authored, later rewritten by the fork);
  upstream did not touch it in this cut. The verify flag is a regeneration
  false positive — future regenerations should classify `ours`.
- `432a7a534f`, `65be77ea95`, `b1fb34291c`: their upstream twin paths do not
  exist at this cut (they join upstream after `4d9f35862c`); verify carries
  to the later cut that lands the twin.

- Step 3/9, cut `d287c94a96e` (2026-12-05), merged as `02709f58c8a` into
  `origin/nmm` = `7e486edbe11` (step 2's merge tip; unchanged at merge time),
  branch `hermes-agent/t_06846e9e-*`, PR against `nmm`. Follow-up commit
  `92492ece868` re-binds the fork v36 migration test (below). Census: 64
  conflicted paths (the card's 49-path forecast was measured against a stale
  `nmm`; re-forecast at the true parents measured 64), of which 16 `.github/**`
  resolved KEEP-DELETED and 48 two-sided merges. Payload purity vs the
  `merge-tree` automerge replay of the true parents: the merged tree is
  byte-identical outside 76 files — the 64 resolutions plus 12 disclosed
  out-of-set edits: 2 zombie workflow re-adds deleted
  (`.github/workflows/plugin-catalog-review-relay.yml`,
  `plugin-catalog-trusted-tier.yml` — clean automerge re-adds, forbidden per
  law); 9 gate-integrity edits keeping the fork's seams alive where upstream
  rewrote around them (`agent/conversation_compression/commit.py`, `entry.py`,
  `message_fidelity.py`, `progress_timeout.py` — fork split-module delegations
  restored where upstream rewrote the inline bodies the fork had extracted to
  `session_rules/turns.py` and `agent/conversation_compression_reply_anchor.py`;
  `gateway/session.py` — upstream's new `adopt_compression_child` ported onto
  the fork's snapshot-under-lock + persist-off-lock convention
  (`_save_entries`, t_7c5ed02d); `persistence/sqlite/_schema.py` — upstream's
  v35 data migration renumbered to the fork's v36 slot (`_schema_ddl.py`
  SCHEMA_VERSION 36), with `tests/persistence_sqlite/core/
  test_delegate_marker_rebind_v35.py` re-bound at v36 in `92492ece868`;
  `hermes_cli/kanban_db_dispatch/spawnability.py` — type-narrowing of the
  kanban-config guard to satisfy the head's `ty` leg, behaviour identical;
  `tests/fixtures/resolution_allowlist/hermes_cli.json` — stale entry for
  `hermes_cli/mcp_catalog.py` dropped (upstream deleted the in-tree MCP catalog
  in this cut; zero fork rows claim that file); `lefthook.yml` — the ui-tui
  lint lane pins `--config oxlint.config.ts`: oxlint 1.94 loads the nested
  `packages/hermes-ink/oxlint.config.ts` whose `options.typeAware` is
  root-only and dies; upstream's own lint (`scripts/ci/oxlint-check.mjs src/`)
  never reaches that dir, so the pin keeps the fork's pre-commit lane alive
  without touching upstream's lint scope). Verdicts recorded on this walk: 88
  rows conflict-fixed, 181 applies-clean (269 rows touched in all). Zero `upstream has it`: no twin landed
  (the three standing `ours — verify` twins are still absent at this cut,
  measured); no rows deleted. Nine rows carry a `fork-superset` verdict where
  the resolution keeps the fork side whole: the eight `tests/cron/test_*` files
  (upstream #163766 `2edc96f9198` deletes the per-file `import hermes_constants`
  + reload that the fork's `snapshot_for_restore` finalizer in the same fixture
  requires; the fork's reload+snapshot contract delivers upstream's
  pooled-worker isolation goal, and the merged conftest also carries upstream's
  monkeypatch fixture) and `tests/hermes_cli/test_kanban_db.py` (`89538dc51d9`
  prunes a `/opt/hermes/bin/hermes` argv case that is a live seam on the fork —
  the fork's two-case pin is a superset). `hermes_cli/kanban_db_dispatch/__init__.py`
  is absorbed-not-kept: the sole upstream hunk to the flat
  `kanban_db_dispatch.py` (the `isinstance(kanban, dict)` narrowing) landed in
  the fork's package destination `spawnability.py` (byte-identical), verified by
  diffing both sides. Two follow-up commits sit on the merge: a gate-fix commit
  (22 code_health blockers + ruff S301: F811 dedup in `approval/detection/
  parser_budget.py` — automerge artifact; 17 PLC0415 + 1 BLE001 allow-comments;
  FILE_LINES moves `tests/_fixtures/network_fence.py` and `update_cmd_fleet/
  gateway_probe.py`; TS CC allow-comment; all comment-only or pure relocations)
  and a drift repair the fork's own parity pin caught: upstream added
  `sessions.project_id` to `SESSION_PROJECTION_FIELDS`, so the fork's
  projection-epoch UPDATE trigger and the parity test's `_SENTINEL` grew the
  column (drift the DDL comment itself warns is pinned by test). A third commit
  carries the disposition of the seven cut-new test collisions the base-vs-head
  solo matrix surfaced (0 unaddressed merge regressions otherwise): upstream
  #154335's launcher-name fix had been orphaned by the automerge (it patched the
  inline `_gateway_command_subcommand` that the step-1 split had already moved),
  so it was ported into `gateway/status_inline_source.py` and the seam
  parameterized (`launcher_names=` passed at the `gateway/status.py` call sites,
  the patch site upstream's new tests monkeypatch); the t_bfb4e0b8 split-count
  pin got a band (+constant for upstream's structured-scan replacement of the
  7-regex bootstrap matcher); `tests/conftest.py`'s scratch-lane fixture falls
  back to the native temp root where `scripts/` is not importable (the pooled
  runner's isolated reprojection E2E); the pooled-runner E2E copy list grew
  `suite_scratch.py`; the cursor-paging SQL-trace test moved from the
  `sqlite3.connect` seam to a per-checkout wrap of the holder's `_read_ctx`
  (the holder pools a connection per checkout); and three upstream CI tests
  that police the house-deleted Actions tree were disposed per the KEEP-DELETED
  law — `test_check_ci_budgets.py` and `test_docs_site_checks_workflow.py`
  deleted, `test_required_results.py`'s gate-job pin guarded with a
  house-deleted skip.

### Step 4/9 - cut `4f06856e1d` (2026-12-08), merge `359e9b10448` plus resolution follow-ups

- Parents: `8380d02399d` (pre-merge nmm) + `4f06856e1d` (upstream cut). The pre-merge tip is an ancestor of the final head; merge only, never rebase/reset/force-push.
- Re-forecast at the true parents: 48 conflicts = 3 `.github/**` KEEP-DELETED paths + 45 real paths. Also deleted 31 clean `.github` resurrections; the initial automerge delta was 79 paths. Follow-up Actions salvage deleted `tests/ci/test_e2e_desktop_core_sharding.py` and excised the Actions-only staging pins from `tests/scripts/test_windows_autoupdate_inspection.py`.
- Payload purity: the `git merge-tree` replay differs from the resolved tree only at disclosed conflict resolutions and Actions keep-deletions. The two-sided check over the 45 non-`.github` paths has three empty-side diffs: the two modify/delete keep-deleted structural tests (`tests/ci/test_check_ci_budgets.py`, `tests/ci/test_stable_release_graph.py`) and `hermes_cli/kanban_db_dispatch/__init__.py`. The third is adjudicated as structural supersession, not a deleted side: the pre-merge tip has the fork's package facade, the upstream cut has the flat `hermes_cli/kanban_db_dispatch.py`, and the final head has the package facade. The final facade is byte-identical to the pre-merge tip, while both upstream flat-module changes survive in their destinations: `9e9b07a3af3` (`-P` worker argv) in `hermes_cli/kanban_db_dispatch/worker_argv.py`, and `610eb918da3` (`anchor_pythonpath`) in `cron/scheduler_worker_env.py`, called by `finalize_worker_env`. The AST and behavioral receipts are attached to the card as `empty-side-adjudication-e1b5-r2.json`, `empty-side-census-e1b5-r2.tsv`, and `semantic-probe-e1b5-r2.json`.
- Resolutions kept both intents: kanban facade/topic splits retain deletions, scheduling and worker argv; cron combines `finalize_worker_env`, `pin_hermes_tree_on_pythonpath`, `anchor_pythonpath` and the op guard; dashboard defaults use the extracted `DASHBOARD_DEFAULTS` superset; profiles and `tui_gateway/ws.py` retain shared-cache and legacy fingerprint/heartbeat/control-lane behavior; sessions passes `request` through the conditional response; the per-profile cap test keeps the shared conftest neutralizer.
- Local verification used the canonical `.venv` at the pre-review head: `scripts/check`, `.venv/bin/python -m scripts.code_health --base origin/nmm`, the affected Python and selected JavaScript families, the solo environment matrix, and the detached full suite. Exact exits, counts, and evidence paths are carried on the card and in the attached gate summary. The review-round-2 delta is docs-only; its exact-head gate receipts are attached to the card.
- Gap re-measure to `bfc3c81caa`: 5594 first-parent commits at `origin/nmm` before the PR, 4394 at the PR head (drop 1200). The reviewer/next step re-measures `origin/nmm` after the merge.
- Ledger: 199 touched rows received walk4 verdicts (84 `conflict fixed`, 115 `applies clean` after the review-round-2 correction to row `442e544f01`). No touched row was marked `upstream has it`; the `git cherry` minus rows were empty and untouched.

### Step 4/9 fixup — full-suite regression repair

- Code fix `eb482f701593b043fb989093148648b171a3d70c` preserves both sides after the detached suite exposed six merge regressions at prior head `50b6057f731`: the drain test now stubs the fork's liveness-notice seam, the install template carries the fork's `refuse` update default, the skill signature retains `.usage.json` invalidation, nested leg instrumentation is reentrancy-safe, and the shared capabilities seam calls the fork's identity logger with an upstream-compatible fallback.
- The prior suite result and solo base/head/cut attribution are attached to the card. The six affected files now pass together (51 tests); related signature-settling and user-device families also pass. `scripts/check --only ruff` is green, and the worktree code-health run reports 0 blocking / 1 advisory.
- Ledger fixup verdicts name `eb482f701593` on rows `b9af4d6aa8`, `b08c8fb4d4`, `06dc3ead02`, and `01ce445a443`. The final head also carries this ledger update; exact-head gates and the replacement detached suite are evidenced on the card and PR.

### Step 5/9 - cut `8bef4ccb93` ledger note

- `432a7a534f`: `upstream has it` (`32ca0c45`, `5e0384bc`); the row is deleted.
- The other 197 candidate rows carry their `walk5 8bef4ccb93` verdicts in the table rows above.

### Step 5/9 regression repair — post-suite conflict fixes

- `b7059a1ef5`: `conflict fixed` (`cron/__init__.py`, `cron/scheduler_external_launch.py`; `tests/cron/test_package_import_lazy.py`, `test_restart_safe_worker.py`, `test_worker_adoption_contention.py`). Chose upstream's eager marked-worker `cron.jobs` import because the restart-safe worker needs the committed-generation sentinel before its first third-party import; unmarked importers retain the lazy path, and the fork test now pins that exception.
- `e574caf824`: `conflict fixed` (`hermes_cli/default_plugins.py`, `tests/hermes_cli/test_settled_sig_stability.py`; boot recheck and settled-signature tests).
- `c4a6544a54`: `conflict fixed` (`hermes_cli/kanban_worker_client.py`; owner-wire-loss and socket-recovery tests).
- `18a67f6b34`, `8890abb5b3`: `conflict fixed` (`gateway/session_persistence.py`, `tests/gateway/test_active_turn_recovery.py`, `test_routing_entry_origin_heal.py`; active-turn and routing-recovery tests).
- `5a193e5bc4`, `0ddf6693e4`, `e47a479de8`, `1000bbde53`, `74824c312b`: `conflict fixed` (`tui_gateway/methods_config.py`; projects RPC and projects-tree cache tests).
- `842481cfba`: `conflict fixed` (`tests/gateway/test_memory_guard.py`; the documentation-relocation path).
- `59f19d1fd1`, `4b149ca705`: `conflict fixed` (`tests/hermes_cli/test_kanban_feature_tag.py`; the documentation-relocation path).
- Documentation-only resolutions: normalized `apps/docs/content/en/user-guide/messaging/matrix.md` and `apps/docs/content/en/user-guide/skills/optional/software-development/software-development-smoke-test-authoring.md`; regenerated the four review pages under `apps/docs/content/en/user-guide/skills/optional/review/` and removed their stale `website/docs` copies. `test_content_syntax.py`, `test_generate_llms_txt.py`, and `test_skill_docs_contract.py` pass.

### Step 6/9 - cut `74d09a3aa4` ledger note

Candidate rule: a row is touched when any file it changed intersects the file diff from merge-base `8bef4ccb93df232365fd221e3782d2657e8dcfff` to cut `74d09a3aa45fa5155a4ad28a7d4fecd614fdb91a`. `conflict fixed` means at least one of those files was in the live conflict census; the other touched rows are `applies clean`.

- `c3f9278dad`: `applies clean`.
- `2b9457e4a7`: `conflict fixed` (conflict files: hermes_cli/kanban_db_project_link.py; proof: tests/hermes_cli/test_kanban_project_link.py).
- `1dc810e10b`: `applies clean`.
- `7726c69c96`: `applies clean`.
- `d703f8fc76`: `applies clean`.
- `8b630b1b3c`: `applies clean`.
- `0e17f8328c`: `applies clean`.
- `6b2e59fe66`: `applies clean`.
- `c42b0634df`: `applies clean`.
- `ea3ca574ef`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `2633652fc9`: `applies clean`.
- `74240f4ff0`: `applies clean`.
- `442e544f01`: `applies clean`.
- `6c4e86b62b`: `conflict fixed` (conflict files: hermes_constants.py; proof: tests/hermes_cli/test_profiles_root_home_guard.py).
- `69d4dcd58a`: `conflict fixed` (conflict files: hermes_constants.py; proof: tests/hermes_cli/test_profiles_root_home_guard.py).
- `3d3f476531`: `applies clean`.
- `9407d85fbf`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `1ed9a433a1`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `8263012d9c`: `applies clean`.
- `d64d803aee`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `5d8ab33571`: `applies clean`.
- `1732380054`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `199d221218`: `applies clean`.
- `c74a74a84e`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `153219194e`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `57d75e8b3c`: `applies clean`.
- `ff5602d4f5`: `conflict fixed` (conflict files: hermes_cli/backup.py,hermes_cli/backup_staging.py; proof: tests/hermes_cli/test_backup.py, tests/hermes_cli/test_backup_preflight.py, tests/hermes_cli/test_backup_proxy_token.py, tests/hermes_cli/test_backup_staging_dir.py, tests/hermes_cli/test_backup_staging_recovery.py).
- `4b07ff7bf3`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `659108b3cd`: `applies clean`.
- `f6a0735770`: `applies clean`.
- `d5f56abf05`: `applies clean`.
- `f859e1e0b1`: `applies clean`.
- `4dd932ae36`: `applies clean`.
- `95c16a6f57`: `applies clean`.
- `19712d4a2c`: `applies clean`.
- `2a0f890016`: `applies clean`.
- `e7c9c68668`: `conflict fixed` (conflict files: hermes_cli/backup.py; proof: tests/hermes_cli/test_backup.py, tests/hermes_cli/test_backup_preflight.py, tests/hermes_cli/test_backup_proxy_token.py).
- `188b919c10`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `66e8ff808f`: `conflict fixed` (conflict files: hermes_cli/gateway.py; proof: tests/hermes_cli/test_gateway_service.py, tests/hermes_cli/test_gateway_lifecycle_guards.py).
- `89646a8e3e`: `applies clean`.
- `a9f6cca422`: `applies clean`.
- `59f19d1fd1`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `4b149ca705`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `b9af4d6aa8`: `applies clean`.
- `490ec98180`: `conflict fixed` (conflict files: tests/hermes_cli/serve_handler_ledger.json; proof: tests/hermes_cli/test_serve_handler_ledger.py).
- `8c0180b567`: `applies clean`.
- `8f05d5d7e9`: `applies clean`.
- `969439ab6d`: `applies clean`.
- `481e5c7bf0`: `applies clean`.
- `5d73b16f27`: `applies clean`.
- `06bf3c03ce`: `applies clean`.
- `1d0d4a95bf5`: `conflict fixed` (conflict files: hermes_cli/kanban_db/__init__.py; proof: tests/hermes_cli/test_kanban_db.py, tests/hermes_cli/test_kanban_project_link.py).
- `8b5db7523da`: `applies clean`.
- `97af1c05b0e`: `applies clean`.
- `bb81289fc12`: `applies clean`.
- `dad61432ad`: `applies clean`.
- `d5e0706400`: `applies clean`.
- `d9f3dbc6d9`: `conflict fixed` (conflict files: gateway/session_local_recovery.py; proof: tests/gateway/test_session_local_route.py, tests/gateway/test_local_reset_lineage_one_conversation.py, tests/gateway/test_bot_chat_delivery_after_local_reset.py).
- `fe1ee60a7c`: `applies clean`.
- `b002e44414`: `applies clean`.
- `93b7072f5a`: `applies clean`.
- `9330ce1818`: `applies clean`.
- `27f3c40bf5`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `cd80518655`: `conflict fixed` (conflict files: gateway/session.py,gateway/session_local_recovery.py; proof: tests/gateway/test_session.py, tests/gateway/test_session_merge_review_regressions.py, tests/gateway/test_session_store_lock_off_io.py, tests/gateway/test_session_local_route.py, tests/gateway/test_local_reset_lineage_one_conversation.py, tests/gateway/test_bot_chat_delivery_after_local_reset.py).
- `4dfc7be3ff`: `applies clean`.
- `f8200937e9`: `conflict fixed` (conflict files: gateway/session_local_recovery.py; proof: tests/gateway/test_session_local_route.py, tests/gateway/test_local_reset_lineage_one_conversation.py, tests/gateway/test_bot_chat_delivery_after_local_reset.py).
- `95a8c80b35`: `applies clean`.
- `0fe70c9d87`: `applies clean`.
- `8890abb5b3`: `conflict fixed` (conflict files: gateway/session.py,gateway/session_local_recovery.py; proof: tests/gateway/test_session.py, tests/gateway/test_session_merge_review_regressions.py, tests/gateway/test_session_store_lock_off_io.py, tests/gateway/test_session_local_route.py, tests/gateway/test_local_reset_lineage_one_conversation.py, tests/gateway/test_bot_chat_delivery_after_local_reset.py).
- `08e08e97b3`: `applies clean`.
- `52250b9378`: `applies clean`.
- `1756d8fa00`: `applies clean`.
- `8afd281a91`: `applies clean`.
- `e74a326fad`: `applies clean`.
- `8a4025e0f9`: `applies clean`.
- `75a20a4518`: `applies clean`.
- `8fc7326e65`: `applies clean`.
- `96958e50a0`: `applies clean`.
- `202737d5a6`: `applies clean`.
- `53e2d21512`: `applies clean`.
- `ca483b3f08`: `conflict fixed` (conflict files: gateway/session_local_recovery.py; proof: tests/gateway/test_session_local_route.py, tests/gateway/test_local_reset_lineage_one_conversation.py, tests/gateway/test_bot_chat_delivery_after_local_reset.py).
- `5f1b5f24ff`: `applies clean`.
- `bb3445f6af`: `applies clean`.
- `18a67f6b34`: `applies clean`.
- `cd6750a8b5`: `applies clean`.
- `bb5716a636`: `conflict fixed` (conflict files: hermes_constants.py; proof: tests/hermes_cli/test_profiles_root_home_guard.py).
- `908f3dd7c0`: `conflict fixed` (conflict files: uv.lock; proof: uv lock --check, affected Python test families).
- `eecf5c1f9a`: `applies clean`.
- `7b0da9b5ab`: `applies clean`.
- `7a00b79bd8`: `applies clean`.
- `d0fee5837d`: `applies clean`.
- `b08c8fb4d4`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `c8c80b9b607`: `applies clean`.
- `3ffd4d3e4a`: `applies clean`.
- `6eeda80e38`: `applies clean`.
- `092b8dfaf0`: `applies clean`.
- `54482def4a`: `applies clean`.
- `5328eb498a`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `800f57e3ef`: `applies clean`.
- `da09d1af0d`: `applies clean`.
- `76de2ae85e`: `applies clean`.
- `358d4d7fdd`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `e05bd4fe00`: `applies clean`.
- `1236be88ff`: `applies clean`.
- `bf02114536`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `b77f4f5964`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `86127ae5f8`: `conflict fixed` (conflict files: gateway/relay/ws_transport.py,tui_gateway/ws.py; proof: tests/gateway/relay/test_ws_transport.py, tests/gateway/relay/test_ws_transport_hardening.py, tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `0ddf6693e4`: `applies clean`.
- `0dd126d37b`: `applies clean`.
- `a1e8442c0a`: `applies clean`.
- `323d6c5636`: `applies clean`.
- `467e214cf6`: `applies clean`.
- `31c058eceb`: `applies clean`.
- `6ce1acd19c`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `326e923c42`: `conflict fixed` (conflict files: tui_gateway/ws.py; proof: tests/tui_gateway/test_tui_gateway_ws.py, tests/tui_gateway/test_ws_concurrent_reads.py, tests/tui_gateway/test_ws_control_lane.py).
- `4bbdb6778e`: `applies clean`.
- `68aa43e96a1`: `applies clean`.
- `d5dab0e006e`: `applies clean`.
- `06bbe11ffd`: `applies clean`.
- `09bf7508a9`: `applies clean`.
- `6a50031c73`: `applies clean`.
- `557bc2127d`: `applies clean`.
- `9ddbecf398`: `conflict fixed` (conflict files: tests/hermes_cli/serve_handler_ledger.json; proof: tests/hermes_cli/test_serve_handler_ledger.py).
- `658de7a788`: `applies clean`.
- `511385ea4f`: `applies clean`.
- `38796ed0e1`: `applies clean`.
- `4931b24aaf`: `applies clean`.
- `c46e84cb82`: `applies clean`.
- `cbb7dc6b1f`: `conflict fixed` (conflict files: tests/tui_gateway/test_detached_loop_keepalive.py; proof: tests/tui_gateway/test_detached_loop_keepalive.py).
- `ea25c013f0`: `applies clean`.
- `678e570cac`: `applies clean`.
- `3c474540ae`: `applies clean`.
- `9bfa01a46d`: `applies clean`.
- `754532820c`: `applies clean`.
- `7a3db2f57a`: `applies clean`.
- `bf8aa3bcf3`: `applies clean`.
- `1516de65fb`: `applies clean`.
- `06d4fd164b`: `conflict fixed` (conflict files: cron/lifecycle_guard.py; proof: tests/cron/test_lifecycle_guard_reader_process.py, tests/cron/test_lifecycle_guard_data_argv.py, tests/cron/test_lifecycle_guard_heredoc_walk.py).
- `8988f098f1`: `applies clean`.
- `49aa687451`: `conflict fixed` (conflict files: tests/fixtures/resolution_allowlist.json; proof: tests/test_managed_runtime_resolution.py).
- `6831a1f90e`: `applies clean`.
- `abb6c36a0b`: `applies clean`.
- `ce5ce01274`: `applies clean`.
- `cb887d6a05`: `applies clean`.
- `0d2c6f493f`: `applies clean`.
- `c3452ca89f`: `applies clean`.
- `19ed547005`: `applies clean`.
- `f7909c8f0c`: `applies clean`.
- `a9820e3042`: `applies clean`.
- `06dc3ead02`: `applies clean`.
- `31bf6e0990`: `applies clean`.
- `19d6b3853f`: `applies clean`.
- `04365606c3`: `applies clean`.
- `b8916caec9`: `conflict fixed` (conflict files: cron/lifecycle_guard.py; proof: tests/cron/test_lifecycle_guard_reader_process.py, tests/cron/test_lifecycle_guard_data_argv.py, tests/cron/test_lifecycle_guard_heredoc_walk.py).
- `b3b8a46105`: `conflict fixed` (conflict files: cron/lifecycle_guard.py; proof: tests/cron/test_lifecycle_guard_reader_process.py, tests/cron/test_lifecycle_guard_data_argv.py, tests/cron/test_lifecycle_guard_heredoc_walk.py).
- `5fa53a724a`: `conflict fixed` (conflict files: cron/lifecycle_guard.py; proof: tests/cron/test_lifecycle_guard_reader_process.py, tests/cron/test_lifecycle_guard_data_argv.py, tests/cron/test_lifecycle_guard_heredoc_walk.py).
- `b7059a1ef5`: `applies clean`.
- `ddf384f7a32`: `conflict fixed` (conflict files: cron/lifecycle_guard.py; proof: tests/cron/test_lifecycle_guard_reader_process.py, tests/cron/test_lifecycle_guard_data_argv.py, tests/cron/test_lifecycle_guard_heredoc_walk.py).
- `de38ded1719`: `applies clean`.
- `68d53d3065`: `applies clean`.
- `6fce83349b`: `applies clean`.
- `3aa10304a4`: `applies clean`.
- `42390c3cb5`: `applies clean`.
- `b1fb34291c`: `applies clean`.
- `4b54d43164`: `applies clean`.
- `02c076afb4`: `conflict fixed` (conflict files: uv.lock; proof: uv lock --check, affected Python test families).
- `8a2df9f9f0`: `conflict fixed` (conflict files: uv.lock; proof: uv lock --check, affected Python test families).
- `affdd47d94`: `applies clean`.
- `4a244fa3800`: `applies clean`.
- `daf75af0e1`: `applies clean`.
- `7c1ebf2753`: `applies clean`.
- `21a20eb297`: `applies clean`.
- `c873ee5219`: `applies clean`.
- `9c9ac5cf85`: `applies clean`.
- `aebb27d6d8`: `applies clean`.
- `0981c150e6`: `applies clean`.
- `67fc219f52`: `applies clean`.
- `4d3d3da228`: `conflict fixed` (conflict files: tests/fixtures/resolution_allowlist.json; proof: tests/test_managed_runtime_resolution.py).
- `3fdd7b6c09`: `conflict fixed` (conflict files: tests/fixtures/resolution_allowlist.json; proof: tests/test_managed_runtime_resolution.py).
- `96153bc1ea`: `conflict fixed` (conflict files: tests/fixtures/resolution_allowlist.json; proof: tests/test_managed_runtime_resolution.py).
- `6091aa0e5b`: `applies clean`.
- `cfd8960543`: `applies clean`.
- `aced339453`: `conflict fixed` (conflict files: .github/actions/desktop-build-cache/action.yml, .github/workflows/README.md, ... (+28 more; see ledger-candidates.tsv); proof: tests/ci/test_desktop_release_tag_admission.py, tests/ci/test_windows_update_crash_oracles.py, scripts/check).

- `upstream has it`: none in this cut; no ledger rows deleted.
- `2b9457e4a7` implementation comparison: the fork strict resolver and inherited-project recovery stay; upstream owner-aware `board_project_link`/`lookup_project` behavior is ported into the extracted resolver. It is not an upstream duplicate.
- `.github/**` conflicts and clean re-adds are KEEP-DELETED under the fork Actions rule; they are included in the conflict-fixed census above with `scripts/check` as the divergence-guard proof.

## How drop candidates were determined

Three checks, measured 2026-12-17 against the live tips named above:

1. `git cherry upstream/main origin/nmm` — all 559 rows: 523 `+` (no patch-id
   match upstream); 36 `-` are ALL empty commits (no tree change), whose
   empty-diff patch-id matches any empty upstream commit — an artifact, not
   evidence. No non-empty commit is patch-identical to an upstream commit.
2. Added-path existence — of the files each commit ADDS, 5 rows add a path
   that exists in the upstream tree: the curated respawn-guard row (`drop
   candidate`, cited below) and 4 regenerated rows marked `ours — verify`
   (`2b9457e4a7` project-link, `b1fb34291c` gateway-liveness policy,
   `432a7a534f` lineage-tail read, `65be77ea95` routing-delta test). Each
   step walk compares the two implementations before keeping or dropping.
3. The curated hand check of 2026-12-04 (against `upstream/main@94485992ec`)
   stands for the 31 curated rows: grep of upstream for each patch's file
   names, function names, config knobs and subject text found no upstream
   implementation, with one exception — `hermes_cli/kanban_db_respawn_guard.py`
   exists upstream (`2a2aa9670b`, author date 2026-11-07, merged after base
   `e169b184f8`) implementing the same respawn-guard/blocker-auth feature with
   a different body. That is the single `drop candidate` row; its path still
   exists upstream at the 2026-12-17 tip.

A word-level identifier grep of added `def`/`class` names (5,632 patterns,
ripgrep word-match over the materialized upstream tree) was run and REJECTED
as verdict evidence: generic identifiers and test helpers collide with the
upstream tree at a 32% row rate — it flags collision noise, not feature
equivalence. The cherry result and the added-path check are the load-bearing
signals.

## Step-train merge verdicts (retired train t_ab25e0fd — kept as history)

Evan's rule (2026-12-05): land upstream in ~300-commit steps, one PR each into
`nmm`, each green in the Woodpecker gate at the exact head before merge; never
merge the whole delta; never resolve a conflict by deleting one side
(`docs/upstream-roll-forward.md` law — every side's INTENT must survive; a
deleted body must be a verified-absorbed duplicate). Full resolution verdicts
live in each step's merge-commit message; this ledger keeps the summary row.
These rows are NOT part of the 559-row fork-commit set above and do not count
toward the row-count tripwire.

The train these rows record (card t_ab25e0fd, big-bang PR #417) is retired: PR
#417 was closed unmerged as superseded by the staged train below, and its
step-2 cut never landed. The live train (cut 2026-12-17): prep card t_98d69d1e
(this ledger regeneration), steps t_42bcc3a6 (1/9), t_0c040c71 (2/9),
t_06846e9e (3/9), t_89f3e483 (4/9), t_3467d82f (5/9), t_d44b7be4 (6/9),
t_c8838464 (7/9), t_10cd098c (8/9 — final cut `bfc3c81caa` = tag v1.0.6),
final leg t_1f78173b (9/9: prove nmm at v1.0.6, deploy staging-nmm for
Levi's test). The two rows below are the retired train's only landed steps,
kept as the resolution record.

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
| 2026-12-16 | t_3e32c67d | #473 | pending (merge commit `1faaeda1e22`) | `921ac1d67b` × `995d8ce779` | `cron/scheduler.py` (the card's other 6 files auto-merge clean against #467 head; `merge-tree` measured) | Absorption-first successor on PR #467's head (`3039adf1be0`): #467/#455/#451/#450 payloads land by ancestry, main's 11-commit delta `66239cfa36..921ac1d67b` merges on top. Sole conflict `cron/scheduler.py`: main's external-worker move (`b7059a1ef5c` → `cron/scheduler_external_launch.py`) wins the layout; nmm's `tools.process_registry`→`gateway.systemd_scope` redirect ported into the new home; receipts: resolved-vs-main = ONLY nmm's out-of-region edits (`failure_type` incidents, `tools.mcp.*` package moves, `_origin_unresolved` extraction), resolved-vs-#467-head = ONLY main's move (−431/+8). Smuggle fixes (main bytes written against main's layout; the systemd-scope family lives in `gateway/systemd_scope.py` on nmm — the old attributes do not exist): redirects ported into `cron/scheduler_external_launch.py`, `gateway/session_worker_spawn.py`, `gateway/worker_scope_reaper.py` (3 imports + mint prose), and 3 main-side tests' seams retargeted onto the module the code reads (`test_process_registry_scope_mirror`, `test_session_scoped_spawn`, `test_worker_scope_reaper`); `hermes_cli/review_fanout.py` old-home ref left alone (untouched base-nmm bytes — PR #367's lane). `tools/process_registry_bus_env.py` stays DROPPED (delta carries zero commits touching it; measured). Carries gate-fix card t_b0f28935's sanctioned payload as an additive commit: two `# health: allow PLC0415` trailing comments (`tools/approval_detection.py`, `tools/process_registry_cgroup.py` — main-side bytes that main's own 11 commits do NOT fix, measured byte-identical/unchanged, so #467's gate red is inherited by any merge of this base), same sanctioned shape as the in-file line-38 precedent; merging #473 absorbs t_b0f28935. Round 2 (retry verification of crashed attempt): `tests/cron/test_worker_main_entry.py` (main-new via `44f1cb00529`/PR #469 — no nmm copy existed to conflict) had 3 tests patching `tools.process_registry.restart_safe_gateway_child_argv`/`systemd_user_bus_env`, attributes absent on nmm; seams retargeted onto `gateway.systemd_scope` (same smuggle class as the 3 files above), 6P per-file. Third `# health: allow PLC0415` allowance at `tools/process_registry_cgroup.py:132` (`op_daemon_guard_env`, arrived `a5c24e7a750`, same deliberate-lazy family as lines 38/71; the gate-fix covered only the two sites ops measured on #467 head). Reviewer: merge exactly one of #467/#473 — #473 is the leg that can pass the nmm-based check at main tip. |
| 2026-12-18 | t_63b4dbb5 | #500 | pending (merge commit `cf514073d37`) | `f98f33f3271` × `1e6dc5a734d` | `tui_gateway/command_discovery.py` | Union keep-both: upstream's bounded-staleness `commands.catalog` response cache (PR #466 / t_65026a17) wins the conflict block wholesale — per-scope TTL/key/signature, deep-copied invalidated response, `HERMES_COMMAND_CATALOG_CACHE_TTL_S` kill switch, invalidation hooks in `agent/skill_commands.py` + `hermes_cli/plugins.py`, `cache=True` at the two request-path call sites — and the fork's two extra response keys (`plugin_busy_commands`, `retired`) are re-appended INSIDE the cached `response` dict so the cache stores the fork's full payload. No side deleted. Both directions measured: `git diff origin/nmm HEAD` = main's 7-file payload only (131 lines on the conflicted file, zero nmm-side content); `git diff origin/main HEAD` = nmm's fork slash-command edits only (53 lines, zero main-side content). Integration seam: main's new `tests/tui_gateway/test_command_catalog_cache.py` stubs `hermes_cli.commands` as a SimpleNamespace predating the fork's `retired_command_notices()`, so the merged `retired` key raised AttributeError — proven RED (15F) then the STUB retargeted (`retired_command_notices=dict`), production code untouched, 17/17 green. Payload batch 9 files green per-file (cache 17, plugin-discovery 3, slash-exec verdicts 2, retired TUI 1, verbose-mode 3, skill reload 2, install-root lint 4, ws-server `-k` 17, gateway plugin commands 36) + import smoke. `scripts/check --only health --base origin/nmm` 0 blocking/0 advisory; divergence-guard predicted 0/44 ledger paths (no annotation); rollback-plan PASS; parents exactly `1e6dc5a734d` × `f98f33f3271`. |
| 2026-12-18 | t_986c644f | #498 | pending (merge commit `94a040dace9`) | `5601b4e4fe1` × `c4dcc2958e9` | `tools/process_registry.py` | Reverse-move keep-both, t_309a2a60 precedent. Card filed at main `bd20bb6c9fc`; second parent taken as main tip `5601b4e4fe1` (6 commits newer): `merge-tree` forecasts at BOTH shas give the identical single-file conflict and `git log bd20bb6c9fc..5601b4e4fe1 -- tools/process_registry.py` is empty, so one merge closes the whole 10-commit gap instead of minting a new-key card at the next automation tick. Conflicted file resolves byte-identical to nmm (nmm's move of the systemd-scope family to `gateway/systemd_scope.py` wins the layout); main's PR #481 (t_3d265682) `OOMPolicy=continue` edits PORTED onto the moved home — argv builder, probe drop-retry, both docstrings now call `optional_scope_properties()`/`note_scope_property_rejection()`. `tools/process_registry_cgroup.py` clean-merges main's new oom-policy helpers while KEEPING `cpu_weight_properties`/`note_cpu_weight_rejection` as internals, so nmm's `test_cpu_weight_scope.py` passes unchanged (13P). Main's new probe suite `tests/tools/test_process_registry/test_oom_policy_scope.py` retargeted from `pr.*` seams to `gateway.systemd_scope` (both monkeypatch forms; 11P). `tools/process_registry_bus_env.py` stays DROPPED (zero importers, grep-verified). Receipts at head: payload batch 10 files 120P/0F per-file; `scripts/check --only health --base origin/nmm` 19 files 0 blocking/0 advisory; divergence-guard predicted 0/19 ledger paths (no annotation); rollback-plan PASS; parents exactly `c4dcc2958e9` × `5601b4e4fe1`. |
| 2026-12-19 | t_c4551171 | #507 | pending (merge commit `c928684d707`) | `8e60c8b5cf` × `03dd04f430` | `cli.py`, `gateway/run_busy.py`, `hermes_cli/commands.py`, `ui-tui/src/app/slash/commands/session.ts`, `website/docs/developer-guide/gateway-command-parity.md`, `website/docs/reference/slash-commands.md` | Six keep-both unions on the slash-command surfaces hit by main's `/force` payload (PR #503, t_79075937 — recovery twin of `/model`: fail-open picker, dispatched mid-run). Card second-parent override: merged main TIP `8e60c8b5cf` (card sha `1153c04239`), forecasts measured identical 6-file sets at both shas and `git log 1153c04239..8e60c8b5cf` touches zero conflicted paths → one merge closes the whole 10-commit gap; tip delta carries only `.upstream/divergence.yaml` + `scripts/check` (tygate rows), which arms the divergence guard (bare `Annotation: upstream-touched`, live leg rc=0). Python files: main's entries land on nmm's layouts (`force` dispatch pair after `model` in `cli.py`; `force` appended to nmm's `_BUSY_DISPATCH_COMMANDS`; `force` CommandDef directly after nmm's expanded folded-hints `/model` row). `session.ts`: move-in-conflict — main extracted the `/model` run body into shared `runModelCommand` (+`force` entry); nmm had edited that body in place (`cmd` param, `/model --runtime` slash.exec branch); nmm's edits PORTED into the extracted function, both entries delegate. Both generated artifacts regenerated at the merged tree and byte-identical to the merge product: `gen_gateway_command_parity.py` → parity doc (91/26/18/47), `dump_desktop_slash_registry.py` → registry JSON; `check_docs_drift.py` rc=0. Crashed-attempt salvage: attempt 1 died (disk full) with a fully staged merge; every verdict re-derived from base-vs-parent diffs, merge re-run at tip. Receipts: resolved-vs-nmm = main's payload only on all six; payload suites 10/10 green (force busy dispatch, force picker recovery, gateway command parity, docs drift) + registry-surface sweep 54/54 (discord ×2, telegram forum, context fallback); full-surface `scripts/check --base origin/main` 1976 files 0 blocking / 2 pre-existing advisories, 23 legs 22 ok — sole red `footguns` is ambient poison (`tools/skill_rot_gate.py:357` utf-8 BOM read, blob `f0d2253565d` byte-identical at nmm tip, main tip AND merge head; A/B: `--only footguns --base origin/nmm` red too), fix owned by sibling cards t_e904568e/t_3aa214c9/t_d48f600e on MAIN — deliberately NOT fork-patched here. ui-tui vitest lane not run (no node_modules; install would write ~1 GB on a 98%-full disk — the class that killed attempt 1); TS union verified statically both directions, python parity contract green. Full verdicts in merge commit `c928684d707`. |

## Maintenance rule

Any PR that adds a non-merge commit to the fork (`origin/main` or `origin/nmm`)
that upstream does not carry must add a row here in the same PR (or the
roll-forward will find a row count mismatch, which is its tripwire). The row
count must equal `git rev-list --count --no-merges upstream/main..origin/nmm`
at the pinned measurement tip; commits landing after the pin — including a
ledger update's own commits — join the range on the next fork-sync fold and are
counted by the next re-pin. Any step that lands upstream commits must leave
every row it touched verdicted.
