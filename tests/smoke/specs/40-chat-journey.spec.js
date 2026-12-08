// Plan case 1 — open the web UI and start a chat. Types a real message into
// the embedded TUI; the answer comes from the scripted fake model, so the
// assertion covers UI + PTY + provider plumbing, never model quality.
const { test, expect } = require('@playwright/test');

test.setTimeout(90_000);
const { startJourney, nonce } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, expectPtyTextAfterFrame } = require('../helpers/pty');

test('chat: a sent message gets the scripted reply in the terminal pane', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);

    // The reply must carry THIS run's nonce (the fake model echoes it), so
    // generic UI wording like "Ready" cannot pass in place of a real
    // scripted round-trip.
    const n = nonce();
    const baseline = await ptyFrameCount(page);
    const message = `smoke 1: reply with the word ready and nothing else nonce=${n}`;
    await typeInChat(page, message, { evt });
    await evt.act('message echoed in the pane', () =>
      expectPtyTextAfterFrame(page, baseline, 'smoke 1:', { timeout: 20000 }));
    await evt.act('fake-model reply visible', () =>
      expectPtyTextAfterFrame(page, baseline, `ready ${n}`, { timeout: 60000 }));

    // No red error banner anywhere after sending.
    expect(await page.locator('[role="alert"]').count()).toBe(0);
  } finally {
    await evt.flush();
  }
});
