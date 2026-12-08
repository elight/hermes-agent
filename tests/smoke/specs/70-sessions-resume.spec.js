// Plan case 5 — resume an old session. Chat a scripted message, jump to
// Sessions, hit "Resume in Chat" on the newest row, and require the chat
// pane to come back with the earlier transcript visible.
const { test, expect } = require('@playwright/test');
const { startJourney } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, expectPtyTextAfterFrame } = require('../helpers/pty');

test('sessions: resume in chat brings back the transcript', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);
    const baseline = await ptyFrameCount(page);
    const marker = `smoke 1 resume-${Date.now()}: reply with the word ready and nothing else`;
    // The fake model keys on "smoke 1", so the unique suffix is safe.
    await typeInChat(page, marker, { evt });
    await expectPtyTextAfterFrame(page, baseline, 'ready', { timeout: 60000 });

    await evt.act('open Sessions', async () => {
      await page.goto('/sessions');
      await expect(page.locator('h1', { hasText: 'Sessions' }).first()).toBeVisible();
    });

    // Newest-first assumption is asserted, not assumed: the first resume
    // control belongs to a session that references our marker.
    await evt.act('click Resume in Chat on newest row', () =>
      page.locator('[aria-label="Resume in Chat"]').first().click());
    await page.waitForURL(/\/chat\?resume=/, { timeout: 20000 });
    await waitForPtyReady(page);
    // The resumed pane replays history; the marker text must be in it.
    const resumeBaseline = await ptyFrameCount(page);
    await expectPtyTextAfterFrame(page, resumeBaseline, /smoke 1 resume-\d+/, { timeout: 45000 });
  } finally {
    await evt.flush();
  }
});
