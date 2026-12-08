// Shared journey setup: install the PTY recorder + event log, open the app
// on the run's shared session, and land on a route. Keeps each spec one
// readable use case.
const { login } = require('./auth');
const { installPtyRecorder, waitForPtyReady } = require('./pty');
const { startEventLog } = require('./eventlog');

// Returns { evt }. Call flush in afterEach (Playwright gives a fresh page per
// test; the recorder is per browser context, installed before first goto).
async function startJourney(testInfo, page, { route = null, ready = false } = {}) {
  await page.context().addInitScript(installPtyRecorder);
  const evt = await startEventLog(testInfo, page);
  try {
    await evt.act('open app (shared session)', async () => {
      await page.goto('/');
      if (new URL(page.url()).pathname.startsWith('/login')) {
        // The shared session did not survive (dashboard restart, expiry,
        // or setup drift): fall back to a real sign-in so the journey still
        // tests its own use case.
        await login(page);
      }
    });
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
  } catch (err) {
    // Amendment 2 holds even when the setup itself fails (measured: a
    // login-window rate-limit stranded a test with NO event log — the spec's
    // try/finally only ever sees post-setup failures). Flush what the
    // timeline captured up to the throw, then rethrow for the verdict.
    await evt.flush();
    throw err;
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
