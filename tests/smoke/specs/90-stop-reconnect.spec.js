// Plan case 9 — stop a running turn and reconnect. The fake model streams a
// slow reply; we interrupt with Ctrl+C like a user would, verify the pane
// accepts a new turn, then force the WebSocket closed and use the
// "Reconnect chat" control to bring the pane back.
const { test, expect } = require('@playwright/test');
const { startJourney } = require('../helpers/journey');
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
    const afterStop = await ptyFrameCount(page);
    await typeInChat(page, 'smoke 1: reply with the word ready and nothing else', { evt });
    await expectPtyTextAfterFrame(page, afterStop, 'ready', { timeout: 60000 });

    // 2. Reconnect: close the PTY WebSocket from outside (what a network
    //    drop looks like to the app) and click the reconnect control.
    const openedBefore = await page.evaluate(() => window.__smokePty.opened);
    await evt.act('force PTY websocket closed', () => closeAllPty(page));
    const reconnect = page.locator('[aria-label="Reconnect chat"]');
    await expect(reconnect, 'reconnect affordance never appeared').toBeVisible({ timeout: 15000 });
    await evt.act('click Reconnect chat', () => reconnect.click());
    await expect
      .poll(
        () => page.evaluate((n) => window.__smokePty.opened > n, openedBefore),
        { message: 'no new PTY websocket after Reconnect chat', timeout: 30000 },
      )
      .toBe(true);

    // Proof of life: the revived pane answers a fresh scripted message.
    const revived = await ptyFrameCount(page);
    await typeInChat(page, 'smoke 1: reply with the word ready (second)', { evt });
    await expectPtyTextAfterFrame(page, revived, 'ready', { timeout: 60000 });
  } finally {
    await evt.flush();
  }
});
