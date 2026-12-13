import { readFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const { posts: POSTS } = JSON.parse(readFileSync(new URL("../src/blog/posts.json", import.meta.url), "utf8")) as {
  posts: { description: string; slug: string; title: string }[];
};

// Set when the tests run against the API, which serves each page's own head and status.
const withApi = !!process.env.PW_BASE_URL;

test("the blog lists its posts and opens one with its charts", async ({ page }) => {
  await page.goto("/blog");
  await expect(page).toHaveTitle("Blog: weekly search and OCR updates · US News Map");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Blog");
  await page.getByRole("link", { name: "Weekly update: the index at 23.8 million pages" }).click();
  await expect(page).toHaveURL(/\/blog\/2026-12-13-weekly-update$/);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Weekly update: the index at 23.8 million pages");
  await expect(page.getByRole("heading", { level: 2, name: "Volunteer computing" })).toBeVisible();
  const chart = page.locator("figure", { hasText: "Pages in the index on five dates in 2026" });
  await expect(chart.getByText("2.75M")).toBeVisible();
  // The tallest bar is drawn, and taller than the first version's.
  const heights = await chart
    .locator(".blog-columns__bar")
    .evaluateAll((bars) => bars.map((bar) => bar.getBoundingClientRect().height));
  expect(heights).toHaveLength(5);
  // Heights are in proportion to the values: 2.75M against 23.7M, and 6.56M between them.
  expect(heights[0]! / heights[2]!).toBeCloseTo(2747479 / 23722885, 1);
  expect(heights[1]! / heights[2]!).toBeCloseTo(6557925 / 23722885, 1);
  const weekly = await page
    .locator("figure", { hasText: "Tasks returned successfully" })
    .locator(".blog-columns__bar")
    .evaluateAll((bars) => bars.map((bar) => bar.getBoundingClientRect().height));
  expect(weekly[2]! / weekly[1]!).toBeCloseTo(11481 / 15661, 1);
  // Each level bar sits in its own row, under or beside its label.
  const rows = await page
    .locator("figure", { hasText: "Character error rate on 115 held-out German pages" })
    .locator("li")
    .evaluateAll((items) =>
      items.map((item) => {
        const label = item.querySelector(".blog-bars__label")!.getBoundingClientRect();
        const track = item.querySelector(".blog-bars__track")!.getBoundingClientRect();
        return track.top - label.top;
      }),
    );
  for (const gap of rows) expect(Math.abs(gap)).toBeLessThan(60);
  const accessibility = await new AxeBuilder({ page }).analyze();
  expect(accessibility.violations).toEqual([]);
});

test("the home page links to the blog", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("footer.credits").getByRole("link", { name: "Blog" })).toHaveAttribute("href", "/blog");
});

test("the API serves each blog page with its own head, and no page for an unknown post", async ({ page, request }) => {
  test.skip(!withApi, "the API writes each page's head and status");
  const index = await request.get("/blog");
  expect(index.status()).toBe(200);
  expect(await index.text()).toContain("<title>Blog: weekly search and OCR updates · US News Map</title>");
  // Every post in the list, so a new one is checked as it is added.
  expect(POSTS.length).toBeGreaterThan(0);
  for (const { description, slug, title } of POSTS) {
    const post = await request.get(`/blog/${slug}`);
    expect(post.status(), slug).toBe(200);
    expect(post.headers()["x-robots-tag"], slug).toBeUndefined();
    // Read from the parsed page, so text the API escapes (an ampersand, an apostrophe) compares
    // as written and each value comes from its own tag.
    await page.setContent(await post.text());
    await expect(page).toHaveTitle(`${title} · US News Map`);
    await expect(page.locator('meta[name="description"]')).toHaveAttribute("content", description);
    await expect(page.locator('link[rel="canonical"]')).toHaveAttribute("href", `https://usnewsmap.com/blog/${slug}`);
  }
  expect((await request.get("/blog/no-such-post")).status()).toBe(404);
});
