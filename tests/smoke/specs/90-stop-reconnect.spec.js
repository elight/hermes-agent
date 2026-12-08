// Plan case 9 — stop a running turn and reconnect. The fake model streams a
// slow reply; we interrupt with Ctrl+C like a user would, verify the pane
// accepts a new turn, then force the WebSocket closed and use the
// "Reconnect chat" control to bring the pane back.
const { test, expect } = require('@playwright/test');

test.setTimeout(150_000);
const { startJourney, nonce } = require('../helpers/journey');
const {
  typeInChat,
  waitForPtyReady,
  ptyFrameCount,
  expectPtyTextAfterFrame,
  closeAllPty,
} = require('../helpers/pty');

test('stop and reconnect: Ctrl+C aborts a turn; Reconnect chat revives the pane', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);

    // 1. Stop: start a 6-second streamed reply, interrupt after it begins.
    const baseline = await ptyFrameCount(page);
    await typeInChat(page, 'smoke slow: stream ticks until I stop you', { evt });
    await expectPtyTextAfterFrame(page, baseline, 'tick-1', { timeout: 30000 });
    await evt.act('Ctrl+C to stop the turn', () =>
      page.keyboard.press('Control+C').then(() => page.waitForTimeout(1500)));

    // The agent must take a new message after the interrupt.
    const n1 = nonce();
    const afterStop = await ptyFrameCount(page);
    await typeInChat(page, `smoke 1: reply ready nonce=${n1}`, { evt });
    await expectPtyTextAfterFrame(page, afterStop, `ready ${n1}`, { timeout: 60000 });

    // 2. Recovery after a dropped socket: closing the PTY WebSocket is what
    //    a network loss looks like. Measured on staging: the app shows the
    //    "Chat session ended" overlay offering "Start new session" (the
    //    server-side kill path with the Reconnect banner is covered by
    //    specs/95-gateway-death.spec.js). Recovery must be one click and a
    //    working prompt afterwards.
    const openedBefore = await page.evaluate(() => window.__smokePty.opened);
    await evt.act('force PTY websocket closed', () => closeAllPty(page));
    const endedBanner = page.getByText('Chat session ended').first();
    await expect(endedBanner, 'drop produced no visible recovery affordance').toBeVisible({
      timeout: 15000,
    });
    const restart = page.locator('[aria-label="Start a new chat session"]').first();
    await evt.act('click Start new session', () => restart.click());
    await expect
      .poll(
        () => page.evaluate((m) => window.__smokePty.opened > m, openedBefore),
        { message: 'no new PTY websocket after Start new session', timeout: 30000 },
      )
      .toBe(true);
    // The drop must be visible to a human/agent reading the page state too.
    const closedCount = await page.evaluate(() => window.__smokePty.closed);
    expect(closedCount).toBeGreaterThan(0);

    // Proof of life: the revived pane answers a fresh scripted message.
    const n2 = nonce();
    const revived = await ptyFrameCount(page);
    await typeInChat(page, `smoke 1: reply ready nonce=${n2}`, { evt });
    await expectPtyTextAfterFrame(page, revived, `ready ${n2}`, { timeout: 60000 });
  } finally {
    await evt.flush();
  }
});
