import { defineConfig } from "@playwright/test"

const baseURL = "http://localhost:5181"
const api = "http://127.0.0.1:18087"
const reuseExistingServer = process.env.REPOMIND_E2E_REUSE === "1"
export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  timeout: 45000,
  expect: { timeout: 12000 },
  retries: 0,
  reporter: "list",
  use: {
    baseURL,
    channel: process.env.PLAYWRIGHT_CHANNEL || undefined,
    locale: "ru-RU",
    reducedMotion: "reduce",
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  projects: [
    { name: "desktop", use: { viewport: { width: 1440, height: 900 } } },
    { name: "narrow", use: { viewport: { width: 390, height: 844 }, hasTouch: true } },
  ],
  webServer: [
    {
      command: "python -m tests.browser",
      cwd: "..",
      url: api + "/readyz",
      timeout: 300000,
      reuseExistingServer,
      env: { PYTHONUTF8: "1" },
    },
    {
      command: "node node_modules/vite/bin/vite.js preview --port 5181 --strictPort",
      url: baseURL,
      env: { REPOMIND_PROXY: api },
      reuseExistingServer,
    },
  ],
})
