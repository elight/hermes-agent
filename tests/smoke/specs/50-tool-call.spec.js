// Plan case 2 — run a tool call. The fake model replies to "smoke 2" with a
// terminal tool call for `date -u`; the command REALLY runs on the staging
// VM, its output goes back to the fake model, and the final reply embeds it
// plus this run's nonce. A green run proves: tool call rendered, tool
// executed, result round-tripped through the provider, final answer rendered.
const { test } = require('@playwright/test');

test.setTimeout(90_000);
const { startJourney, nonce } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, expectPtyTextAfterFrame } = require('../helpers/pty');

test('tool call: terminal date -u runs and its output reaches the reply', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);
    const n = nonce();
    const baseline = await ptyFrameCount(page);
    await typeInChat(page, `smoke 2: use the terminal to run "date -u" and tell me the result nonce=${n}`, { evt });

    // The tool call names the command in the pane (tool block or echo).
    await expectPtyTextAfterFrame(page, baseline, 'date -u', { timeout: 45000 });
    // The scripted follow-up only exists if the tool RESULT made it back to
    // the model: it echoes the real UTC output, then the nonce (asserted
    // separately — the reply line can wrap between them).
    await expectPtyTextAfterFrame(page, baseline, /UTC date and time from the terminal output/, {
      timeout: 60000,
    });
    await expectPtyTextAfterFrame(page, baseline, n, { timeout: 60000 });
  } finally {
    await evt.flush();
  }
});
