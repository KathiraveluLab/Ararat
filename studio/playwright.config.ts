import { defineConfig } from '@playwright/test'

// Runs against the built application. `npm run test:browser` builds it first.
export default defineConfig({
  testDir: 'tests/browser',
  fullyParallel: true,
  // More browsers stall on a machine with 8 GB of memory.
  workers: 3,
  timeout: 30_000,
  use: {
    actionTimeout: 3_000,
    baseURL: 'http://127.0.0.1:4173',
    viewport: { width: 1280, height: 800 },
    trace: 'retain-on-failure',
  },
  webServer: {
    command: `"${process.execPath}" node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 4173 --strictPort`,
    url: 'http://127.0.0.1:4173',
  },
})
