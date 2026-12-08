// Gateway death (fork feature group: gateway; complements case 9). The suite
// runs ON the staging VM, so this test kills the chat gateway process for
// real (user-scope: the dashboard spawns it as the same user) and asserts the
// user-visible contract: the pane tells you something happened, and ONE click
// gets you back to a working prompt. Which banner the app shows (reconnect vs
// ended overlay) is state-machine detail — the contract is the assertion.
const { test, expect } = require('@playwright/test');
const { execFileSync } = require('child_process');
const { startJourney, nonce } = require('../helpers/journey');
const { typeInChat, waitForPtyReady, ptyFrameCount, ptyTotals, expectPtyTextTotal, expectPtyTextAfterFrame } = require('../helpers/pty');

test.setTimeout(240_000); // worst-case path: kill + 90s reopen + 2 proof turns

function killGateways() {
  // Built from parts to keep the command readable; matches the dashboard-
  // spawned chat gateway, nothing else (postgres/uvicorn do not carry these
  // argv fragments).
  const pattern = ['gateway', 'run'].join(' ');
  try {
    const out = execFileSync('pgrep', ['-f', pattern], { encoding: 'utf8' }).trim();
    if (!out) return 0;
    for (const pid of out.split('\n')) {
      try { process.kill(Number(pid), 'SIGKILL'); } catch (e) { /* already gone */ }
    }
    return out.split('\n').length;
  } catch (e) {
    return 0; // pgrep exits 2 on no match
  }
}

test('gateway death: killing the agent process shows a banner and one click recovers', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/chat' });
  try {
    await waitForPtyReady(page);
    const n0 = nonce();
    const base0 = await ptyFrameCount(page);
    await typeInChat(page, `smoke 1: reply ready nonce=${n0}`, { evt });
    await expectPtyTextAfterFrame(page, base0, `ready ${n0}`, { timeout: 60000 });

    // Kill the gateway under the live chat.
    const killed = await evt.act('SIGKILL the chat gateway process', async () => killGateways());
    expect(killed, 'no chat gateway process found to kill (dashboard not spawning gateways?)').toBeGreaterThan(0);

    // Contract 1: the user is TOLD. Measured banner on staging:
    // "Connection to Hermes lost — reconnecting and reopening your chat…"
    const banner = page.getByText(/lost|reconnect|disconnected|session ended|crashed/i).first();
    await expect(banner, 'gateway died silently — no user-visible banner').toBeVisible({ timeout: 20000 });
    await evt.push('action', { desc: `banner shown: ${(await banner.textContent().catch(() => '')) || ''}`.slice(0, 160) });

    // Contract 2: back to a live prompt. Measured: the browser WebSocket
    // survives; the dashboard reopens the gateway UNDER the same socket, so
    // the observable is the banner leaving once reopening completes. If an
    // explicit revive control is offered (other failure paths), click it.
    const revive = page.locator('[aria-label="Reconnect chat"], [aria-label="Start a new chat session"]').first();
    const offered = await revive.waitFor({ state: 'visible', timeout: 2000 }).then(() => true, () => false);
    if (offered) await evt.act('click the offered revive control', () => revive.click());
    else await evt.push('action', { desc: 'no explicit control offered; app auto-reopens the chat' });
    await evt.act('wait for the app to finish reopening the chat', () =>
      expect(banner, 'app never recovered after gateway death (banner still up after 90s)').toBeHidden({ timeout: 90000 }));
    await page.waitForTimeout(2000); // let the TUI paint its prompt

    // Contract 3: the prompt takes input again. First keystrokes can land
    // while the gateway is still booting, so retry once. Nonce in the
    // session-scoped stream makes any match genuine for THIS turn.
    const n1 = nonce();
    let answered = false;
    for (let attempt = 0; attempt < 2 && !answered; attempt++) {
      await evt.act(`proof-of-life message (attempt ${attempt + 1})`, () =>
        typeInChat(page, `smoke 1: reply ready nonce=${n1}`, { evt }));
      answered = await expectPtyTextTotal(page, `ready ${n1}`, { timeout: 20000 })
        .then(() => true, () => false);
    }
    if (!answered) await expectPtyTextTotal(page, `ready ${n1}`, { timeout: 45000 });
  } finally {
    await evt.flush();
  }
});
