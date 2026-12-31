import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

// The page view (07 §7.14, #2026) against a mocked `GET /v1/pages/{doc_id}/layout`: the
// layout route has its own tests in the API.

const DOC = "loc:sn85055101_1917-04-03_ed-1_seq-3";
const PATH = `/page/${DOC}`;

/** The route with the query the page sends: any other address reaches no mock and fails the test. */
const LAYOUT_ROUTE = "**/v1/pages/*/layout?fallback=loc";

const SCAN = `data:image/svg+xml,${encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" width="500" height="700"><rect width="500" height="700" fill="#e8dcc0"/></svg>',
)}`;

const WORDS = ["Liberty", "bell", "rung", "out", "from", "the", "old", "tower", "today"];

function layout(full: string | null = SCAN, granularity = "word", engine: string | null = "usnm-tesseract") {
  const line = (l: number) => [500, 700 + l * 300, 4000, 200];
  return {
    doc_id: DOC,
    engine,
    source: "ours",
    units: "image_px",
    stamp: "20261101T120000Z",
    node: "n1",
    width: 5000,
    height: 7000,
    granularity,
    image: full ? { iiif_base: "https://tile.loc.gov/image-services/iiif/example", full } : null,
    lines: [0, 1, 2].map((l) => ({
      b: 0,
      l,
      rect: line(l),
      words: WORDS.slice(l * 3, l * 3 + 3).map((t, i) => ({
        i,
        t,
        rect: granularity === "word" ? [500 + i * 1300, 700 + l * 300, 1200, 200] : line(l),
        c: [0.95, 0.4, 0.7][i],
      })),
    })),
  };
}

// One grey pixel: the viewer stretches it over each tile.
const TILE = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mM88B8AAoUBwYF2lWkAAAAASUVORK5CYII=",
  "base64",
);

/**
 * Answers the scan's tile requests (#2088) and records their paths. No test reaches the real
 * image server; with `ok` false every tile fails.
 */
async function mockTiles(page: Page, ok = true): Promise<string[]> {
  const paths: string[] = [];
  await page.route("https://tile.loc.gov/**", (route) => {
    paths.push(new URL(route.request().url()).pathname);
    return ok ? route.fulfill({ status: 200, contentType: "image/png", body: TILE }) : route.fulfill({ status: 404 });
  });
  return paths;
}

/** The layout route, and the scan's tiles unless the test has already set them up. */
async function mockLayout(page: Page, body: unknown, status = 200, tiles = true) {
  if (tiles) await mockTiles(page);
  await page.route(LAYOUT_ROUTE, (route) =>
    route.fulfill({
      status,
      contentType: status === 200 ? "application/json" : "application/problem+json",
      body: JSON.stringify(body),
    }),
  );
}

type Sent = { body: unknown; contentType: string };

/** Answers `POST /v1/word-feedback` with `status` and records what was sent. */
async function mockFeedback(page: Page, status = 204): Promise<Sent[]> {
  const sent: Sent[] = [];
  await page.route("**/v1/word-feedback", (route) => {
    const req = route.request();
    sent.push({ body: JSON.parse(req.postData() ?? "null"), contentType: req.headers()["content-type"] ?? "" });
    return route.fulfill(
      status === 204
        ? { status }
        : {
            status,
            contentType: "application/problem+json",
            body: JSON.stringify({ type: "/errors/unavailable", title: "Not available", status }),
          },
    );
  });
  return sent;
}

