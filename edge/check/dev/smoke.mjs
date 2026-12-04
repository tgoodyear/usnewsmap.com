// Answers one word on a local check site (dev/local.sh --smoke): the page passes Turnstile with the test keys,
// gets a session, shows a word with its line and word images, and the answer reaches the database.
//   node dev/smoke.mjs http://127.0.0.1:8787
// Uses playwright or playwright-core, whichever resolves; CHROMIUM names a browser binary if Playwright's own isn't installed.
import { createRequire } from "node:module";

const base = process.argv[2] || "http://127.0.0.1:8787";
const require = createRequire(import.meta.url);
let chromium;
for (const m of ["playwright", "playwright-core"]) {
  try { ({ chromium } = require(m)); break; } catch { /* try the next */ }
}
if (!chromium) { console.error("needs playwright or playwright-core (npm i playwright-core)"); process.exit(2); }

const browser = await chromium.launch(process.env.CHROMIUM ? { executablePath: process.env.CHROMIUM } : {});
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  // "Unsure" answers in the export. A reused --state folder already holds earlier runs' answers,
  // so success is this count going up, not its being above zero.
  const unsure = async () => {
    const text = await (await fetch(`${base}/api/export?lang=sr`)).text();
    return text.split("\n").filter(Boolean).map((l) => JSON.parse(l)).reduce((n, t) => n + (t.counts?.unsure || 0), 0);
  };
  await page.goto(`${base}/sr`);
  await page.locator("#unsure:not([disabled])").waitFor({ timeout: 30000 });
  // The answer buttons don't wait for the clips, and an image that fails to load is not a page error:
  // check the line and the word were both served and decoded before answering.
  await page.waitForFunction(() => [".lineview img", ".word img"].every((s) => {
    const img = document.querySelector(s);
    return img && img.complete && img.naturalWidth > 0;
  }), null, { timeout: 30000 }).catch(() => { throw new Error("the line or word image never loaded"); });
  const before = await unsure();
  await page.click("#unsure");
  const deadline = Date.now() + 10000;
  let answered = false;
  while (Date.now() < deadline && !answered) {
    answered = (await unsure()) > before;
    if (!answered) await new Promise((r) => setTimeout(r, 250));
  }
  if (errors.length) throw new Error("page errors: " + errors.join("; "));
  if (!answered) throw new Error("the answer never reached the export");
  console.log(`ok: a word was shown and answered on ${base}/sr`);
} finally {
  await browser.close();
}
