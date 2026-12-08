// push-report.mjs — flatten Playwright's results.json into a direwolf smoke
// report, POST it, then upload the HTML report as report.tar.gz.
//
// Env (set by the track's runner script):
//   DIREWOLF_URL, DIREWOLF_INGEST_TOKEN  (from ~/.config/direwolf/push.env)
//   DIREWOLF_TRACK=main|nmm   SMOKE_SHA=<full sha>   SMOKE_DIR=<suite dir>
import fs from 'node:fs';
import path from 'node:path';
import { execSync } from 'node:child_process';
import os from 'node:os';

const url = process.env.DIREWOLF_URL;
const token = process.env.DIREWOLF_INGEST_TOKEN;
const track = process.env.DIREWOLF_TRACK;
const sha = process.env.SMOKE_SHA;
if (!url || !token || !track || !sha) {
  console.error('missing env: DIREWOLF_URL / DIREWOLF_INGEST_TOKEN / DIREWOLF_TRACK / SMOKE_SHA');
  process.exit(2);
}
const dir = process.env.SMOKE_DIR || process.cwd();

// Gate results from the runner (see port-owner-gate.sh): the port-ownership
// checks run outside Playwright and are injected as first-class tests so the
// verdict flips red when the suite ran against — or now runs against nothing —
// a page the supervised unit does not own.
let gateTests = [];
if (process.env.SMOKE_GATE_TESTS) {
  try {
    gateTests = JSON.parse(process.env.SMOKE_GATE_TESTS);
  } catch (e) {
    console.error('SMOKE_GATE_TESTS is not valid JSON:', e.message);
    process.exit(2);
  }
  if (!Array.isArray(gateTests)) gateTests = [];
  gateTests = gateTests.map((t) => ({
    name: String(t?.name || 'gate'),
    status: ['passed', 'failed', 'skipped'].includes(t?.status) ? t.status : 'failed',
    ...(t?.duration_ms ? { duration_ms: Number(t.duration_ms) } : {}),
    ...(t?.error ? { error: String(t.error).slice(0, 500) } : {}),
  }));
}
// SMOKE_IGNORE_RESULTS=1: the pre-run gate failed and Playwright never ran —
// results.json on disk would be a stale previous run and must not be trusted.
const resultsPath = path.join(dir, 'results.json');
const tests = [];
if (process.env.SMOKE_IGNORE_RESULTS !== '1' && fs.existsSync(resultsPath)) {
  const results = JSON.parse(fs.readFileSync(resultsPath, 'utf8'));
  for (const s of results.suites || []) {
    walkSuites(s, (s.file || '').replace(/^.*specs\//, ''));
  }
} else if (gateTests.length === 0) {
  console.error('no trustworthy results.json and no gate tests — refusing to push an empty report');
  process.exit(2);
}
tests.push(...gateTests);
function walkSuites(suite, prefix) {
  for (const spec of suite.specs || []) {
    const res = (spec.tests?.[0]?.results?.[0]) || {};
    const statusMap = { passed: 'passed', failed: 'failed', timedOut: 'failed', skipped: 'skipped', interrupted: 'failed' };
    tests.push({
      name: `${prefix}${spec.title}`,
      status: statusMap[res.status] || 'failed',
      duration_ms: res.duration || 0,
      ...(res.error?.message ? { error: String(res.error.message).slice(0, 500) } : {}),
    });
  }
  for (const child of suite.suites || []) walkSuites(child, prefix);
}
if (tests.length === 0) {
  console.error('results.json contained no tests — refusing to push an empty report');
  process.exit(2);
}

const epoch = Math.floor(Date.now() / 1000);
// env.json (written by the runner) carries the run environment Amendment 2
// asks for: fake-model script version, playwright/browser version, target.
let envMeta = {};
try {
  envMeta = JSON.parse(fs.readFileSync(path.join(dir, 'env.json'), 'utf8'));
} catch {
  /* runner without env.json still reports */
}
const body = {
  track,
  sha,
  timestamp: new Date().toISOString(),
  client_run_id: `${track}-${sha}-${epoch}`,
  tests,
  meta: { origin: os.hostname(), runner: 'playwright', llm_in_runner: false, gates: ['port-owner==MainPID'], ...envMeta },
};

const post = async (pathSuffix, init) => {
  const r = await fetch(url + pathSuffix, init);
  return { status: r.status, json: await r.json().catch(() => null) };
};

const ing = await post('/api/v1/reports', {
  method: 'POST',
  headers: { 'X-Direwolf-Token': token, 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});
if (ing.status !== 201 && ing.status !== 409) {
  console.error('ingest failed:', ing.status, JSON.stringify(ing.json));
  process.exit(1);
}
const reportId = ing.status === 201 ? ing.json.id : ing.json.existing_id;

// Bundle the HTML report and upload it (best-effort; a missing artifact must
// not mask a green/red verdict that is already archived). SMOKE_SKIP_ARTIFACT=1
// when Playwright never ran: any playwright-report dir on disk is stale.
// Amendment 2 also demands the staging server log for the run's window:
// run-journeys.sh writes server-logs/ next to the report, and it rides in the
// same tarball under server-logs/ so an agent gets both halves from one
// artifact. Staged in a throwaway bundle dir so the tarball root keeps the
// historical Playwright-report layout.
if (!process.env.SMOKE_SKIP_ARTIFACT) {
  try {
    const tgz = path.join(dir, 'report.tar.gz');
    const bundle = path.join(dir, '.report-bundle');
    fs.rmSync(bundle, { recursive: true, force: true });
    fs.cpSync(path.join(dir, 'playwright-report'), bundle, { recursive: true });
    const srv = path.join(dir, 'server-logs');
    if (fs.existsSync(srv)) {
      fs.cpSync(srv, path.join(bundle, 'server-logs'), { recursive: true });
    } else {
      console.error('warning: no server-logs/ in suite dir — report tarball without the server-side window log');
    }
    // Amendment 2's UI half: events/ holds one ordered agent-readable
    // timeline per test (helpers/eventlog.js); test-results/ holds the same
    // logs as per-test attachments plus the trace and screenshot of FAILED
    // tests only (retain-on-failure deletes passing tests' artifacts, so
    // size stays bounded). Without them the timeline dies with the VM's
    // working dir and a failure card has no evidence to read.
    for (const extra of ['events', 'test-results']) {
      const src = path.join(dir, extra);
      if (fs.existsSync(src)) {
        fs.cpSync(src, path.join(bundle, extra), { recursive: true });
      } else {
        console.error(`warning: no ${extra}/ in suite dir — report tarball without it`);
      }
    }
    execSync(`tar czf ${tgz} -C ${bundle} .`);
    fs.rmSync(bundle, { recursive: true, force: true });
    const up = await fetch(
      `${url}/api/v1/reports/${reportId}/artifacts/report.tar.gz`,
      {
        method: 'POST',
        headers: { 'X-Direwolf-Token': token, 'Content-Type': 'application/gzip' },
        body: fs.readFileSync(tgz),
      },
    );
    console.log(`artifact: HTTP ${up.status}`);
  } catch (e) {
    console.error('artifact upload skipped:', e.message);
  }
}

const summary = tests.reduce((a, t) => ((a[t.status] = (a[t.status] || 0) + 1), a), {});
console.log(
  `REPORT_ID=${reportId} run=${body.client_run_id} track=${track} ` +
    `tests=${tests.length} passed=${summary.passed || 0} failed=${summary.failed || 0} skipped=${summary.skipped || 0}`,
);
