import { readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { indexSummary } from "../src/lib/indexSummary";

// A route callback that calls `route.fetch()` can still be running when the test's last
// assertion passes (a background request from the page). Wait for it, or Playwright fails
// the test with "Test ended" / "Response has been disposed" while it runs.
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "wait" });
});

// SEO smoke tests: the head that search engines and link previews read, the
// page structure once the app renders, and what the API sends crawlers.
// Adapted from goodyeartechnical.com's tests/e2e/seo.spec.js.

const SITE = "https://usnewsmap.com";
const withApi = !!process.env.PW_BASE_URL;
const PUBLIC = fileURLToPath(new URL("../public/", import.meta.url));
// The blog's posts, which the sitemap lists after the fixed pages.
const blog = JSON.parse(readFileSync(new URL("../src/blog/posts.json", import.meta.url), "utf8")) as {
  posts: { slug: string }[];
};

async function content(page: Page, selector: string) {
  return page.locator(selector).getAttribute("content");
}

test.describe("home page head and structure", () => {
  test.beforeEach(async ({ page }) => {
    await page.goto("/");
  });

  test("title and meta description", async ({ page }) => {
    await expect(page).toHaveTitle("US News Map: historic American newspaper search");
    expect(await content(page, 'meta[name="description"]')).toBeTruthy();
  });

  test("canonical link points at the home page", async ({ page }) => {
    await expect(page.locator('link[rel="canonical"]')).toHaveAttribute("href", `${SITE}/`);
  });

  test("Open Graph and Twitter card tags", async ({ page }) => {
    expect(await content(page, 'meta[property="og:type"]')).toBe("website");
    expect(await content(page, 'meta[property="og:site_name"]')).toBe("US News Map");
    expect(await content(page, 'meta[property="og:title"]')).toBeTruthy();
    expect(await content(page, 'meta[property="og:description"]')).toBeTruthy();
    expect(await content(page, 'meta[property="og:url"]')).toBe(`${SITE}/`);
    expect(await content(page, 'meta[property="og:image"]')).toBe(`${SITE}/og-image.png`);
    expect(await content(page, 'meta[property="og:image:width"]')).toBe("1200");
    expect(await content(page, 'meta[property="og:image:height"]')).toBe("630");
    expect(await content(page, 'meta[property="og:image:alt"]')).toBeTruthy();
    expect(await content(page, 'meta[name="twitter:card"]')).toBe("summary_large_image");
  });

  test("the share image is served", async ({ request }) => {
    const image = await request.get("/og-image.png");
    expect(image.status()).toBe(200);
    expect(image.headers()["content-type"]).toBe("image/png");
  });

  test("exactly one h1 once the app renders, and the static text is gone", async ({ page }) => {
    await expect(page.getByRole("heading", { level: 1 })).toContainText("newspapers");
    await expect(page.locator("h1")).toHaveCount(1);
    // The static description's <noscript> is gone with the rest of it.
    await expect(page.locator("#root noscript")).toHaveCount(0);
  });

  test("every JSON-LD block parses and declares the schema.org context", async ({ page }) => {
    const blocks = await page
      .locator('script[type="application/ld+json"]')
      .evaluateAll((scripts) => scripts.map((s) => s.textContent ?? ""));
    expect(blocks.length).toBeGreaterThan(0);
    for (const raw of blocks) {
      const data = JSON.parse(raw);
      expect(data["@context"]).toBe("https://schema.org");
      expect(data["@type"]).toBeTruthy();
    }
  });
});

test("the static description is in the HTML before the app runs", async ({ request }) => {
  const html = await (await request.get("/")).text();
  expect(html).toContain("Chronicling America");
  expect(html).toContain('href="https://goodyeartechnical.com/"');
});

test("the footer has its index counts on first render and reload without fetching metadata", async ({ page }) => {
  test.skip(!withApi, "the API embeds the published index metadata");
  const metaRequests: string[] = [];
  await page.route("**/v1/meta", (route) => {
    metaRequests.push(route.request().url());
    return route.abort();
  });
  await page.addInitScript(() => {
    new MutationObserver((_, observer) => {
      const footer = document.querySelector("footer.credits");
      if (footer) {
        document.documentElement.dataset.firstFooter = footer.textContent ?? "";
        observer.disconnect();
      }
    }).observe(document, { childList: true, subtree: true });
  });
  await page.goto("/");
  for (let load = 0; load < 2; load++) {
    const meta = JSON.parse((await page.locator("#site-meta").textContent())!);
    const summary = indexSummary(meta);
    await expect(page.locator("footer.credits")).toContainText(summary);
    await expect.poll(() => page.locator("html").getAttribute("data-first-footer")).toContain(summary);
    expect(metaRequests).toEqual([]);
    if (load === 0) await page.reload();
  }
});

