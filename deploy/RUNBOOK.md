# RUNBOOK — the test Hermes (:10119), its deploy loop, and the QA gateway

Scope: the **test** Hermes instance on this VM and the `deploy/` tooling that
rebuilds it. Production is not described here on purpose; see "Never touch"
below. The test env exists so the ship rule has a real step 3: branch -> review
-> **deploy the branch here** -> QA -> merge main -> deploy production. The
process behind those last arrows — rolling the fork's `main` forward onto a new
upstream release and deploying the result — is owned by
[`docs/upstream-roll-forward.md`](../docs/upstream-roll-forward.md). This
document stays on test-env mechanics; it does not duplicate that process.

## The pieces

| Thing | Where |
|---|---|
| Canonical clone | `/home/claude/repos/elight/hermes-agent` (shared; never a deploy target; measured 2026-12-03 UTC: `origin` = the elight fork, `upstream` = NousResearch) |
| Test checkout | `/home/claude/work/hermes-agent-test` — a git **worktree** of the canonical clone, detached at the deployed ref |
| Systemd user unit | `hermes-test-serve.service`, versioned at `deploy/systemd/hermes-test-serve.service`; `deploy-test.sh` installs it |
| Listener | `127.0.0.1:10119` — loopback only |
| Front door | `https://llmbox.tail291e4.ts.net:10119` (llmbox `tailscale serve` → ssh tunnel → this VM's loopback) |
| Profile | `hermes-test` (`~/.hermes/profiles/hermes-test/`: `config.yaml` + `.env`) |
| Deploy script | `deploy/deploy-test.sh` (in the checkout; self-heals a copy to `~/.hermes/bin/deploy-test.sh`) |
| Soak probe | `deploy/soak-probe.sh` (self-heals a copy next to the deploy script; cron runs that copy) |
| Soak pin | `SOAK.json` + `SOAK.log` at the test-checkout root (untracked; written by the deploy, read by the probe) |
| QA machine | `deploy/qa_gateway.py` (in the checkout) |
| Dashboard SPA | `hermes_cli/web_dist/` (build output, gitignored) |
| Webapp bundle | `apps/desktop/dist-webapp/` (build output, gitignored) |
| Model-list daemon | `hermes-modeld.service` — see "hermes-modeld" below; host-local, outside the deploy loop |

The test checkout is a worktree, not a clone, on purpose: a clone of this repo
costs 2–5 GB and this VM's disk runs at 99%. A worktree shares the canonical
clone's object store and costs only its working files.

### Never touch from anything in this program

- `https://…:9119` and `hermes-serve.service` — production backend + dashboard (default profile).
- `hermes-webui.service` (:9120).
- `/home/claude/.hermes/config.yaml` and `~/.hermes/.env` — the default profile's config/secrets.
- `/home/claude/.hermes/hermes-agent` — production's checkout. `deploy-test.sh` refuses it explicitly.
- `/home/claude/repos/elight/hermes-agent` — the canonical clone's own checkout,
  shared by every worktree on the box. `deploy-test.sh` refuses it too; it only
  ever runs `git worktree add` there.

## Deploy loop

```bash
cd /home/claude/work/hermes-agent-test
deploy/deploy-test.sh                          # deploys the fork's main (the default)
BRANCH=some/branch deploy/deploy-test.sh       # deploys a branch under test (ship-rule step 3)
REF=some-name deploy/deploy-test.sh            # branch OR tag ($BRANCH still works; REF wins if both)
REF=elight-stable-2026.11.1 CARD=t_xxxx deploy/deploy-test.sh   # soak-pin a release tag
```

Before this tooling lands on `main`, bootstrap from the self-healed copy (it
survives the reset because it is untracked):

```bash
/home/claude/.hermes/bin/deploy-test.sh BRANCH=some/branch
```

What it does, every run:

1. Creates the test worktree from the canonical clone if it does not exist,
   then resolves `$REF` (or `$BRANCH`; default `main`; the fork is `origin` in
   the canonical clone). `ls-remote` decides the kind: a tag is fetched with
   `git fetch --no-tags --force origin refs/tags/<ref>:refs/tags/<ref>` and
   detached at its `^{commit}`; a branch uses the head-refspec path
   (`refs/remotes/…`). A name that is *both* a branch and a tag is refused as
   ambiguous, and the branch path never runs for a tag.
2. Re-lock locally if `uv lock --check` fails (see "Known conditions").
3. `scripts/run-in-hermes-env bash -c 'pnpm install --frozen-lockfile'`.
4. `pnpm --dir web run build` → `hermes_cli/web_dist/` — **the dashboard SPA the
   :10119 UI is served from**.
5. `npm --prefix apps/desktop run build:webapp` → `apps/desktop/dist-webapp` —
   the **desktop webapp bundle**. It is *not* what the :10119 dashboard serves:
   `dist-webapp` is served by the **gateway's** Webapp listener
   (`hermes_cli/gateway/webapp_listener`, a separate surface). Both are built
   here so a QA card can exercise either.
6. Installs `deploy/systemd/hermes-test-serve.service` over
   `~/.config/systemd/user/` when it differs, then `daemon-reload`.
7. `systemctl --user restart hermes-test-serve`, then polls
   `http://127.0.0.1:10119/api/health` until it returns 200 (`HEALTH_TIMEOUT`,
   default 180 s).
8. Prints the deployed commit sha and subject.
9. Rewrites `SOAK.json` at the checkout root — see "Soak pinning" below.

Escape hatches: `SKIP_FRONTEND=1` (restart only — the builds are the slow
part), `REF=… CARD=… REPO_DIR=… HEALTH_TIMEOUT=… INSTALL_UNIT=0`. The unit name and
the port are *not* overridable in practice: the script fails closed on anything
but `hermes-test-serve` and `:10119`, refuses production's checkout, the
canonical clone, and any `$REPO_DIR` that is not a worktree of the canonical
clone, so it can never restart a production unit or deploy over anything else.

### Why the unit is what it is

```
hermes-test-serve.service:
  run-in-hermes-env …/hermes-agent-test/hermes --profile hermes-test dashboard \
      --isolated --skip-build --host 127.0.0.1 --port 10119
  Environment=HERMES_HOME=/home/claude/.hermes/profiles/hermes-test
  Environment=HERMES_DASHBOARD_PUBLIC_URL=https://llmbox.tail291e4.ts.net:10119
```

- `--profile hermes-test` — the test profile's own `config.yaml`/`.env`.
- `HERMES_HOME` — **required**, pinned to the test profile's home. Run from a
  source checkout the resolved default home drifts to the checkout's own dev
  home (`<checkout>/.hermes`), and the launch would pick up the wrong profile's
  config. Pin it and nothing falls through to the default profile.
- `--isolated` — **required**. Without it, `hermes -p <name> dashboard` routes
  the launch to the machine-level dashboard (`main_dashboard.py`,
  `_route_named_profile_dashboard`): same process, default profile's config,
  production's auth block. `--isolated` runs a dedicated per-profile server.
- `--skip-build` — the unit serves what is on disk; the deploy loop does the
  building. It will refuse to start with no `hermes_cli/web_dist/index.html`.
- `HERMES_DASHBOARD_PUBLIC_URL` — declares the tailnet hostname so the
  DNS-rebinding Host check accepts it, and engages the auth gate (a declared
  public URL always does). The gate is answered by the bundled `basic`
  provider, whose credentials come from the test profile's `.env`
  (`HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `_PASSWORD` / `_SECRET`). Nothing
  production-shaped is used or needed.
- `HERMES_DASHBOARD_SESSION_TOKEN` is deliberately **not** set — it would
  disable the auth gate, and QA needs the gate engaged.
- Test env vars live only on this unit's `Environment=` lines, never in
  `~/.config/environment.d/`: the systemd user manager applies that directory
  to EVERY user unit, production included.

## Soak pinning and the daily probe (SOAK.json / soak-probe.sh)

The fork release process (llmbox-wiki `hermes-agent-fork-release-process.md`)
soaks a release candidate on THIS slot for 3 calendar days before it may go to
production. The mechanics:

- **Pin.** `REF=elight-stable-YYYY.MM.N CARD=t_xxxx deploy-test.sh` deploys the
  tag and writes `/home/claude/work/hermes-agent-test/SOAK.json`:
  `{ref, kind, ref_kind, commit, deployed_at, card, nrestarts, last_probe_at,
  last_result}`. `kind` is `soak` for an `elight-stable-*` tag and `branch` or
  `tag` otherwise. **Every** deploy rewrites the file — what the slot holds and
  what the file says can never disagree. `nrestarts`/`last_probe_*` are the
  probe's counters; a deploy resets them because it restarts the unit on
  purpose.
- **Probe.** `deploy/soak-probe.sh` prints exactly one line and exits non-zero
  on FAIL:
  `soak: idle idle_days=N` (no SOAK.json — nothing pinned; not a failure,
  exit 0; N counts the idle probes already in `SOAK.log` since the last
  PASS/FAIL, so a slot that has held nothing for a week reads `idle_days=6`
  on day seven) | `soak: PASS …` | `soak: FAIL … reasons=[…]`. Checks: unit
  active; `/api/health` == 200 on 127.0.0.1:10119; `git rev-parse HEAD` ==
  the pinned commit; `NRestarts` unchanged since the last probe (first probe
  after a deploy only records the baseline); and new err-or-worse journal
  lines for the unit since the last probe — more than `ERR_LIMIT` (default
  10) fails. Every verdict — idle included — is appended to `SOAK.log` with
  a UTC stamp, so the log has no silent gap; only a pinned probe (PASS/FAIL)
  records its counters back into `SOAK.json`, which a deploy owns. The probe
  NEVER restarts or redeploys anything.
- **Schedule.** hermes cron job `hermes-test-soak-probe` on the
  **principal-engineer** profile, daily ~06:00 `America/New_York`, `--no-agent`
  (the script IS the job — zero LLM cost), `--deliver local`. It runs the
  self-installed copy at `~/.hermes/bin/soak-probe.sh`, which
  every deploy refreshes. 3 consecutive PASS days pin the release candidate;
  the verdict itself is a human/principal call reading `SOAK.log`, not a
  property of this file.
- **On FAIL** the cron run books a failure and `SOAK.log` carries the reasons.
  Diagnose with `journalctl --user -u hermes-test-serve -p err --since
  <last_probe_at>`. A soak that fails is not silently re-pinned: the release
  candidate is dead, cut or pick the next one (rollback = deploy the previous
  `elight-stable-*` with the same script).

## QA gateway (`deploy/qa_gateway.py`)

Stdlib + `websockets`, no privileged access, no writes. Run it inside the
checkout's environment so the WebSocket library comes from the same env the
server uses. The `cd` below is load-bearing: `run-in-hermes-env` composes the
environment for the *current* checkout, so invoking it by absolute path from
any other cwd fails with "the 'websockets' package is required":

```bash
cd /home/claude/work/hermes-agent-test
scripts/run-in-hermes-env python deploy/qa_gateway.py ticket
scripts/run-in-hermes-env python deploy/qa_gateway.py open
scripts/run-in-hermes-env python deploy/qa_gateway.py phases --cycles 20
scripts/run-in-hermes-env python deploy/qa_gateway.py phases --cycles 20 --json
# from anywhere on the tailnet (Evan's laptop, a QA VM):
scripts/run-in-hermes-env python deploy/qa_gateway.py \
    --base-url https://llmbox.tail291e4.ts.net:10119 phases --cycles 20
```

- Signs in with `POST /auth/password-login` (provider `basic`), then uses the
  session cookie for `POST /api/webapp/socket-ticket` and `POST /api/auth/ws-ticket`.
- Credentials come from `~/.hermes/profiles/hermes-test/.env` (override with
  `--env-file`); environment variables of the same name win. They are never
  passed on the command line and never live in this repo.
- Tickets: `POST /api/webapp/socket-ticket` exists only on a surface whose
  `SurfacePolicy` sets `gateway_ticket` (the gateway's Webapp listener,
  `hermes webapp`). This dashboard answers 404 there, so `open`/`phases` mint
  with `POST /api/auth/ws-ticket` — the dashboard SPA's own path — and every
  report names the source it used. `ticket` times both endpoints and shows which
  one this surface serves.
- `phases` closes and re-dials `/api/ws` N times and prints, per cycle, the phase
  table named after the client-side schema in
  `apps/desktop/src/store/desktop-metrics.ts` (C1):
  `detect_ms pre_ipc_ms dial_ms ready_ms replay_barrier_ms usable_ms`, plus p50/p95.
  A gateway-side driver can only observe part of that schema, and says so in its
  output: `detect_ms` is 0.0 by construction (this driver closes the socket
  itself) and `replay_barrier_ms` is n/a (there is no client replay to wait
  behind). Both columns are filled by C1's client instrumentation.

## Verification checklist (test instance only)

```bash
systemctl --user status hermes-test-serve --no-pager     # active (running)
curl -sw '%{http_code}\n' -o /dev/null http://127.0.0.1:10119/api/health   # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://llmbox.tail291e4.ts.net:10119/api/health  # 200
git -C /home/claude/repos/elight/hermes-agent worktree list  # /home/claude/work/hermes-agent-test appears
deploy/deploy-test.sh && deploy/deploy-test.sh           # 0 twice, sha printed each time
```

`/api/health` is on the shared public-paths allowlist, so it answers 200 behind
the auth gate — it is the only endpoint to trust for liveness. Everything else
under `/api/` redirects to the login without a session cookie.

## Known conditions

- **The test profile was deleted, not merely stopped, in October 2026.**
  `hermes profile delete hermes-test` left a tombstone at
  `~/.hermes/profiles/.deleted/hermes-test`; a tombstoned profile resolves as
  "does not exist". `hermes profile create hermes-test` clears the tombstone
  and re-seeds `config.yaml`. Two traps, both observed: a running production
  multiplexer gateway rescans `profiles/` and ADOPTS a new profile within ~30 s
  (opt the test profile out with `gateway.standalone: true` in its
  `config.yaml`), and `profile create` silently COPIES the source profile's API
  keys and `auth.json` — inventory the new profile and strip what QA does not
  need. Never `rm` a profile directory: `cron/jobs.json` and `plugins/` live there.
- **`uv lock --check` fails on this VM.** The pinned uv (0.13.5) cannot vouch
  for the checked-in `uv.lock` here (the offline check cannot fetch a
  git-pinned dependency, and the online check reports the lock needs updating),
  in this checkout *and* in production's. `deploy-test.sh` re-locks locally when
  the check fails; the regenerated `uv.lock` stays local and is never committed
  or pushed. If the lock is fixed upstream, the step becomes a no-op.
- **First run in a fresh worktree needs the environment once**:
  `bash setup-hermes.sh --runtime-only` in the checkout (stages uv/python/node
  tooling and the venv). `run-in-hermes-env` re-syncs automatically when the
  environment no longer matches its inputs; the unit's first start after a
  fresh worktree may sit in that sync for a minute — `HEALTH_TIMEOUT` covers it.
- **npm/pnpm egress**: node/npm/pnpm come from the pm tool store
  (`~/.hermes/tools/…`) via `run-in-hermes-env`, and the npm registry is
  reachable from this VM. Production's `--skip-build` history explains why the
  unit itself never builds: cross-building was once the only way to get a dist
  here, and keeping builds out of the unit keeps a broken front-end from taking
  the listener down.
- **Disk pressure.** This VM has run at 99%; that is why the test checkout is a
  worktree (shared object store) instead of a clone, and why nothing in this
  program makes a second clone.
- **Canonical-clone move (2026-11-29) and the test-slot drift it exposed
  (measured 2026-12-03 ~23:05 UTC).** The canonical clone lives at
  `/home/claude/repos/elight/hermes-agent`; the pre-move path
  `/home/claude/work/hermes-agent` no longer exists, and every copy of it in
  `deploy/` was corrected 2026-12-03 (card t_704fb54c). Two hazards from that
  period, both since closed (kept here as history): the test checkout's HEAD
  sat on an orphaned branch `ship3-main` that has **no commits**, so
  `git -C /home/claude/work/hermes-agent-test rev-parse HEAD` echoed the
  literal string `HEAD` instead of a sha and the probe's head check failed as
  `head=HEAD != pinned …` (see `SOAK.log`, 2026-12-03T11:00:52Z) — cleared by
  a later `deploy-test.sh` run, which detaches HEAD at the deployed ref; and
  `~/.hermes/tools/test-deploy/` was swept — `hermes pm gc` rmtree's every dir
  under the pm store that `facts.json` does not record, and these untracked
  copies never are (cards t_b0414488, t_e921904e). The resident script copies
  therefore live flat in `~/.hermes/bin/`, which is not a pm store root: gc
  can never touch them again. The current SHA of the test env is still read
  from `SOAK.json` (the `commit` field) or the `deploy-test: deployed sha:`
  line a deploy prints — never from `rev-parse HEAD` while a branch is
  orphaned.

## hermes-modeld — the warm model-list daemon (:8788)

`hermes-modeld` (package `modeld/`, stdlib-only) is host-local infrastructure,
not part of the test slot: it keeps a warm in-RAM copy of each configured
upstream's model list and serves it with ETag/304 semantics, so model-list
readers (leg-3 clients) never pay upstream cold-start latency.

| Thing | Where |
|---|---|
| Unit | `deploy/systemd/hermes-modeld.service` — a systemd **user** unit; installing/managing it is ops work |
| Listener | `127.0.0.1:8788` — loopback only, no auth surface |
| Endpoints | `GET /health`; `GET /providers/<slug>/models` (verbatim upstream bytes + `ETag` + `X-Model-List-Last-Updated` + `Cache-Control: no-cache`; matching `If-None-Match` → bodyless 304; unknown slug 404; known-but-cold 503 — never an empty 200) |
| Config | `HERMES_MODELD_UPSTREAMS=slug=base_url,...`, `HERMES_MODELD_URL`, `HERMES_MODELD_POLL_S` (default 2), on the unit's `Environment=` lines only |
| Upstream etiquette | conditional GET per upstream per `HERMES_MODELD_POLL_S`; on outage exponential backoff capped at `max_backoff` while the last good list keeps serving (stale beats empty) |

Smoke it (a daemon run, one poll per upstream, no listener):

```bash
/home/claude/repos/elight/hermes-agent/.venv/bin/python -m modeld \
    --upstream gpud=http://192.168.1.97:8080/v1 --once
```

The ETag/304 contract, cadence, and backoff are pinned by `tests/modeld/`.

## Recovery

```bash
journalctl --user -u hermes-test-serve -n 100 --no-pager     # why it exited
deploy/deploy-test.sh                                        # rebuild + restart
systemctl --user daemon-reload                               # after editing the unit
```

If `deploy-test.sh` fails in a front-end build, the checkout is left at the
fetched commit with the old dist on disk and the unit still serving it; re-run
after fixing the cause, or `SKIP_FRONTEND=1` to deploy the backend without
rebuilding the front-ends.
