import { defineConfig, devices } from "@playwright/test";

// End-to-end tests run the built app against a real API on the synthetic
// fixtures. With PW_BASE_URL (CI), the API itself serves the build, as in
// production: `USNM_SITE_DIR=web/dist cargo run -p usnm-api`. Without it,
// `vite preview` serves the build and proxies `/v1` to a running API.
const baseURL = process.env.PW_BASE_URL ?? "http://127.0.0.1:4173";

export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  // Starting the map without a GPU blocks the page, for about 1 s on an idle computer and for over
  // 5 s (Playwright's default limit for one expectation) on a loaded CI runner. Any expectation can
  // be the one that waits for it. A test that passes is no slower for a higher limit.
  expect: { timeout: 15_000 },
  retries: 0,
  // CI: 4 workers, as many as GitHub's runners have cores. The on-prem CI
  // containers see 16 cores but share their host's memory with other jobs.
  // There, one worker per core sent the host into swap and the map tests
  // timed out waiting for software WebGL to draw (34 of 248 failed); 4
  // workers passed in 1.8 min. Locally, 4 workers ran the suite in 50 s
  // against 70 s for Playwright's default of half the cores.
  workers: process.env.CI ? 4 : undefined,
  reporter: process.env.CI ? [["line"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL,
    trace: "retain-on-failure",
    launchOptions: process.env.PW_CHROMIUM_PATH ? { executablePath: process.env.PW_CHROMIUM_PATH } : undefined,
  },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"] } },
    { name: "mobile", use: { ...devices["Pixel 7"] } },
  ],
  webServer: process.env.PW_BASE_URL
    ? undefined
    : {
        command: "npm run preview -- --host 127.0.0.1 --port 4173 --strictPort",
        url: "http://127.0.0.1:4173",
        reuseExistingServer: !process.env.CI,
      },
});
