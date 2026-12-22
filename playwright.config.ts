import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  // 独立监控 E2E 需自行拉起 monitor/server.py，不依赖 dev:all；由
  // playwright.monitor.config.ts（npm run test:e2e:monitor）单独运行。
  testIgnore: ['monitor/**'],
  timeout: 60_000,
  retries: 0,
  // All specs share one admin account and its active AI session/OpenCode
  // backend — parallel workers trample each other's chat turns.
  workers: 1,
  fullyParallel: false,
  use: {
    baseURL: 'http://localhost:5173',
    headless: true,
  },
  webServer: {
    command: 'npm run dev:all',
    url: 'http://localhost:5173',
    reuseExistingServer: true,
    timeout: 120_000,
  },
})
