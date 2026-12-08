// Shared journey setup: install the PTY recorder + event log, sign in, and
// land on a route. Keeps each spec one readable use case.
const { login } = require('./auth');
const { installPtyRecorder, waitForPtyReady } = require('./pty');
const { startEventLog } = require('./eventlog');

// Returns { evt }. Call flush in afterEach (Playwright gives a fresh page per
// test; the recorder is per browser context, installed before first goto).
async function startJourney(testInfo, page, { route = null, ready = false } = {}) {
  await page.context().addInitScript(installPtyRecorder);
  const evt = await startEventLog(testInfo, page);
  await evt.act('sign in', () => login(page));
  // A feedback survey can modal over the app after deploy ("Help improve
  // Hermes?"). Decline it so journeys exercise the app, not the banner.
  const decline = page.getByRole('button', { name: 'No thanks' });
  if (await decline.count()) {
    await evt.act('decline feedback survey', () => decline.first().click());
    await page.waitForTimeout(300);
  }
  if (route) {
    await evt.act(`navigate to ${route}`, () => page.goto(route));
    if (ready) await waitForPtyReady(page);
  }
  return { evt };
}

// Per-run nonce: the fake model echoes it back, and specs assert on it, so
// unrelated UI text or a stale real-model answer can never satisfy an
// assertion.
function nonce() {
  return 'n' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
}

module.exports = { startJourney, nonce };
