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

### Fixed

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
