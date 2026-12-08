// Shared auth helpers. Credentials come from the environment or the on-VM
// credential file — never argv, never a card, never committed.
const fs = require('fs');
const os = require('os');
const path = require('path');

function testPassword() {
  if (process.env.SMOKE_PASSWORD) return process.env.SMOKE_PASSWORD;
  const file =
    process.env.SMOKE_CREDS_FILE || path.join(os.homedir(), 'TESTING-CREDENTIALS.txt');
  const line = fs
    .readFileSync(file, 'utf8')
    .split('\n')
    .find((l) => l.includes('dashboard') && l.includes('password:'));
  if (!line) throw new Error(`no dashboard credential line in ${file}`);
  return line.split('password:')[1].trim();
}

async function login(page, user = process.env.SMOKE_USER || 'test') {
  await page.goto('/login');
  await page.fill('input[name=username]', user);
  await page.fill('input[name=password]', testPassword());
  await page.click('button.provider-btn');
  // 30s: staging VMs right after a busy suite stretch can take >15s to
  // complete the login navigation (measured flake 2026-12-08, full-suite
  // run); the auth-wall contract itself is asserted by the 10-auth specs.
  await page.waitForURL((url) => !url.pathname.startsWith('/login'), { timeout: 30_000 });
}

module.exports = { login, testPassword };
