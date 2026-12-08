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
  if (route) {
    await evt.act(`navigate to ${route}`, () => page.goto(route));
    if (ready) await waitForPtyReady(page);
  }
  return { evt };
}

module.exports = { startJourney };
