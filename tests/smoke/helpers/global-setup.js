// One real UI sign-in per suite run; every journey then rides the saved
// session (storageState). Rationale (measured 2026-12-08, staging-main):
// 12+ per-test POST logins inside a minute trip the dashboard's login rate
// limiter (login_failure reason=rate_limited in dashboard-auth.log), which
// strands whichever test crosses the line on the sign-in page — a test-side
// defect dressed up as a product flake. The auth-wall contract itself stays
// fully exercised by specs/10-auth (forced clean context).
const { login } = require('./auth');
const { chromium } = require('@playwright/test');
const path = require('path');

module.exports = async () => {
  const base = process.env.SMOKE_BASE_URL || 'http://127.0.0.1:9119';
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ baseURL: base });
    await page.goto('/login');
    await login(page);
    await page.context().storageState({
      path: path.join(__dirname, '..', 'auth-state.json'),
    });
  } finally {
    await browser.close();
  }
};