test("the interactive homepage links every sitemap search after React mounts", async ({ page, request }) => {
  test.skip(!withApi, "the API provides the admitted search links");
  await page.goto("/");
  await expect(page.getByRole("searchbox", { name: "Word or phrase" })).toBeVisible();
  await expect(page.locator("#site-fallback")).toHaveCount(0);
  const cards = page.locator("ul.examples a.example");
  const xml = await (await request.get("/sitemap.xml")).text();
  const searches = [...xml.matchAll(/<loc>https:\/\/usnewsmap\.com(\/examples\/[^<]+)<\/loc>/g)].map((match) =>
    match[1]!.replaceAll("&amp;", "&"),
  );
  await expect(cards).toHaveCount(xml.includes("<lastmod>") ? Math.min(3, searches.length) : 3);
  while (await page.getByRole("button", { name: "Show more examples" }).count()) {
    await page.getByRole("button", { name: "Show more examples" }).click();
  }
  if (xml.includes("<lastmod>")) expect(searches.length).toBeGreaterThan(0);
  // Every sitemap search is linked from "Browse examples by era"; the cards
  // show those over every language's papers, and "by language" the others.
  const byEra = page.getByRole("navigation", { name: "Example searches by era", includeHidden: true });
  const byLanguage = page.getByRole("navigation", { name: "Example searches by language", includeHidden: true });
  for (const href of searches) {
    await expect(byEra.locator(`a[href="${href}"]`)).toHaveCount(1);
    const card = page.locator(`ul.examples a.example[href="${href}"]`);
    const inLanguage = byLanguage.locator(`a[href="${href}"]`);
    expect((await card.count()) + (await inLanguage.count()), href).toBe(1);
    if (await card.count()) await expect(card).toBeVisible();
  }
  const accessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(accessibility.violations).toEqual([]);
});

test("curated searches expose top-city results and homepage links without JavaScript", async ({ browser }) => {
  test.skip(!withApi, "the API renders the search preview");
  test.setTimeout(60_000);
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  try {
    await page.goto(`${process.env.PW_BASE_URL}/`);
    const home = page.getByRole("navigation", { name: "Common newspaper searches" });
    await expect(home.locator("details")).not.toHaveAttribute("open", "");
    await home.locator("summary").click();
    const gold = home.locator('a.example[href="/examples/cross-of-gold"]');
    await expect(gold).toContainText("Cross of Gold, 1896");
    await gold.click();
    const samples = page.getByRole("region", { name: "Sample results" });
    await expect(samples).toContainText("has the most hits");
    await expect(samples.locator("ol > li")).toHaveCount(10);
    await expect(samples).toContainText("cross of gold");
    await expect(samples).toContainText("1896-07-18");
    const map = page.getByRole("img", { name: "Map and timeline of newspaper matches for Cross of Gold, 1896" });
    await expect(map).toBeVisible();
    // The API renders this map on demand with two render slots and answers 503 with
    // Retry-After: 10 when both are busy (other tests share this server). A script-free
    // page never retries, so the broken image stays broken: ask for the same URL again.
    await expect
      .poll(
        () =>
          map.evaluate((image: HTMLImageElement) => {
            if (image.complete && image.naturalWidth === 1200) return true;
            if (image.complete) image.src = image.getAttribute("src") ?? "";
            return false;
          }),
        { timeout: 50_000, intervals: [500, 1_000, 2_000, 5_000] },
      )
      .toBe(true);
  } finally {
    await context.close();
  }
});

