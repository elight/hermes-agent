// Plan case 5 — resume an old session. Chat a scripted message, jump to
// Sessions, hit "Resume in Chat" on the newest row, and require the chat
// pane to come back with the earlier transcript visible.
const { test, expect } = require('@playwright/test');

test.setTimeout(90_000);
const { startJourney, nonce } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, expectPtyTextAfterFrame } = require('../helpers/pty');

test('sessions: resume in chat brings back the transcript', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);
    const n = nonce();
    const baseline = await ptyFrameCount(page);
    await typeInChat(page, `smoke 1: reply with the word ready and nothing else nonce=${n}`, { evt });
    await expectPtyTextAfterFrame(page, baseline, `ready ${n}`, { timeout: 60000 });

    await evt.act('open Sessions', async () => {
      await page.goto('/sessions');
      await expect(page.locator('h1', { hasText: 'Sessions' }).first()).toBeVisible();
      await expect(page.getByText(/ready |smoke /).first()).toBeVisible({ timeout: 15000 });
    });

    // The control exists in source at every current branch tip, but the
    // deployed staging-main web bundle predates it (measured 2026-12-08 at
    // 0fbe1dccf7 --skip-build: no resume control in the served bundle). Skip
    // loudly when absent so direwolf shows yellow-not-red drift, and run the
    // full journey the moment the bundle ships with the control.
    const resumeBtn = page.locator('[aria-label="Resume in Chat"]');
    if ((await resumeBtn.count()) === 0) {
      await evt.flush();
      await testInfo.skip(
        true,
        'Resume-in-Chat control absent from the deployed web bundle (stale dist on this VM); journey would be untestable here',
      );
      return;
    }

    // The newest session row is the one we just created (Sessions lists
    // newest-first; the marker assertion below fails loudly if that ever
    // stops being true).
    await evt.act('click Resume in Chat on newest row', () =>
      resumeBtn.first().click());
    await page.waitForURL(/\/chat\?resume=/, { timeout: 20000 });
    await waitForPtyReady(page);
    // The resumed pane replays history; our nonce must be in it.
    const resumeBaseline = await ptyFrameCount(page);
    await expectPtyTextAfterFrame(page, resumeBaseline, n, { timeout: 45000 });
  } finally {
    await evt.flush();
  }
});
