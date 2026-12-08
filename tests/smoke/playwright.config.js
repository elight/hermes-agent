// Hermes staging smoke — Playwright runner. Zero LLM calls: every test is a
// scripted browser check against the dashboard UI. Track selection is env:
//   DIREWOLF_TRACK=main|nmm  SMOKE_BASE_URL=http://127.0.0.1:9119
const { defineConfig } = require('@playwright/test');
const path = require('path');

module.exports = defineConfig({
  testDir: './specs',
  timeout: 60_000, // login alone can take ~25s on a loaded staging VM; a
                   // 30s test cap manufactured beforeEach flakes (2026-12-08)
  expect: { timeout: 10_000 },
  retries: 0,
  workers: 1,
  fullyParallel: false,
  reporter: [
    ['list'],
    ['json', { outputFile: path.join(__dirname, 'results.json') }],
    ['html', { outputFolder: path.join(__dirname, 'playwright-report'), open: 'never' }],
  ],
  use: {
    baseURL: process.env.SMOKE_BASE_URL || 'http://127.0.0.1:9119',
    headless: true,
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
});
