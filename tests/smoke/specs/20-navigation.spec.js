// Sidebar navigation works and the app runs without uncaught JS errors.
const { test, expect } = require('@playwright/test');
const { login } = require('../helpers/auth');

test.beforeEach(async ({ page }) => {
  await login(page);
});

test('sidebar switches sections', async ({ page }) => {
  await page.click('a[href="/kanban"]');
  await page.waitForURL(/\/kanban/);
  await expect(page.locator('h1', { hasText: 'Kanban' }).first()).toBeVisible();
  await page.click('a[href="/sessions"]');
  await page.waitForURL(/\/sessions/);
  await expect(page.locator('h1', { hasText: 'Sessions' }).first()).toBeVisible();
});

test('core pages load with no uncaught page errors', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e).slice(0, 200)));
  for (const route of ['/chat', '/sessions', '/kanban', '/models', '/config', '/system']) {
    await page.goto(route);
    await expect(page.locator('h1').first()).toBeVisible();
  }
  expect(errors).toEqual([]);
});
