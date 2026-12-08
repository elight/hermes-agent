// Auth surface: the login wall exists, enforces itself, and lets the test
// user in. No LLM involvement. This file runs WITHOUT the run's shared
// session (storageState cleared): the wall only exists for clean contexts,
// and its two POST attempts (one wrong, one right) are the suite's only
// login traffic besides the single global-setup sign-in — staying well under
// the dashboard's login rate limiter.
const { test, expect } = require('@playwright/test');
const { login } = require('../helpers/auth');

test.use({ storageState: { cookies: [], origins: [] } });

test('login page renders after root redirect', async ({ page }) => {
  await page.goto('/');
  await page.waitForURL((u) => u.pathname.includes('/login'));
  await expect(page).toHaveTitle(/Sign in/);
  await expect(page.locator('input[name=username]')).toBeVisible();
  await expect(page.locator('input[name=password]')).toBeVisible();
  await expect(page.locator('button.provider-btn')).toBeVisible();
});

test('unauthenticated deep link is redirected to login', async ({ page }) => {
  await page.goto('/kanban');
  await page.waitForURL((u) => u.pathname.includes('/login'));
  const next = new URL(page.url()).searchParams.get('next');
  expect(next).toBe('/kanban');
});

test('wrong password is rejected', async ({ page }) => {
  await page.goto('/login');
  await page.fill('input[name=username]', process.env.SMOKE_USER || 'test');
  await page.fill('input[name=password]', 'definitely-wrong-' + Date.now());
  await page.click('button.provider-btn');
  await page.waitForTimeout(2500);
  expect(page.url()).toContain('/login');
  await expect(page.locator('button.provider-btn')).toBeVisible();
});

test('login reaches the dashboard shell', async ({ page }) => {
  await login(page);
  await expect(page).toHaveTitle(/Hermes Agent - Dashboard/);
  // The top header element is mobile-only (hidden at desktop viewport);
  // assert on elements that are stable across viewports instead.
  await expect(page.locator('a[href="/chat"]')).toBeVisible();
  await expect(page.locator('a[href="/kanban"]')).toBeVisible();
  await expect(page.locator('h1').first()).toBeVisible();
});
