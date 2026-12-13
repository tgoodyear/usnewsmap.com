import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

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
  expect(heights[2]!).toBeGreaterThan(heights[0]! * 5);
  const accessibility = await new AxeBuilder({ page }).analyze();
  expect(accessibility.violations).toEqual([]);
});

test("the home page links to the blog", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("footer.credits").getByRole("link", { name: "Blog" })).toHaveAttribute("href", "/blog");
});

test("the API serves each blog page with its own head, and no page for an unknown post", async ({ request }) => {
  test.skip(!withApi, "the API writes each page's head and status");
  const index = await request.get("/blog");
  expect(index.status()).toBe(200);
  expect(await index.text()).toContain("<title>Blog: weekly search and OCR updates · US News Map</title>");
  const post = await request.get("/blog/2026-12-13-weekly-update");
  expect(post.status()).toBe(200);
  expect(post.headers()["x-robots-tag"]).toBeUndefined();
  const html = await post.text();
  expect(html).toContain("<title>Weekly update: the index at 23.8 million pages · US News Map</title>");
  expect(html).toContain('href="https://usnewsmap.com/blog/2026-12-13-weekly-update"');
  expect((await request.get("/blog/no-such-post")).status()).toBe(404);
});