test("sitemap searches remain readable when an extension blocks scripts", async ({ page }) => {
  test.skip(!withApi, "the API renders the search landing page");
  // As uBlock Origin's "Disable JavaScript": `@media (scripting)` stays enabled.
  await page.route("**/*", async (route) => {
    const request = route.request();
    if (request.resourceType() === "script") return route.abort();
    if (!request.isNavigationRequest()) return route.continue();
    const response = await route.fetch();
    await route.fulfill({
      response,
      headers: { ...response.headers(), "content-security-policy": "script-src http: https:" },
    });
  });
  await page.goto("/examples/cross-of-gold");
  const landing = page.locator("#search-landing");
  await expect(landing).toBeVisible();
  await expect(landing.getByRole("heading", { level: 1 })).toHaveText("Cross of Gold, 1896, in American newspapers");
  await expect(landing.getByRole("region", { name: "Sample results" }).locator("ol > li")).toHaveCount(10);
});

test("an example's results are headed by its name and show its summary once", async ({ page }) => {
  test.skip(!withApi, "the API renders the example's section");
  await page.goto("/examples/cross-of-gold");
  await expect(page.getByTestId("map")).toBeVisible({ timeout: 50_000 });
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Cross of Gold, 1896");
  await expect(page.locator(".example-summary")).toBeVisible();
  await expect(page.locator("#search-about .written-summary")).toBeHidden();
  const options = page.getByRole("button", { name: /^Options/ });
  await expect(options).toHaveAttribute("aria-expanded", "false");
  // One footer, after everything else on the page.
  const footer = page.locator("footer.credits");
  await expect(footer).toHaveCount(1);
  const [links, end] = [await page.locator("#related-searches").boundingBox(), await footer.boundingBox()];
  expect(end!.y).toBeGreaterThanOrEqual(links!.y + links!.height);
  const accessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(accessibility.violations).toEqual([]);
});

test("sitemap searches remain readable with JavaScript enabled and API access blocked", async ({ page }) => {
  test.skip(!withApi, "the API renders the search landing page");
  const apiRequests: string[] = [];
  await page.route("**/v1/**", (route) => {
    apiRequests.push(route.request().url());
    return route.abort();
  });
  await page.goto("/examples/cross-of-gold");
  const landing = page.locator("#search-landing");
  const samples = landing.getByRole("region", { name: "Sample results" });
  await expect(landing.getByRole("heading", { level: 1 })).toHaveText("Cross of Gold, 1896, in American newspapers");
  await expect(samples).toBeVisible();
  await expect(samples.locator("ol > li")).toHaveCount(10);
  await expect(samples).toContainText("1896-07-18");
  await expect(page.locator("#root")).toBeHidden();
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  await expect(landing.getByRole("img", { name: /Map and timeline/ })).toBeVisible();
  await expect(page.getByRole("main")).toHaveCount(1);
  await expect.poll(() => apiRequests.some((url) => new URL(url).pathname === "/v1/places")).toBe(true);
  await expect(samples).toBeVisible();
  await expect(samples.locator("ol > li")).toHaveCount(10);
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
});

test("JavaScript browsers skip the static view before the bundle loads and show controls before API readiness", async ({
  page,
}) => {
  test.skip(!withApi, "the API renders the static map");
  test.setTimeout(60_000);
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let releaseBundle: () => void = () => {};
  const bundleGate = new Promise<void>((resolve) => {
    releaseBundle = resolve;
  });
  await page.route(/\/assets\/index-[^/]+\.js$/, async (route) => {
    await bundleGate;
    await route.continue();
  });
  await page.route("**/v1/places?**", async (route) => {
    await gate;
    await route.continue();
  });
  const imageRequests: string[] = [];
  await page.route(/\/(search-map\.png\?|search-preview\/)/, (route) => {
    imageRequests.push(route.request().url());
    return route.abort();
  });
  await page.goto("/examples/cross-of-gold", { waitUntil: "commit" });
  const landing = page.locator("#search-landing");
  await expect(landing).toHaveCount(1);
  await expect(landing).toBeHidden();
  releaseBundle();
  await expect(page.getByRole("searchbox", { name: "Word or phrase" })).toBeVisible();
  await expect(page.locator("#root")).toBeVisible();
  await expect(landing).toBeHidden();
  await expect(page.locator('[data-share-ready="true"]')).toHaveCount(0);
  release();
  await expect(landing).toHaveCount(0, { timeout: 50_000 });
  await expect(page.getByTestId("map")).toBeVisible({ timeout: 50_000 });
  await expect(page.getByTestId("map")).toHaveAttribute("data-basemap-ready", "true");
  await expect(page.getByTestId("map")).toHaveAttribute("data-overlay-ready", "true");
  await expect(page.getByRole("main")).toHaveCount(1);
  await expect(page.getByRole("searchbox", { name: "Word or phrase" })).toHaveValue(
    '"cross of gold" OR "cros of gold" OR "croas of gold" OR "cross of goid"',
  );
  expect(imageRequests).toEqual([]);
});

