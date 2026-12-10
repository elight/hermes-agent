# Staging deploy + smoke track (card t_0f0c3c1c)

Scripts that run **on a staging VM** (staging-main = `main`/`hotfix/*`,
staging-nmm = `nmm`). Userland only: these VMs have no root.

| file | where it runs | what it does |
|---|---|---|
| `staging-setup.sh` | once per fresh VM | builds `~/.venvs/smoke` (uv), extracts Chromium shared libs + fonts into `~/.hermes/tools/browser-libs`, installs the user units/timer, writes `~/.config/staging-smoke/env` |
| `staging-deploy.sh` | per deploy | fetch a branch or tag (branch XOR tag), build front-end, install + restart `staging-dashboard.service` (:9119), wait `/api/health`, stamp `~/.hermes/deploy-stamp.json`, then run the smoke track |
| `staging-smoke.sh` | per deploy + nightly timer (03:17 UTC) | scripted Playwright suite `tests/smoke/` against the dashboard — **no LLM in the runner**; junit + report + logs + run.json into `report.tar.gz`; pushes to direwolf; NAS archive under this VM's own `/mnt/staging` |
| `direwolf_push.py` | called by the runner | one report per run (`track`, sha, time, per-test results) + artifact upload; token from env file, never argv |

Doctrine:

- **A deploy is not done until the track has reported.** `staging-deploy.sh`
  ends by `exec`-ing the smoke runner (`SKIP_SMOKE=1` is break-glass only).
- **A run is never silently absent.** If the harness dies before producing
  junit, direwolf still receives one failed synthetic test (`suite-harness`).
- **Track isolation by construction.** The `track` field comes from
  `~/.config/staging-smoke/env` per VM — staging-main always reports
  `track=main` (or the hotfix ref in `meta.ref`), so a green main run can
  never be counted as an nmm run; direwolf keys archives per track.
- **Reports outlive the VM.** Same payload goes to direwolf (authoritative,
  queryable) and to `/mnt/staging/reports/runs/<track>/<run-id>/` (this VM's
  own NAS subdir). The live Hermes home may be reset; the archive may not.
- **No secrets in reports or argv.** Only the ingest token touches the VM,
  from the provisioned `~/.config/direwolf/push.env` (600). No read token
  lives on staging. Test-user credentials stay in `~/TESTING-CREDENTIALS.txt`.

Nightly baseline runs even with no deploy: user timer `staging-smoke.timer`.
`flock` in the runner serializes nightly vs deploy runs.
