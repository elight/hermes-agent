# Changelog — elight/hermes-agent

Notable changes to Evan Light's fork of Hermes Agent, newest first.

Version numbers restart from this fork's own stable releases, which are
tagged `elight-stable-*`. The base for this file: `elight-stable-1.0.0-beta`
(2026-12-06) was the last stable line when the rule was set, and
`elight-stable-1.0.1-beta` (2026-12-12) is the in-progress patch line — so
fix-only features land under `1.0.1`, a new feature opens `1.1.0`, and a
docs-only feature joins the pending patch line without opening a number of its
own. The plain `v1.0.0`–`v1.0.3` tags belong to upstream (NousResearch)
releases and are not our numbers. Sections list what ships when ops cuts the
release; the release tag is applied to the changelog commit at Evan's call.
Entries are recorded from this file's creation onward and are not exhaustive of
earlier history.

## [1.1.0] — pending release

### Added

- **The Claude subscription picker now exposes only the requested
  models: Opus 5.6, Sonnet 5.6, and the retained Opus 5.5 route.**
  gpud's `/v1/models` previously exposed five other aliases, so the
  Hermes and Pi pickers now match the requested set.
  `services/claude-subscription.json` serves exactly those three routes;
  bare `sonnet` and `opus` resolve to 5.6, and both 5.6 models use
  adaptive thinking always on. The other old aliases remain
  translation-only. Verification: `tests/unit/test_claude_sub.py` 41
  tests passed, affected fast selection 3/3, and the rung registry
  reported no drift across 6 artifacts.
  (Card `t_04f43cff`; PR
  [elight/llmbox#477](https://github.com/elight/llmbox/pull/477),
  merged as `cbb3208b6363f4a05f48d32872d5a075edddb77e` on 2026-12-23.)

- **llmbox keep-warm now uses Muse Glimmer 1.5-30B NVFP4 on the
  existing `llamamoe` tenant.** The measured vLLM TP2 configuration has
  no drafter and a 1,048,576-token window; Pi and Hermes routes now use
  the `glimmer-1.5` id while GPU scheduling and card placement stay
  unchanged. Focused unit scripts passed, and `tools/rung_registry.py
  generate --check` rendered all 6 artifacts clean.
  (Cards `t_ed1f1373` and `t_a9986097`; PR
  [elight/llmbox#471](https://github.com/elight/llmbox/pull/471),
  merged as `b3cde048f268b3d8b11c58a504f7249006f6471d` on 2026-12-22.)

- **eBay data had no sanctioned fetch path: the self-hosted eBay
  provider now ships a written contract, one client, and a wired
  reference caller.** In the satellite repo elight/firecrawl-ebay.
  `docs/api.md` is the contract — every route the service answers
  (`/health`, `/v0/health/readiness`, `/v2/search`, `/v2/scrape`,
  `/v2/item/<id>`), each request and response shape, every error class,
  the limits as configured here (cache TTL 300 s, a 0.5 s minimum gap
  between any two upstream requests, at most 4 upstream requests in
  flight for the whole process), and which eBay web flags are forwarded
  versus refused. Sold/completed history (`LH_Sold`/`LH_Complete`) is
  refused with HTTP 400 before a fetch is spent — re-verified at
  entry-writing time: `error_class: redirected_to_signin`,
  `attempts: 0` — never a silent empty page, and nothing on the path
  logs into eBay. `ebay_client.py` is the one sanctioned client:
  importable, plus a CLI (`health`, `search`, `url`, `rows`, `item`,
  `walk`). eBay can hand page N as a replay of page 1, so the client's
  `walk()` and the caller's `scan()` both de-duplicate by `id`,
  first-wins — `walk()` reports `duplicates_dropped` per page,
  `scan()`'s timings report `kept` after the de-dup — pinned by three
  offline tests, one over `walk()` and two over `scan()`.
  `scripts/price_scan.py`, the asking-price-band recipe, is the wired
  reference caller and carries no fetch code of its own: it imports
  `EbayProvider`/`ProviderError` from the client and gets every row over
  HTTP. Measured 2026-12-14 at the reviewed head `5a61ce99`, one query
  (`tesla v100 32gb`, the same URL on both legs): provider fresh fetch
  2.22 s / 66 unique rows versus the Firecrawl route 4.43 s / 0 rows —
  eBay's SORRY page, returned as `success: true` (the self-hosted
  Firecrawl runs without a stealth proxy; that leg is that route's
  current state, not a proxy-enabled benchmark). The caller run: 120
  provider rows, 41 kept past the accessory drop-list, asking band min
  $313.39 / median $799.89 / max $900.34, exit 0; sold comps are
  login-gated and refused by design, and the script says so. Offline
  suite 243 tests, ruff 0.9.6 clean, GitHub Actions pytest green on
  3.11 and 3.12 at that head. Deployed the same day to the hermes VM
  (`/opt/firecrawl-ebay`): `deploy/install_systemd.sh` installs the
  client and the caller into the tree, while the unit's `ExecStart`
  still runs `ebay_provider.py` alone and imports neither, and
  `/health` answers `mock: false` (re-checked 2026-12-14; the same read
  then reported `status: degraded` on 13 consecutive eBay HTTP 429
  probes — upstream rate-limiting, not a defect in this PR). Not
  changed here, by design: the one live agent caller — the
  `product-price-monitor` skill's eBay step (the `mad-shopper` copy;
  the shared skill dir holds only `SKILL.md`) — still runs
  `firecrawl scrape`, and the `FIRECRAWL_API_URL` lines still point at
  Firecrawl. `docs/callers.md` carries the exact change for whoever
  owns those files, so eBay agent work reaches eBay the old way until
  that handoff lands. A new feature in its own repo, so per this file's
  header rule it opens the 1.1.0 line rather than joining 1.0.1.
  (Card `t_01f51176`; PR
  [elight/firecrawl-ebay#11](https://github.com/elight/firecrawl-ebay/pull/11),
  merged as `e3be7e203cea6227e94b9e8d4ad226485bf11c90` on 2026-12-14.)

## [1.0.1] — pending release

### Changed

- **The repo left automatic per-PR CI (Evan's ruling 2026-12-14, card
  t_7c616cfd).** `.woodpecker/gate.yaml` and `.woodpecker/nmm-suite.yaml` are
  deleted and pinned `house-deleted` in the divergence ledger; llmbox's CI
  poller dropped the repo from its watch list (elight/llmbox PR #402); the
  GitHub `woodpecker-gate-required` ruleset was removed. Every merge into
  `main` had been firing a ~2.5 h full-suite build on the box's one-at-a-time
  agent. The replacement gate is the reviewer attestation at the final head
  (tests-in-diff + reviewer-run `scripts/check` and targeted tests, evidence
  posted on the PR — wording of record: the fleet `software-lifecycle` skill's
  hermes-agent paragraph, mirrored in `docs/ops/deploy-runbook.md`), with the
  sum of changed tests run daily on direwolf and the full suite weekly on
  gozer. `deploy_gate`, the board's pr-hold, and worker prompts learned the
  attestation via `kanban.pr_hold.no_ci_repos` (PR #437); unlisted repos keep
  requiring real CI green unchanged.

### Fixed

- **Kanban card workers no longer sit hours on an approval nobody can
  answer.** A worker running a board card has no human attached to answer
  approval prompts, yet the approval gates handed the prompt to the
  gateway and waited the full approval timeout (4 h in the fleet config)
  anyway — one card froze 4 h on a write to its own protected instruction
  file (an `AGENTS.md`-class file), with the same wait lurking behind any
  dangerous terminal command or `execute_code` run from a card. No-human
  sessions now resolve instantly: the dangerous-command and `execute_code`
  gates obey `approvals.single_query_mode` (deny → immediate BLOCKED with
  the existing don't-retry-elsewhere advice; approve → auto-approve), and
  the protected-instruction-file gate stays blocked in BOTH modes — that
  injection guard is never auto-approved without a human. Chats, Discord
  ask-mode, and the API-server approval bridge keep their prompt and their
  full window, and `approvals.timeout` still only means how long a
  reachable human has. A parked worker's heartbeat now also carries an
  `approval_pending` flag and diagnostics show the active attempt's start,
  so a wedged card stops reading as healthy to dispatch and triage.
  (t_9f1b9c35, t_13f5c0a6)
- **Kanban: changelog-entry cards queue behind each other instead of
  racing for `CHANGELOG-elight.md`.** Every completed feature fires one
  changelog card, every one of those cards writes that single file, and
  `_fire` in `hermes_cli/kanban_db/changelog_prompt.py` filed the card
  straight into `ready` with no parent at all — the pre-merge blob holds
  no `link_tasks` call — so parallel cards opened parallel PRs off `main`
  into the same region of the same file. The board filed 30 of them on
  2026-12-14 alone; four of the entry PRs still open on 2026-12-16 report
  `CONFLICTING` against `main`, every one filed before this gate began
  gating. `_fire` now puts a fresh card behind every prompt card still
  open when it is filed: one `link_tasks` edge per older open card, oldest
  first by `created_at` with `rowid` breaking same-second ties, because
  two features closing in the same second is the race itself. It waits on
  all of them, not just the oldest — gating the single oldest would
  promote the rest together the moment it closed — and `link_tasks` walks
  the new card back from `ready` to `todo`, so it promotes on its own as
  the older cards close, with no human step. The gate is fail-soft like
  the rest of that seam: a refused edge (child already running, a cycle)
  logs a warning and leaves the filed card and the completion behind it
  untouched. Four cases pin it — a lone card gets no parent, a second
  serialises behind the open one, a third waits for both, and closing the
  lead promotes the next — and 16 passed in
  `tests/hermes_cli/test_kanban_changelog_prompt.py` at `origin/main` on
  2026-12-16. Production agrees: the card filed 90 s after the merge (this
  entry's own) arrived with no parent, the next filing 1 h 38 m later
  landed behind 19 open prompt cards, and all 29 prompt cards filed since
  sit in `todo` behind 19 to 40 older prompt cards. The lane is strictly
  serial now, and that is the price: one stalled entry card delays every
  card behind it — 40 prompt cards were open on 2026-12-16, the newest
  waiting on 39. (Card `t_ad761505`; PR
  [#423](https://github.com/elight/hermes-agent/pull/423), merged as
  `a03873de12ae114f691a63f016613411082a63c1` on 2026-12-14.)
- **Dashboard cron list: the `/api/cron/jobs` poll path got ~16x cheaper
  in-process and no longer re-reads every profile's `jobs.json` on every
  poll.** The all-profiles list re-read every installed profile's cron store
  on every poll (~6.5 polls/min fleet-wide; 19 profiles / 120 jobs measured
  489–718 ms of pure compute per sweep on the fleet host, 3.0 s mean / 9.2 s
  p95 in service behind the gateway, ~7 % of fleet service time). Each
  profile's list slice is now served from the shared dashboard response
  cache: a write this process made (create/update/pause/resume/remove/cancel/
  fire-failure) drops that profile's slice so the dashboard sees its own edit
  on the next poll; out-of-band writes (scheduler fires, the CLI) are seen the
  next poll once `jobs.json` settles; the ticker-heartbeat age in the list is
  still re-read on every poll, so the "scheduler stopped ticking" diagnostic
  never serves a stale age. The shared kill switch `HERMES_SESSION_LIST_
  CACHE_TTL_S=0` disables this fold along with the session-list siblings; the
  180 s TTL bounds same-tick write visibility and is a backstop, not the
  freshness design. (Card `t_e6386ba6`; issue 8989.)
- **Kanban: `link` no longer breaks the feature-tag rule that `create`
  enforces.** The feature tag (a short slug such as `changelog` that groups
  one feature's cards) arrived with PR #364 along with its rule: a new card
  inherits the tag its parents agree on, and parents that disagree are
  refused. `hermes kanban link` and the `kanban_link` tool, which add a
  parent to a card that already exists, applied neither half: an untagged
  card linked under a tagged parent stayed untagged, and a card already
  under an `alpha` parent could be linked under a `beta` parent — the
  exact parent set `create` refuses — without a word. `link` now runs the
  same rule over the child's parents, the new one included, before it
  writes: parents that disagree are refused with both tags named and
  nothing written (no edge, no tag, no event); an untagged child inherits
  the tag its parents agree on, and the `linked` event records
  `feature_inherited`; a child's own tag is never renamed. Two smaller
  gaps closed with it. The slug rule (must start with a letter or digit)
  was misstated in five places — the validator's error message and
  docstring, the `kanban_create` tool schema, the user-guide docs, and the
  triage specifier prompt — so a refused `_draft` was told `_` is allowed;
  the rule itself is unchanged. And the `kanban_list` tool gains the
  `feature` filter the CLI's `list --feature` already had, with `feature`
  on every row. Measured on throwaway boards: the pre-merge code accepts
  the `beta` link (child left under both parents) and leaves the untagged
  child untagged; main refuses the first with parents, tag, and event
  count unchanged, and tags the second `alpha`. Triage decomposition's
  sibling edges got the same rule separately (PR #403). (Cards
  `t_23b58d2f` and `t_182eb2a6`; PR
  [#382](https://github.com/elight/hermes-agent/pull/382), merged as
  `df9c0e3996939d6fa5f88f0db62dc6928cf49de5` on 2026-12-14.)
- **Desktop: a watched kanban worker chat opens as a read-only transcript
  instead of a "Couldn't open this session" retry storm.** While the board's
  dispatcher runs a worker chat, the server refuses to open that chat as a
  writable session — only the dispatcher may write, and that guard is
  unchanged (it keys on the stored session's provenance, so the refusal
  holds even after the run ends). Previously every gateway reconnection
  re-sent the doomed open request for every watched tile: measured at about
  171 refusals in 85 minutes, with nothing learned between attempts. Now the
  first refusal opens the stored transcript read-only with an explanation
  (to continue the work, retry or unblock the card on the board), and later
  reconnections refresh the transcript over the read-only path instead of
  re-attempting the refused call. An explicit reopen still probes for a live
  session once. (Card `t_703a9069`; PR
  [#394](https://github.com/elight/hermes-agent/pull/394), merged as
  `23d1eb90b2c455dc2f8c8f361133622c9ab9ec8e` on 2026-12-13.)
- **Skills: the "Eastern time in prose" outbound rule now ships from the
  repo.** The live (hotland) copy of `skills/humanize-outbound-messages`
  required that times in prose carry Eastern time, converted from logged UTC
  with the zone named, never bare UTC; a verbatim-quoted log line keeps its
  logged zone. The repo copy never received the rule (hotland drift), so
  boxes that take their skills from the repo silently lacked it. The rule is
  now carried into the repo and the skill's always-on list grows from three
  rules to four (`skills/humanize-outbound-messages` 0.3.0 → 0.3.1). (Card
  `t_d836b36e`; PR
  [elight/hermes-reconciler#85](https://github.com/elight/hermes-reconciler/pull/85),
  merged as `b67027a323b0193cda762c7e776b0d674f5755a8` on 2026-12-14.)
- **Skills: the humanize-outbound doctrine that only a stale PR's copy still
  carried is folded into the repo, and the live copy now matches the repo
  byte-for-byte.** Six standing sections of `skills/humanize-outbound-messages`
  ("The pass is silent", "Break silence on long tool runs", "Close every
  message before you close the turn", "Voice is not the target", "Cite
  tickets for humans", "Filing the rule itself") plus two shared-procedure
  lines lived only in the stale blob of an open pull request (#45); the repo
  copy never had them. The cost was paid once: the 2026-12-11 skill rebuild
  reconstructed the hook from the wiki page's short prose and dropped five
  sections (measured in the doctrine review on card `t_aa5ce855`). The
  sections are now in the repo (skill 0.2.0 → 0.3.0; a seventh candidate
  section was reviewed and ruled dead), the live (hotland) copy is landed to
  the repo's 0.3.1 blob byte-for-byte with zero deletions outside the
  declared fold (dated `.bak` kept for rollback), the wiki doctrine page is
  re-synced so hook and page agree (elight/llmbox-wiki `221697d`), and PR #45
  is closed with its disposition recorded: the humanize leg was rescued by
  the fold and deliberately not merged; its requests-room leg waits for
  separate evaluation. (Card `t_079ec4cd`; PR
  [elight/hermes-reconciler#80](https://github.com/elight/hermes-reconciler/pull/80),
  merged as `04f1fbc371ac654360e3fca00e4fb553ca2477dd` on 2026-12-13; live
  land, wiki sync, and the #45 disposition executed 2026-12-14. The hook's
  fourth standing rule — Eastern time in prose — carries its own entry in
  this section.)
- **`hermes update` refuses a dirty install checkout instead of quietly
  autostashing it.** `updates.non_interactive_local_changes` now defaults to
  `refuse` (was `stash`). A non-interactive update (gateway, desktop — no
  TTY) that finds local edits aborts before anything moves: exit 1, no
  stash entry created, receipt stop class `dirty_checkout_refused`. The
  message lists the dirty paths (up to 15, the tail collapsed to a count)
  and names the canonical clone where the edits belong —
  `~/repos/<org>/<repo>` derived from the checkout's `origin` remote, with
  generic wording when origin cannot be read. The old autostash ferried
  hot-patches made inside the running install onto every later deploy,
  silently. Opt-outs are unchanged: config `"stash"` or `"discard"`, or
  `--keep-stash` for one run (it outranks the policy); interactive
  terminals still ask. A new test pins the refusal (empty config, explicit
  refuse, `--keep-stash` opt-back); the autostash/target-identity suite
  family now pins stash mode in its shared fixture, because it tests stash
  semantics, not the default. Docs follow the behaviour:
  `docs/ops/deploy-runbook.md`, the config default comment, and the
  dashboard settings schema now state the live checkout is a deploy target
  and never an editing surface — changes belong in the canonical clone.
  (Card `t_2a9952c2`; PR
  [#390](https://github.com/elight/hermes-agent/pull/390), merged as
  `ea6e9cf5d04714759bea16f80b7ac9f7ca73ff94` on 2026-12-13.)

- **Watchdogs: a lost Matrix-liveness state file no longer silences the
  next outage card.** The liveness watchdog names each outage card's alert
  key from a counter in its own state file (`matrix-liveness-down`, then
  `-r2`, `-r3`...). When that file was lost or torn the counter reset to 0,
  the next outage asked for the bare key, and that key was still held on
  the board by the old outage's card — done or archived, and `alertcards`
  counts a closed card as "already carded". Nothing was filed, and the job
  delivers locally, so the `[HELD] … already carded — no re-mint` line it
  printed reached nobody: a silent-outage class. The filing key is now
  picked with the board as truth (elight/ops-scripts): intact state floors
  the walk at `ep_n` (a repeat outage files `-rN` beside the still-open old
  card), lost or torn state walks from 0, rotates past keys held by
  resolved cards, adopts a key held by an unresolved one (that card IS
  this episode — attested DOWN-again comment instead of a twin), and files
  on the first free key; `ep_n` is set from the slot landed on, the walk is
  capped at 64 slots, and an unreadable board falls back to the old floor
  key with `alertcards`' `[UNVERIFIED]` line announcing. The walk is the
  shape already reviewed on the sibling watcher `llmbox_models_watch.py`
  (`t_2b74f6fa`), so the two watchers stay alike. Acceptance measured:
  torn state plus a seeded done card on the bare key now files `-r2` —
  red on the pre-fix bytes, which print the blackout verbatim (exactly 12
  new-assertion failures, zero unrelated), and 61/61 green at head; merged
  and deployed the same evening, live bytes cmp-identical to `origin/main`
  and the watchdog ticking ok-200 on them as of 2026-12-14. (Card
  `t_73e5a9ab`; PR
  [elight/ops-scripts#74](https://github.com/elight/ops-scripts/pull/74),
  merged as `e0dc963c0a08c841183ddc1f7ceb4e61c9c6a7aa` on 2026-12-13.)

- **Move tooling: `config_keys()` reads the `config_defaults` package and
  fails loudly on empty instead of returning nothing.** The move/rewrite
  helpers' config-key guard was blind: `scripts/move/renames.py` globbed
  `*hermes_cli/config_defaults.py` — a flat file that no longer exists since
  the defaults became a package — so `config_keys()` matched nothing and
  returned an empty set with no error, silently dropping the guard in
  `rewrite_docs.py`, `rewrite_imports.py`, and `rewrite_toml.py`. It now
  parses `hermes_cli/config_defaults/__init__.py` by AST only (never
  importing `hermes_cli`; the tool reads arbitrary checkouts), resolves
  bare-Name values (`DASHBOARD_DEFAULTS`, `UPDATES_DEFAULTS`,
  `VOICE_DEFAULTS`) through their defining modules via absolute
  from-imports, and expands `**_aux(...)` spreads through the factory's own
  AST. A missing source or an empty key set raises `SystemExit` naming the
  paths tried — the silent fallback was the bug. Parity with the runtime
  walk is exact: AST 1145 == runtime 1145 dotted keys, both set differences
  empty (re-measured at review). A new fixture-repo test pins the package
  layout and the raise — 4 passed at head, 4 failed seen first on the old
  code; the existing move tests (3+1+2) still pass per-file. (Card
  `t_8fe6583c`; PR
  [#404](https://github.com/elight/hermes-agent/pull/404), merged as
  `0afd519a9cc9d322bf535901c7bff7b15d944cdb` on 2026-12-13.)
- **Matrix sends wear the caller's identity.** Hand-authored Matrix
  replies from non-default profiles went out under the shared backup
  login (@hermes) instead of the sender's own account. Evan's approval
  protocol reads the sender of each reply (his 👍 plus the requester's
  own ❓ removal), so approvals broke — it fired for real in the
  REQUESTS room on 2026-12-12 (two @hermes-wearing replies from
  another profile confirmed at the homeserver). New
  `shared-scripts/profile_matrix_send.py` sends, reacts and redacts
  using the calling profile's own token only: it refuses the shared
  `~/.hermes/.env` login for non-default callers (no fallback, and
  `--profile` relabeling is refused too), verifies `/whoami` against
  that file's `MATRIX_USER_ID` before posting, and audits every
  attempt — failures included — to
  `~/.hermes/state/matrix-sends.jsonl`. The 6-check suite is
  mutation-checked: restoring the old shared-login fallback turns 3
  of the 6 checks red (re-measured at the merge blob). Shared skills
  `matrix-requests-thread-ops` and `notify-evan-matrix` go to v0.2.0:
  their "any member token works" invitation is replaced by
  send-as-yourself. (Card `t_4a216c7b`; PR
  [elight/hermes-reconciler#81](https://github.com/elight/hermes-reconciler/pull/81),
  merged as `4e17893758106038a1c9d463e562115aa4fe98cd` on 2026-12-14.)
- **Gateway: one routing-index save no longer wipes and rebuilds every row
  while holding the writer lock.** Saving the routing index deleted its whole
  scope (`DELETE FROM gateway_routing WHERE scope=?`) and re-inserted every
  entry inside the one in-process writer mutex that every other gateway write
  waits on. The live sessions scope holds 12,922 rows carrying 16.6 MB of entry
  JSON (read-only census, 2026-12-14), so a save that changed one route paid
  for all of them. The retained gateway logs attribute the writer mutex to
  `replace_routing_entries` 22 times between 2026-12-13 03:56Z (oldest
  retained line) and 2026-12-14 10:17Z: holds of 5.3 s to 422.4 s, the worst a
  run of 12 warnings from 05:33:40Z to 05:40:25Z on one holder thread whose
  elapsed value climbs on every line — one save holding the writer for 7+
  minutes. The starved writers on those lines are
  `coordination:SQLiteCoordinationRepository.sweep_orphaned_completions` (21
  of 22) and `sessions:touch_session_activity` at the 0.5 s activity patience
  (1). The counts are a floor: the warning is rate-limited to one per 30 s per
  database. The save is now differential inside the same single transaction — a
  fixed handful of set statements over JSON batches. It deletes only keys the
  save omits or the retirement predicate takes, and upserts with
  `ON CONFLICT(scope, session_key) DO UPDATE SET entry_json =
  excluded.entry_json, updated_at = excluded.updated_at WHERE
  gateway_routing.entry_json IS NOT excluded.entry_json`, so an unchanged
  route keeps its row and its stamp. The return value (the refused-repoint
  set) is unchanged. Cherry-picked from upstream with authorship preserved —
  `6483a42e3b` and `0ceea304fd` (LIEGU0317), `358c56146d` (Teknium), all
  ancestors of `upstream/main` — for upstream issue
  [NousResearch/hermes-agent#167938](https://github.com/NousResearch/hermes-agent/issues/167938),
  still OPEN. Measured by the reviewer on a production-shaped index (12,000
  routes × 1.28 KB, CPU-bound sibling threads, a waiter writing at the 0.5 s
  patience): pre-fix the save took 205.81 s, restamped 12,000 of 12,000 rows,
  refused 738 of 742 waiter writes and logged 7 holder warnings; post-fix
  1.13 s, 1 row restamped, 0 warnings. Its three regression files
  (`tests/persistence_sqlite/gateway/test_routing_replace_{delta,diff,scale}.py`)
  were 3 failed / 3 passed on the pre-fix base and are 6/6 green on `main` at
  entry time — both runs the reviewer's. Deployed to production 2026-12-14
  11:32:36 UTC (gateway unit restart, live checkout at the merge sha). This is
  not the whole cliff: a steady-state save still holds the writer mutex
  0.34–0.75 s idle and 1.58–1.83 s at 12k routes under CPU load (measured on
  the shipped code the same day; the accept note sits in
  `persistence/sqlite/gateway/routing.py`), so a heartbeat can still rarely
  give up and retry. Zero holder lines naming this function in the 5 h 18 min
  since the deploy (to 2026-12-14 16:50 UTC) — weak evidence on its own, since
  the pre-fix storms were episodic and a clean 15 h 53 min gap sits inside the
  same retained logs. (Card `t_a02fffcd`; PR
  [#375](https://github.com/elight/hermes-agent/pull/375), merged as
  `e2c572e619860156e2922100c4d9416d3a186efb` on 2026-12-14.)
- **Gateway routing save: a whole-index save no longer rewrites and
  fsyncs the ~19.6 MB `sessions.json` mirror when the mirror already
  holds exactly those bytes.** Every whole-index save of the routing
  index also rewrote and fsynced the ENTIRE legacy JSON mirror — even a
  save whose document was byte-identical, e.g. an empty diff. On the
  fleet host that is a 19,610,297-byte atomic write + fsync per save
  (`~/.hermes/sessions/sessions.json`, measured 2026-12-15; behind it
  12,451 sessions-scope rows / 15,924,502 bytes of `entry_json` in
  state.db, same instant). The save now digests the exact mirror
  document (sha256 over canonical JSON: sorted keys, compact
  separators) and compares it with the digest recorded after the last
  successful atomic write; equal means no mirror write at all. The
  state.db-failed fallback is untouched — there the mirror is the only
  durable copy, so it always rewrites in full and its failure still
  raises; a mirror failure after a committed DB write stays log-only.
  The recorded digest is invalidated when retired-route stripping
  rewrites the mirror, and an exists-guard re-creates an externally
  deleted file. Honest residuals: a no-op save still pays one
  serialization + digest of the whole index (what is eliminated is the
  multi-MB write + fsync), a content-changing save still costs exactly
  one full rewrite (unavoidable for a single-file mirror), and the
  digest is process-local, so an external writer can leave the mirror
  stale until the next content change — harmless, because state.db is
  the primary store and sessions.json is only the pre-migration
  fallback readers probe after it (`gateway/mirror.py:79`). Pinned by
  `tests/gateway/test_sessions_json_mirror_gate.py` (7 legs: 7/7 green
  at current main; swapping the pre-fix module back in reddens exactly
  the two skip-pinning legs — re-measured for this entry). Retiring the
  mirror entirely (upstream issue NousResearch/hermes-agent#167938,
  recommendation 2 — OPEN at entry time) stays the existing
  `gateway.write_sessions_json` knob: a durability call on Evan's desk,
  deliberately not shipped here. (Card `t_e3f92064`; PR
  [#415](https://github.com/elight/hermes-agent/pull/415), merged as
  `44f14d883918eb9d7b290b473db5970162a9e8a9` on 2026-12-14.)

- **PR↔card mapping: an open PR no live card owns now pages daily
  instead of going orphaned in silence.** Nothing checked that every
  open PR we authored still had a live kanban card behind it; when the
  owning card closed first, the PR's review, deploy and QA legs lost
  their owner with no signal. A read-only audit tool now answers it
  daily: it opens every `~/.hermes/kanban/boards/*/kanban.db` as a
  `mode=ro` URI (no board write path, no GitHub mutation), fetches
  `gh search prs --author=@me --state=open`, and reports two defect
  classes: **flag A** — an open PR no live card (any status except
  done/archived) references; **flag B** — an open PR only dead cards
  reference, the card closed while the PR stayed open. A (board, task)
  JSON cache makes warm runs rescan only what changed (measured
  2026-12-13 over 15 boards: cold 9.8 s board scan + 4.6 s gh fetch vs
  warm 0.31–0.55 s, cold and warm flag sets identical: 11 flag A / 13
  flag B). Reference matching counts `github.com/<owner>/<repo>/pull/<n>`
  URLs and `<repo>#<n>`; a bare `#<n>` within ~120 chars of a repo name
  is a weak hit, one with no repo nearby never counts — the skill
  records number-only matching hiding true flag-B rows under ~17k false
  links — and one text unit naming 8 or more distinct PR numbers is
  skipped as a pasted report (the first run proved it: a pasted flag
  list turned 22 flagged rows into a false 0/0 clean). Exit codes: 1
  when flag A is non-empty, 2 when the audit itself is broken, flag B
  alone exits 0 — a human queue, not a broken-pipeline alarm. Shared
  skill `pr-card-mapping` carries the doctrine that makes the match
  cheap: `Card: t_<id>` as its own line in the PR body, the full PR URL
  commented on the card in the same session that opened the PR; the
  shell door `pr-card-audit` runs the tool from any profile. Wiring on
  pm: script-only cron job `pr-card-audit-daily`, daily 08:20 ET,
  delivers to the ALERTS Matrix room — "Exit 1 pages new orphans; exit 2
  pages a dead audit" (page-once baseline per PR, flag B digest-only);
  the first scheduled run (2026-12-14) paged 2 new flag-A orphans and
  re-paged none of the 11 known (recorded on card `t_71278f34`). Two
  delivery legs of its own: per-board `flag_b_prs` counted dead-card
  rows instead of distinct PRs (a tuple-vs-list membership guard that
  can never fire — the line read "5" for 3 stale PRs), fixed with check
  30 pinning it; and pm's job script wraps its top-level import so a
  missing or broken shared copy pages as exit 2 with the reason as the
  first stdout line instead of an empty rc=1 (box-side file by the
  card's own terms, no PR). Known blind spot: a run summary edited into
  an already-ended run is invisible to warm scans — the skill
  prescribes a weekly `--full` pass. (Cards `t_d565a6e0`, `t_86691868`,
  `t_eac801c5`, `t_71278f34`, `t_a76dd89e`; PRs
  [elight/hermes-reconciler#84](https://github.com/elight/hermes-reconciler/pull/84),
  merged as `f6350baa0e7912cece446a5fffa755e7779bff3c` on 2026-12-13;
  [elight/hermes-reconciler#87](https://github.com/elight/hermes-reconciler/pull/87),
  merged as `03b21e4c03645bd9fed3203f8c693bebcac264a3` on 2026-12-14; and
  [elight/hermes-reconciler#86](https://github.com/elight/hermes-reconciler/pull/86),
  merged as `353cd319fdbb5e99ed3a03f834c418ccc1a7e8b4` on 2026-12-14.)

### Docs

- **Fork-sync names the upstream release machinery and CI robots dormant: do
  not run them.** `docs/fork-sync.md` now lists the upstream-owned code this
  fork keeps but never runs: `scripts/release.py`,
  `scripts/render-builds-table.py`, `scripts/releases/`, and the six
  GitHub-robot helpers upstream's deleted workflows used to call —
  `skills_index_watchdog_issue.py`, `skills_index_probe.py`,
  `catalog_dead_repos.py`, `live_comment.py`, `pr_diff_report.py`, and
  `build_skills_index.py` — along with the tests of those scripts,
  `tests/install/e2e-assets/red-tracker.mjs`, and
  `website/docs/developer-guide/stable-releases.md`. The Woodpecker gate
  never invokes those six and the GitHub Actions workflows that used to are
  house-deleted here; the gate does reach eight other `scripts/ci/` checkers
  through `scripts/check`, so the dormancy is those named tools, not the
  directory. Yet `scripts/release.py` still works well enough to do damage:
  it demands an explicit `--remote`, and either answer ends badly. With
  `origin` it pushes the release tag and creates a draft release on
  `elight/hermes-agent` via `gh release create`, then fails when it
  dispatches `stable-release.yml` — a workflow this fork deleted
  (`origin/main` has no `.github/workflows/` at all); with `upstream` it does
  the same to NousResearch's repository. They stay in the tree on purpose:
  upstream churns those paths hard — in the 60 days to
  2026-12-13, 163 commits touched `scripts/releases/`, more than 340 touched
  `scripts/ci/`, and 139 touched the release tests — so deleting them would
  turn every upstream merge into delete/modify conflicts. The doc states the
  rule plainly: this fork does not publish releases — `main` is production,
  and installs take updates from `main` via `hermes update` — and the stale
  workflow names inside those scripts stay exactly as upstream wrote them.
  (Card `t_1db2eb8c`; PR
  [#399](https://github.com/elight/hermes-agent/pull/399), merged as
  `bca3092ed66f07afc00c50b2b355ef7cbe755387` on 2026-12-13.)