test("an unknown path shows the not-found page", async ({ page }) => {
  const res = await page.goto("/does-not-exist");
  // vite preview answers every path with the shell and a 200.
  if (withApi) expect(res?.status()).toBe(404);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Page not found");
  await expect(page.locator("h1")).toHaveCount(1);
  await expect(page).toHaveTitle("Page not found · US News Map");
  await page.getByRole("link", { name: "Search the newspapers" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { level: 1 })).toContainText("newspapers");
});

/**
 * robots.txt groups (RFC 9309): consecutive `User-agent` lines share the rules after them.
 * Each group keeps only the lines whose key matches `keys`.
 */
function robotsGroups(body: string, keys = /^(allow|disallow)$/i): Map<string, string[]> {
  const groups = new Map<string, string[]>();
  let agents: string[] = [];
  let inRules = false;
  for (const raw of body.split("\n")) {
    const line = raw.replace(/#.*/, "").trim();
    const m = /^([A-Za-z-]+):\s*(.*)$/.exec(line);
    if (!m) continue;
    const key = m[1] ?? "";
    const value = m[2] ?? "";
    if (key.toLowerCase() === "user-agent") {
      if (inRules) agents = [];
      inRules = false;
      agents.push(value.toLowerCase());
      groups.set(value.toLowerCase(), []);
    } else if (key.toLowerCase() !== "sitemap" && agents.length) {
      inRules = true;
      if (keys.test(key)) for (const a of agents) groups.get(a)?.push(`${key}: ${value}`);
    }
  }
  return groups;
}

test("robots.txt opens the whole site, API included, to every agent and names the sitemap", async ({ request }) => {
  const res = await request.get("/robots.txt");
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toMatch(/^text\/plain/);
  const body = await res.text();
  const groups = robotsGroups(body);
  expect([...groups.keys()]).toEqual(["*"]);
  expect(groups.get("*")).toEqual(["Allow: /"]);
  expect(body).not.toMatch(/^Disallow:/im);
  expect(body).toMatch(new RegExp(`^Sitemap: ${SITE}/sitemap\\.xml$`, "m"));
});

test("robots.txt names the page-view sitemap index", async ({ request }) => {
  const robots = await (await request.get("/robots.txt")).text();
  expect(robots).toMatch(new RegExp(`^Sitemap: ${SITE}/sitemap-pages\\.xml$`, "m"));
});

test("the page-view sitemap index is XML", async ({ request }) => {
  test.skip(!withApi, "the API serves the page-view sitemaps");
  const res = await request.get("/sitemap-pages.xml");
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toMatch(/^application\/xml/);
  expect(await res.text()).toContain("<sitemapindex");
});

test("robots.txt states Content Signals for search, AI input and AI training", async ({ request }) => {
  const groups = robotsGroups(await (await request.get("/robots.txt")).text(), /^content-signal$/i);
  expect([...groups.keys()]).toEqual(["*"]);
  expect(groups.get("*")).toEqual(["Content-Signal: search=yes, ai-input=yes, ai-train=yes"]);
});

test("llms.txt is plain text that describes the site and the API", async ({ request }) => {
  const res = await request.get("/llms.txt");
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toMatch(/^text\/plain/);
  expect(res.headers()["x-robots-tag"]).toBeUndefined();
  const body = await res.text();
  expect(body).toMatch(/^# US News Map\n/);
  expect(body).toMatch(/^> /m);
  expect(body).toContain("https://api.usnewsmap.com/v1");
  for (const route of ["meta", "aggregate", "hits", "places", "coverage", "status", "openapi.json"]) {
    expect(body).toContain(`/v1/${route}`);
  }
});

test("every page tells AI agents to search the newspapers with the API", async ({ request }) => {
  for (const path of ["/", "/privacy", "/examples/antietam"]) {
    const html = await (await request.get(path)).text();
    const tag = (name: string) => html.match(new RegExp(`<meta\\s+name="agent:${name}"\\s+content="([^"]*)"`))?.[1];
    expect(tag("endpoint"), path).toBe(`${SITE}/v1/aggregate?via=agent-tag&q={query}`);
    expect(tag("method"), path).toBe("GET");
    expect(tag("documentation"), path).toBe(`${SITE}/llms.txt`);
    expect(tag("instructions"), path).toContain("/v1/hits");
  }
});

test("the API's OpenAPI document is served on the site's origin too", async ({ request }) => {
  const res = await request.get("/v1/openapi.json");
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toMatch(/^application\/json/);
  const doc = await res.json();
  expect(doc.openapi).toBe("3.1.0");
  expect(doc.servers.map((s: { url: string }) => s.url)).toContain(SITE);
  expect(Object.keys(doc.paths)).toContain("/v1/aggregate");
});

test("sitemap.xml lists canonical static pages and only evaluated search pages", async ({ request }) => {
  const res = await request.get("/sitemap.xml");
  expect(res.status()).toBe(200);
  expect(res.headers()["content-type"]).toMatch(/xml/);
  const xml = await res.text();
  const locs = [...xml.matchAll(/<loc>([^<]+)<\/loc>/g)].map((m) => m[1]!);
  // The blog's index and each post, in posts.json's order, follow the fixed pages.
  const staticPages = [
    `${SITE}/`,
    `${SITE}/privacy`,
    `${SITE}/datasets`,
    `${SITE}/credits`,
    `${SITE}/blog`,
    ...blog.posts.map((post) => `${SITE}/blog/${post.slug}`),
  ];
  if (!xml.includes("<lastmod>")) {
    expect(locs, "no-backend fallback cannot verify search eligibility").toEqual(staticPages);
  } else {
    expect(locs).toEqual(expect.arrayContaining(staticPages));
    expect(new Set(locs).size).toBe(locs.length);
    expect(
      locs.every((url) => staticPages.includes(url) || /^https:\/\/usnewsmap\.com\/examples\/[a-z0-9-]+$/.test(url)),
    ).toBe(true);
  }
  if (withApi) {
    for (const loc of locs) {
      const page = await request.get(loc.replace(SITE, ""), { maxRedirects: 0 });
      expect(page.status(), loc).toBe(200);
      expect(page.headers()["x-robots-tag"], loc).toBeUndefined();
      const html = await page.text();
      expect(html, loc).toContain(`<link rel="canonical" href="${loc}" />`);
      if (loc.startsWith(`${SITE}/examples/`)) {
        expect(html, loc).not.toContain("No matching newspaper pages.");
        expect(html, loc).toContain('aria-label="Sample results"');
        expect(html, loc).toContain("<ol>");
      }
    }
  }
});

test("the privacy page renders, with links to it from the other pages", async ({ page }) => {
  await page.route(/tiles\.openfreemap\.org\/|\/basemap\/[^/]+\/style\.json$/, (route) =>
    route.fulfill({ status: 404 }),
  );
  await page.goto("/privacy");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Privacy");
  await expect(page.locator("h1")).toHaveCount(1);
  await expect(page).toHaveTitle("Privacy and data handling · US News Map");
  for (const path of ["/", "/datasets", "/does-not-exist"]) {
    await page.goto(path);
    await expect(page.getByRole("link", { name: "Privacy" }), path).toHaveAttribute("href", "/privacy");
  }
});

test("the IndexNow key file holds the key", async ({ request }) => {
  const names = readdirSync(PUBLIC).filter((f) => /^[0-9a-f]{32}\.txt$/.test(f));
  expect(names).toHaveLength(1);
  const key = names[0]!.replace(/\.txt$/, "");
  expect(readFileSync(`${PUBLIC}${key}.txt`, "utf8")).toBe(key);
  const res = await request.get(`/${key}.txt`);
  expect(res.status()).toBe(200);
  expect(await res.text()).toBe(key);
});

test.describe("what the API tells crawlers", () => {
  test.skip(!withApi, "only when the API serves the build (CI)");

  test("unknown paths are 404s with the app shell", async ({ request }) => {
    const res = await request.get("/does-not-exist");
    expect(res.status()).toBe(404);
    expect(res.headers()["content-type"]).toContain("text/html");
    expect(await res.text()).toContain('id="root"');
    expect((await request.get("/datasets")).status()).toBe(200);
  });

  test("the old status path redirects to the dataset details (#294)", async ({ request }) => {
    for (const [url, location] of [
      ["/status", "/datasets"],
      ["/status/?x=1", "/datasets?x=1"],
    ] as const) {
      const res = await request.get(url, { maxRedirects: 0 });
      expect(res.status(), url).toBe(301);
      expect(res.headers()["location"], url).toBe(location);
      expect(res.headers()["x-robots-tag"], url).toBe("noindex");
    }
    expect((await request.get("/status")).url()).toMatch(/\/datasets$/);
  });

  test("uncurated searches, filtered permalinks and page views without text are noindex; site pages are not", async ({
    request,
  }) => {
    for (const url of [
      "/search/x",
      "/search/cross-of-gold",
      "/examples/whigs?tab=table",
      // The test API holds no text for this page; a variant is noindex whatever it holds.
      "/page/sn85055101_1917-04-03_ed-1_seq-3",
      "/page/sn85055101_1917-04-03_ed-1_seq-3?viewer=https://www.loc.gov/x",
    ]) {
      const res = await request.get(url);
      expect(res.status(), url).toBe(200);
      expect(res.headers()["x-robots-tag"], url).toBe("noindex");
    }
    for (const url of ["/", "/datasets", "/credits", "/privacy", "/blog", `/blog/${blog.posts[0]!.slug}`]) {
      const page = await request.get(url);
      expect(page.headers()["x-robots-tag"], url).toBeUndefined();
    }
  });

  test("example URLs render saved searches directly and keep their address on reload", async ({ page, request }) => {
    const path = "/examples/cross-of-gold";
    const response = await request.get(path, { maxRedirects: 0 });
    expect(response.status()).toBe(200);
    expect(response.headers()["location"]).toBeUndefined();
    if (withApi) {
      const html = await response.text();
      expect(html).toContain(`<link rel="canonical" href="${SITE}${path}" />`);
      expect(html).toContain('<meta property="og:url" content="https://usnewsmap.com/examples/cross-of-gold" />');
    }
    const searches: URL[] = [];
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (url.pathname === "/v1/aggregate") searches.push(url);
    });
    await page.goto(path);
    for (let load = 0; load < 2; load++) {
      await expect(page.getByRole("searchbox", { name: "Word or phrase" })).toHaveValue(
        '"cross of gold" OR "cros of gold" OR "croas of gold" OR "cross of goid"',
      );
      await expect(page).toHaveURL(/\/examples\/cross-of-gold(?:\?|$)/);
      await expect(page).toHaveTitle("Cross of Gold, 1896, in American newspapers · US News Map");
      await expect(page.locator('link[rel="canonical"]')).toHaveAttribute("href", `${SITE}${path}`);
      await expect.poll(() => searches.length).toBeGreaterThan(0);
      for (const url of searches) {
        expect(url.searchParams.get("q")).toBe(
          '"cross of gold" OR "cros of gold" OR "croas of gold" OR "cross of goid"',
        );
        expect(url.searchParams.get("from")).toBe("1896-06-01");
        expect(url.searchParams.get("to")).toBe("1896-12-31");
        expect(url.searchParams.get("bucket")).toBe("week");
      }
      if (load === 0) {
        searches.length = 0;
        await page.reload();
      }
    }
    const unknown = await page.goto("/examples/not-a-curated-example");
    if (withApi) expect(unknown?.status()).toBe(404);
    await expect(page.getByRole("heading", { level: 1 })).toHaveText("Page not found");
  });

  test("legacy searches redirect without losing filters", async ({ request }) => {
    const res = await request.get("/?q=%22cross+of+gold%22&tab=table", { maxRedirects: 0 });
    expect(res.status()).toBe(301);
    expect(res.headers()["location"]).toBe("/search/cross-of-gold?tab=table");
  });

  test("the privacy page is indexable and names itself in the head", async ({ request }) => {
    const res = await request.get("/privacy");
    expect(res.status()).toBe(200);
    expect(res.headers()["x-robots-tag"]).toBeUndefined();
    const html = await res.text();
    expect(html).toContain("<title>Privacy and data handling · US News Map</title>");
    expect(html).toContain(`<link rel="canonical" href="${SITE}/privacy" />`);
    expect(html).toContain(`<meta property="og:url" content="${SITE}/privacy" />`);
  });
});