async function expectAccessible(page: Page) {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.help}`)).toEqual([]);
}

const wordButtons = (page: Page) => page.getByRole("group", { name: "Words on the page" }).getByRole("button");

test("redraws the page, switches views, colours by confidence and zooms", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.emulateMedia({ reducedMotion: "reduce" });
  await mockLayout(page, layout());
  await page.goto(PATH);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Page 3, Apr 3, 1917");
  await expect(page).toHaveTitle(/^Page 3, Apr 3, 1917 · US News Map$/);
  const words = wordButtons(page);
  await expect(words).toHaveCount(9);

  // Text over the scan is the default when a scan exists; the scan is a tiled viewer, opened
  // with the page as wide as its box.
  await expect(page.locator(".pv-deep canvas")).toHaveCount(1);
  await expect(page.locator(".pv-zoom output")).toHaveText("100%");
  await expect(words.first()).toBeVisible();

  // The first word sits at 10% of the page's width and is 1200 of 5000 wide.
  const layer = page.locator(".pv-layer");
  const box = (await layer.boundingBox())!;
  const first = (await words.first().boundingBox())!;
  expect(first.x - box.x).toBeCloseTo(box.width * 0.1, 0);
  expect(first.width).toBeCloseTo(box.width * 0.24, 0);
  expect(box.height / box.width).toBeCloseTo(1.4, 2);
  const frame = (await page.locator(".pv-deep").boundingBox())!;
  expect(box.width).toBeCloseTo(frame.width - 2, 0);

  await page.getByLabel("Scan", { exact: true }).check();
  await expect(words.first()).toBeHidden();
  // The words stay readable as plain text when the buttons are hidden.
  await expect(page.locator("p.visually-hidden")).toContainText("Liberty bell rung");
  await page.getByLabel("Text", { exact: true }).check();
  await expect(page.locator(".pv-deep")).toHaveCount(0);
  await expect(page.locator(".pv-scan")).toHaveCount(0);
  await expect(words.first()).toBeVisible();
  // In Text view the page is the plain layer, and its zoom is the layer's own.
  const plain = (await words.first().boundingBox())!;

  await expect(page.locator(".pv--conf")).toHaveCount(0);
  await page.getByLabel("Colour by confidence").check();
  await expect(page.locator(".pv--conf")).toHaveCount(1);
  await expectAccessible(page);

  await page.getByRole("button", { name: "Zoom in" }).click();
  await expect(page.locator(".pv-zoom output")).toHaveText("150%");
  const zoomed = (await words.first().boundingBox())!;
  expect(zoomed.width).toBeCloseTo(plain.width * 1.5, 0);
  await page.getByRole("button", { name: "Reset" }).click();
  expect(errors).toEqual([]);
});

test("the scan is a deep-zoom image: tiles only, zoom and pan move the words with it, a drag is not a click", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.emulateMedia({ reducedMotion: "reduce" });
  const tiles = await mockTiles(page);
  await mockLayout(page, layout(), 200, false);
  await mockFeedback(page);
  await page.goto(PATH);
  const words = wordButtons(page);
  await expect(words).toHaveCount(9);
  await expect(page.locator(".pv-deep canvas")).toHaveCount(1);
  await expect(page.locator(".pv-zoom output")).toHaveText("100%");
  await expect(words.first()).toBeVisible();

  // Only tiles of the scan are asked for, as images: never the server's description of it.
  await expect.poll(() => tiles.length).toBeGreaterThan(0);
  const tile = /^\/image-services\/iiif\/example\/(full|[\d,]+)\/\d+,\d*\/0\/default\.jpg$/;
  expect(tiles.filter((p) => !tile.test(p))).toEqual([]);

  const width = async () => (await words.first().boundingBox())!.width;
  const first = await width();
  await page.getByRole("button", { name: "Zoom in" }).click();
  await expect(page.locator(".pv-zoom output")).toHaveText("150%");
  await expect.poll(width).toBeCloseTo(first * 1.5, 0);
  await expectAccessible(page);

  // A drag that starts on a word pans the page and opens nothing.
  const before = (await words.nth(4).boundingBox())!;
  await page.mouse.move(before.x + before.width / 2, before.y + before.height / 2);
  await page.mouse.down();
  await page.mouse.move(before.x + before.width / 2 - 60, before.y + before.height / 2 - 40, { steps: 6 });
  await page.mouse.up();
  await expect.poll(async () => (await words.nth(4).boundingBox())!.x).toBeLessThan(before.x - 30);
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // A click on a word opens its dialog.
  await words.nth(4).click();
  await expect(page.getByRole("dialog", { name: "Mark the word from" })).toBeVisible();
  await page.keyboard.press("Escape");

  // Reset goes back to the page at the width of its box, and zooming out shows the whole page.
  await page.getByRole("button", { name: "Reset" }).click();
  await expect(page.locator(".pv-zoom output")).toHaveText("100%");
  await expect.poll(width).toBeCloseTo(first, 0);
  // (On a tall screen the page at full width is already the whole page.)
  const out = page.getByRole("button", { name: "Zoom out" });
  for (let i = 0; i < 8 && (await out.isEnabled()); i++) await out.click();
  await expect(out).toBeDisabled();
  const frame = (await page.locator(".pv-deep").boundingBox())!;
  await expect
    .poll(async () => (await page.locator(".pv-layer").boundingBox())!.height)
    .toBeLessThanOrEqual(frame.height);
  expect(errors).toEqual([]);
});

test("the arrow keys bring a word outside the zoomed view back into it", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await mockLayout(page, layout());
  await page.goto(PATH);
  const words = wordButtons(page);
  await expect(words).toHaveCount(9);
  await expect(page.locator(".pv-zoom output")).toHaveText("100%");
  for (let i = 0; i < 3; i++) await page.getByRole("button", { name: "Zoom in" }).click();
  await expect(page.locator(".pv-zoom output")).not.toHaveText("100%");
  await words.first().focus();
  await page.keyboard.press("End");
  await expect(words.nth(8)).toBeFocused();
  const frame = (await page.locator(".pv-deep").boundingBox())!;
  await expect
    .poll(async () => {
      const b = (await words.nth(8).boundingBox())!;
      return b.x >= frame.x && b.x + b.width <= frame.x + frame.width && b.y >= frame.y;
    })
    .toBe(true);
  // The words still sit on the scan: the layer has not been scrolled away from it.
  const layer = (await page.locator(".pv-layer").boundingBox())!;
  const last = (await words.nth(8).boundingBox())!;
  expect((last.x - layer.x) / layer.width).toBeCloseTo((500 + 2 * 1300) / 5000, 2);
});

test("when the tiles fail the scan falls back to the one plain image", async ({ page }) => {
  await mockTiles(page, false);
  await mockLayout(page, layout(), 200, false);
  await page.goto(PATH);
  const words = wordButtons(page);
  await expect(words).toHaveCount(9);
  await expect(page.locator(".pv-scan")).toHaveCount(1);
  await expect(page.locator(".pv-deep")).toHaveCount(0);
  await expect(page.getByLabel("Text over scan")).toBeChecked();
  // The plain page keeps its own zoom and the words stay markable.
  await page.getByRole("button", { name: "Zoom in" }).click();
  await expect(page.locator(".pv-zoom output")).toHaveText("150%");
  await words.first().click();
  await expect(page.getByRole("dialog", { name: "Mark the word Liberty" })).toBeVisible();
});

test("when the viewer's code never arrives the scan falls back after the wait", async ({ page }) => {
  await page.clock.install();
  let asked = 0;
  // The request is left unanswered.
  await page.route("**/assets/openseadragon*.js", () => {
    asked += 1;
  });
  await mockLayout(page, layout());
  await page.goto(PATH);
  await expect.poll(() => asked).toBe(1);
  await expect(page.locator(".pv-scan")).toHaveCount(0);
  await page.clock.fastForward(10_000);
  await expect(page.locator(".pv-scan")).toHaveCount(1);
  await expect(page.locator(".pv-deep")).toHaveCount(0);
  await expect(wordButtons(page)).toHaveCount(9);
});

test("keyboard: one tab stop, arrows move between words, Enter marks a word and the mark is remembered", async ({
  page,
}) => {
  await mockLayout(page, layout());
  const sent = await mockFeedback(page);
  await page.goto(PATH);
  const words = wordButtons(page);
  await expect(words).toHaveCount(9);
  await expect(page.locator('.pv-word[tabindex="0"]')).toHaveCount(1);

  await words.first().focus();
  await page.keyboard.press("ArrowRight");
  await expect(words.nth(1)).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(words.nth(2)).toBeFocused();
  await page.keyboard.press("End");
  await expect(words.nth(8)).toBeFocused();
  await expect(page.locator('.pv-word[tabindex="0"]')).toHaveCount(1);
  await page.keyboard.press("Home");
  await page.keyboard.press("ArrowRight");

  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Mark the word bell" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Right" })).toBeFocused();
  await expectAccessible(page);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(words.nth(1)).toBeFocused();

  await page.keyboard.press("Enter");
  await dialog.getByRole("button", { name: "Wrong" }).click();
  await expect(dialog).toBeHidden();
  await expect(words.nth(1)).toHaveAttribute("data-verdict", "wrong");
  await expect(page.getByText("You have marked 1 on this page.")).toBeVisible();

  // One POST with the page id, the word id, the verdict and this browser's random key, and
  // nothing else; the mark is also this browser's own.
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({
    body: {
      v: 1,
      doc_id: DOC,
      word_id: "20261101T120000Z:0:0:1",
      verdict: "wrong",
      browser_key: expect.stringMatching(/^[0-9a-f]{32}$/),
    },
    contentType: "text/plain;charset=UTF-8",
  });
  await expect(page.locator(".pv-notice")).toHaveCount(0);
  await page.reload();
  await expect(words.nth(1)).toHaveAttribute("data-verdict", "wrong");
});

const KEY_STORE = "usnm:word-mark-key:v1";

/** Marks word `i` with `name` ("Right" or "Wrong"). */
async function markWord(page: Page, i: number, name: string) {
  await wordButtons(page).nth(i).click();
  await page.getByRole("dialog").getByRole("button", { name }).click();
}

test("marks carry one random key kept in this browser, and a new one after the site's data is cleared (#2044)", async ({
  page,
}) => {
  await mockLayout(page, layout());
  const sent = await mockFeedback(page);
  await page.goto(PATH);
  await expect(wordButtons(page)).toHaveCount(9);
  // Nothing is made or kept until the reader marks a word.
  expect(await page.evaluate((k) => window.localStorage.getItem(k), KEY_STORE)).toBeNull();

  await markWord(page, 2, "Right");
  await markWord(page, 3, "Wrong");
  await expect.poll(() => sent.length).toBe(2);
  const first = (sent[0]!.body as { browser_key?: string }).browser_key;
  expect(first).toMatch(/^[0-9a-f]{32}$/);
  expect((sent[1]!.body as { browser_key?: string }).browser_key).toBe(first);
  expect(await page.evaluate((k) => window.localStorage.getItem(k), KEY_STORE)).toBe(first);

  // The key outlives a reload, and clearing the site's data ends it.
  await page.reload();
  await markWord(page, 4, "Right");
  await expect.poll(() => sent.length).toBe(3);
  expect((sent[2]!.body as { browser_key?: string }).browser_key).toBe(first);
  await page.evaluate(() => window.localStorage.clear());
  await markWord(page, 5, "Right");
  await expect.poll(() => sent.length).toBe(4);
  const second = (sent[3]!.body as { browser_key?: string }).browser_key;
  expect(second).toMatch(/^[0-9a-f]{32}$/);
  expect(second).not.toBe(first);
});

test("with Global Privacy Control a mark is sent without a key and none is kept (#2044)", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(Navigator.prototype, "globalPrivacyControl", { get: () => true, configurable: true });
  });
  await mockLayout(page, layout());
  const sent = await mockFeedback(page);
  await page.goto(PATH);
  await markWord(page, 2, "Wrong");
  await expect(wordButtons(page).nth(2)).toHaveAttribute("data-verdict", "wrong");
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]!.body).toEqual({ v: 1, doc_id: DOC, word_id: expect.any(String), verdict: "wrong" });
  expect(await page.evaluate((k) => window.localStorage.getItem(k), KEY_STORE)).toBeNull();
});

test("a mark that can't be sent stays on the page, says so, and is not retried", async ({ page }) => {
  await mockLayout(page, layout());
  const sent = await mockFeedback(page, 503);
  await page.goto(PATH);
  const words = wordButtons(page);
  await words.nth(2).click();
  await page.getByRole("dialog").getByRole("button", { name: "Right" }).click();
  await expect(words.nth(2)).toHaveAttribute("data-verdict", "right");
  const notice = page.locator(".pv-notice");
  await expect(notice).toContainText("could not be sent");
  await expectAccessible(page);
  // The page still works: a second mark is tried once on its own.
  await words.nth(3).click();
  await page.getByRole("dialog").getByRole("button", { name: "Wrong" }).click();
  await expect(words.nth(3)).toHaveAttribute("data-verdict", "wrong");
  await expect.poll(() => sent.length).toBe(2);
  await page.waitForTimeout(500);
  expect(sent).toHaveLength(2);
  // Both marks are kept for the reader.
  await page.reload();
  await expect(words.nth(2)).toHaveAttribute("data-verdict", "right");
  await expect(words.nth(3)).toHaveAttribute("data-verdict", "wrong");
});

test("only the latest send decides the failure notice when sends finish out of order", async ({ page }) => {
  await mockLayout(page, layout());
  let release!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  let calls = 0;
  await page.route("**/v1/word-feedback", async (route) => {
    // The first send fails, but only after the second has succeeded.
    if (++calls === 1) {
      await held;
      return route.fulfill({
        status: 503,
        contentType: "application/problem+json",
        body: JSON.stringify({ type: "/errors/unavailable", title: "Not available", status: 503 }),
      });
    }
    return route.fulfill({ status: 204 });
  });
  await page.goto(PATH);
  const words = wordButtons(page);
  await words.first().click();
  await page.getByRole("dialog").getByRole("button", { name: "Wrong" }).click();
  await words.nth(1).click();
  await page.getByRole("dialog").getByRole("button", { name: "Right" }).click();
  await expect.poll(() => calls).toBe(2);
  release();
  await page.waitForTimeout(500);
  await expect(page.locator(".pv-notice")).toHaveCount(0);
});

test("a network failure is shown the same way", async ({ page }) => {
  await mockLayout(page, layout());
  await page.route("**/v1/word-feedback", (route) => route.abort());
  await page.goto(PATH);
  const words = wordButtons(page);
  await words.first().click();
  await page.getByRole("dialog").getByRole("button", { name: "Wrong" }).click();
  await expect(words.first()).toHaveAttribute("data-verdict", "wrong");
  await expect(page.locator(".pv-notice")).toContainText("could not be sent");
});

test("a page without a scan offers text only", async ({ page }) => {
  await mockLayout(page, layout(null));
  await page.goto(PATH);
  await expect(wordButtons(page)).toHaveCount(9);
  await expect(page.getByLabel("Text", { exact: true })).toBeChecked();
  await expect(page.getByLabel("Scan", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Text over scan")).toHaveCount(0);
});

test("a page with null image and null engine still renders, with no scan modes", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await mockLayout(page, layout(null, "word", null));
  await page.goto(PATH);
  await expect(wordButtons(page)).toHaveCount(9);
  await expect(page.getByLabel("Scan", { exact: true })).toHaveCount(0);
  await expect(page.locator(".pv-hint")).toContainText("9 words.");
  await expect(page.locator(".pv-hint")).not.toContainText("read by");
  expect(errors).toEqual([]);
});

test("the Library of Congress's layout is drawn and named, and its words take no marks", async ({ page }) => {
  const sent = await mockFeedback(page);
  await mockLayout(page, {
    ...layout(null, "word", null),
    source: "loc",
    units: "alto_inch1200",
    pack: "example.pack",
    stamp: null,
    node: null,
  });
  await page.goto(PATH);
  await expect(wordButtons(page)).toHaveCount(9);
  await expect(page.locator(".pv-hint")).toContainText("9 words from the Library of Congress's OCR of the scan.");
  await expect(page.getByLabel("Scan", { exact: true })).toHaveCount(0);
  await wordButtons(page).first().click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(sent).toEqual([]);
  await expectAccessible(page);
});

test("line-level boxes draw one span per line and turn word marking off", async ({ page }) => {
  await mockLayout(page, layout(SCAN, "line"));
  await page.goto(PATH);
  const words = wordButtons(page);
  await expect(words).toHaveCount(3);
  await expect(words.first()).toHaveText("Liberty bell rung");
  await expect(page.locator(".pv-hint")).toContainText("line-level boxes only");
  await words.first().click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expectAccessible(page);
});

test("a page with no layout yet says so and links to loc.gov", async ({ page }) => {
  await mockLayout(page, { type: "/errors/not-found", title: "Not found", status: 404 }, 404);
  await page.goto(PATH);
  await expect(page.getByRole("heading", { name: "No layout for this page yet" })).toBeVisible();
  await expect(page.getByRole("link", { name: "the Library of Congress", exact: true })).toHaveAttribute(
    "href",
    "https://www.loc.gov/resource/sn85055101/1917-04-03/ed-1/?sp=3",
  );
  await expectAccessible(page);
});

test("a failing API shows an error with a way to try again", async ({ page }) => {
  let calls = 0;
  await page.route(LAYOUT_ROUTE, (route) => {
    calls++;
    return calls <= 3
      ? route.fulfill({ status: 500, contentType: "application/problem+json", body: '{"title":"Broken","status":500}' })
      : route.fulfill({ json: layout() });
  });
  await page.goto(PATH);
  await expect(page.getByRole("alert")).toContainText("could not be loaded");
  await expectAccessible(page);
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(wordButtons(page)).toHaveCount(9);
});
