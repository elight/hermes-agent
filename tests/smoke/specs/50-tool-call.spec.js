// Plan case 2 — run a tool call. The fake model replies to "smoke 2" with a
// terminal tool call for `date -u`; the command REALLY runs on the staging
// VM, its output goes back to the fake model, and the final reply embeds it.
// A green run proves: tool block renders, tool executes, result round-trips
// through the provider, final answer renders. Deterministic by construction.
const { test } = require('@playwright/test');
const { startJourney } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, expectPtyTextAfterFrame } = require('../helpers/pty');

test('tool call: terminal date -u runs and its output reaches the reply', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);
    const baseline = await ptyFrameCount(page);
    await typeInChat(page, 'smoke 2: use the terminal to run "date -u" and tell me the result', { evt });

    // The tool call names the command in the pane (tool block or echo).
    await expectPtyTextAfterFrame(page, baseline, 'date -u', { timeout: 45000 });
    // The scripted follow-up only exists if the tool RESULT made it back to
    // the model — its wording is the fake model's echo contract.
    await expectPtyTextAfterFrame(page, baseline, /UTC date and time from the terminal output/, {
      timeout: 60000,
    });
  } finally {
    await evt.flush();
  }
});
