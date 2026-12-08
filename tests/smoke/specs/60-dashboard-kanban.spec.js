// Plan case 4 — open the dashboard/system view. Read-only checks on the
// gateway panel: status token, active sessions counter, and the kanban
// board shell (column labels must match the UI exactly — "In Progress",
// per web/src/i18n/en.ts and the dashboard fallback).
const { test, expect } = require('@playwright/test');
const { startJourney } = require('../helpers/journey');

test('system: gateway status and active sessions render', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/system' });
  try {
    const body = page.locator('main, body').first();
    await expect(body).toContainText('Gateway Status', { timeout: 15000 });
    await expect(body).toContainText(/Running|Off|Starting|Degraded|Heartbeat stale/);
    await expect(body).toContainText('Active Sessions');
  } finally {
    await evt.flush();
  }
});

test('kanban: board columns carry the exact UI labels', async ({ page }, testInfo) => {
  const { evt } = await startJourney(testInfo, page, { route: '/kanban' });
  try {
    await expect(page.locator('h1', { hasText: 'Kanban' }).first()).toBeVisible();
    const body = page.locator('main, body').first();
    // 'In Progress' — NOT 'Running' (en.ts kanban.running and the dashboard
    // bundle fallback both say "In Progress"; this exact mismatch caused a
    // false failure in plan review).
    for (const label of ['Triage', 'Todo', 'Ready', 'In Progress', 'Blocked', 'Review', 'Done']) {
      await expect(body, `column "${label}" missing`).toContainText(label, { timeout: 15000 });
    }
  } finally {
    await evt.flush();
  }
});
