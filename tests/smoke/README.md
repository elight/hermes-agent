# Staging smoke track

Automated browser smoke tests for Hermes staging VMs. The runner is pure
Playwright — **no real LLM is ever called while testing**: chat journeys run
against `fake-model/`, a loopback scripted model endpoint, so replies are
deterministic and assertions cover UI, PTY, tools, and provider plumbing,
never model quality. The judgement-based cases (does a reply make sense)
stay in the human plan (`docs/smoke-test-plan.md`).

## What runs

Nine base specs in `specs/`: login page + auth-wall enforcement (4), sidebar
navigation and uncaught page-error watch (2), core page renders (3). Seven
journey tests on top (the user-level cases from the plan). Auth is shared:
a global setup signs in once through the real login form and every test but
`10-auth` rides that saved session (`auth-state.json`) — the dashboard
rate-limits login POSTs and twelve per-test logins inside a minute measured
rate-limit a mid-suite test into a false failure (2026-12-08, staging-main);
`10-auth` runs with a clean context so the auth-wall contract stays real.

| Spec | Plan case | Covers (fork group / plugin) |
| --- | --- | --- |
| `40-chat-journey` | 1 | chat: type a message, scripted reply lands in the embedded TUI; providers |
| `50-tool-call` | 2 | chat: fake model issues a real `terminal date -u` tool call; output round-trips into the reply |
| `60-dashboard-kanban` | 3,4 | system page (gateway status, sessions); kanban board columns exactly as labeled (`In Progress`, not `Running` — plan-review defect); models page lists the active model (providers); cron page renders (cron) |
| `70-sessions-resume` | 5 | sessions: resume in chat replays the transcript (SKIPs with a recorded reason when the deployed web bundle predates the control — measured stale dist on staging-main 2026-12-08) |
| `90-stop-reconnect` | 9 | chat: Ctrl+C stops a streaming turn; a dropped PTY socket produces the ended banner and one click recovers |
| `95-gateway-death` | gateway group | SIGKILL the chat gateway: banner appears ("Connection to Hermes lost — reconnecting and reopening your chat…"), app reopens the chat, prompt takes input again |

Zero retries — a flake is a finding.

## Fake model (`fake-model/`)

`server.mjs` speaks OpenAI chat-completions (SSE + plain) on loopback with a
small rule table keyed on the message (`smoke 1` → `ready <nonce>`,
`smoke 2` → terminal `date -u` tool call, `smoke slow` → paced stream), logs
every request to a JSONL file, and reports its `SCRIPT_VERSION`
(`v3`) for run metadata. Every journey reply carries a per-run **nonce** that
the fake echoes back — assertions match the nonce, so generic UI wording or
stale text can never produce a false green (a plain `ready` assertion once
passed against a dead provider; that is why the nonce exists).

`fake-model/install-on-vm.sh` wires a staging profile to it: starts the
server, inserts a named `providers.smoke-fake` entry (bare `custom:fake`
without a named entry fails at first turn — measured), repoints the `model:`
block, and leaves a restore line (`cp config.yaml.fake-model-bak`). It
**fails closed**: if the model block does not end up on
`provider: custom:smoke-fake` with a loopback `base_url` (config drift off
the known shapes), it prints the actual block and exits non-zero — a real
model is never left wired in behind a success message.
`setup-pw-libs.sh` installs chromium's system libraries user-scope
(`apt-get download` + `dpkg-deb -x`, t64-name tolerant).
`run-journeys.sh` exports PATH/LD_LIBRARY_PATH/FONTCONFIG, records the run
environment (`env.json`: fake-model script version, playwright version,
target — merged into direwolf report meta), runs the suite, then collects
the staging server's side of the run window into `server-logs/` (user
journal between run start and end + `~/.hermes/logs/*.log` files touched
during the run).

## Agent-readable failure logs (Amendment 2)

Every journey test writes `events/<test>.json` (also attached to the
Playwright report as bytes): one ordered timeline per test — navigation,
actions with the full typed text (password fields `[redacted]`), console
output, page errors, every network request (body for failures), plus the
recorded PTY frames and session-stream tail. `run-journeys.sh` adds the
server side: `server-logs/` carries the user-journal window
(`journal.log`) and the `~/.hermes/logs` files touched during the run, and
`push-report.mjs` ships all of it inside the report tarball: the Playwright
HTML report at the root, then `events/`, `server-logs/`, and `test-results/`
(the per-test event-log attachments plus the trace and screenshot of each
FAILED test — `retain-on-failure` deletes passing tests' artifacts). Failure
cards should link the failing test's event log: `events/<test>.json` inside
the tarball.

## Layout contract (both staging VMs)

| Path | Purpose |
| --- | --- |
| `~/.config/direwolf/push.env` | mode 600; `DIREWOLF_URL` + `DIREWOLF_INGEST_TOKEN` only (never the read token, never argv) |
| `~/TESTING-CREDENTIALS.txt` | mode 600; dashboard test-user line (`... password: ...`) |
| `~/staging-smoke/` | runner working copy; used automatically when `tests/smoke/node_modules` is absent |
| `~/bin/run-<track>-smoke.sh` | sets env (`DIREWOLF_TRACK=main\|nmm`, node PATH, chromium libs), gates on port ownership, runs suite, pushes result |
| `~/bin/deploy-<track>.sh` | ff-only pull → restart dashboard user unit → **ownership gate** → health poll → smoke → re-gate |

## Port-ownership gate (`port-owner-gate.sh`)

A `curl 200` does not prove the supervised deploy is healthy. On
staging-nmm a foreign system-scope unit served a fully green dashboard on
`:9119` while the monitored user unit crash-looped on
`BACKEND_PORT_IN_USE` — a browser suite that asserts only on page behavior
certifies the squatter. So deploys and smoke runs are gated on ownership,
not HTTP: the user unit's `MainPID` must be the **sole** pid listening on
the smoke port (`ss -ltnp`), before the suite starts and again after it.
A failed gate skips Playwright (stale results are never trusted), pushes a
red report whose `port-ownership` test carries the diagnosis, and flips the
verdict. The nightly timer runs the same gate: an unattended squatter makes
the track red instead of silently green.

Once this directory is deployed on a VM (`tests/smoke/` with `npm ci` done),
the runner scripts prefer it over `~/staging-smoke/`.

## Track isolation

Reports go to direwolf (`elight/direwolf`) as
`{track, sha, timestamp, client_run_id, tests[]}` with
`client_run_id=<track>-<sha>-<utcepoch>`. A green `nmm` run is stored under
`track=nmm` and never appears in `track=main` queries — the poller gate for
merging into `main` only ever sees the `main` track.

## Running locally

```bash
npm ci
npx playwright install chromium
SMOKE_BASE_URL=http://127.0.0.1:9119 \
SMOKE_USER=test SMOKE_PASSWORD=*** \
npx playwright test
```

`push-report.mjs` additionally needs `DIREWOLF_URL`,
`DIREWOLF_INGEST_TOKEN`, `DIREWOLF_TRACK`, `SMOKE_SHA` (see the VM runner
scripts for sourcing them without leaking tokens into argv or process env
dumps).
