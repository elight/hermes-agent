// Core pages render content (not just a shell). Read-only checks — the suite
// never sends a chat message and never calls a model.
const { test, expect } = require('@playwright/test');
const { login } = require('../helpers/auth');

test.beforeEach(async ({ page }) => {
  await login(page);
});

test('chat page renders the session pane', async ({ page }) => {
  await page.goto('/chat');
  await expect(page.locator('h1', { hasText: 'Chat' }).first()).toBeVisible();
  await expect(page.locator('button:has-text("Restart Gateway")')).toBeVisible();
});

test('kanban page renders board content', async ({ page }) => {
  await page.goto('/kanban');
  await expect(page.locator('h1', { hasText: 'Kanban' }).first()).toBeVisible();
  const body = await page.locator('main, body').first().innerText();
  expect(body.length).toBeGreaterThan(10);
});

test('config page renders runtime values', async ({ page }) => {
  await page.goto('/config');
  await expect(page.locator('h1', { hasText: 'Config' }).first()).toBeVisible();
  const body = await page.locator('main, body').first().innerText();
  expect(body.toLowerCase()).toContain('model');
});
