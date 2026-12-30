import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import BlogPage from "./BlogPage";
import manifest from "./posts.json";
import { longDate, postForPath, postHeadline, postPath, POSTS } from "./posts";

const texts = import.meta.glob("./posts/*.mdx", { query: "?raw", import: "default", eager: true });
const images = import.meta.glob("../../public/blog-images/*", { query: "?url", import: "default" });

describe("the blog's posts", () => {
  it("each have a text file, a dated slug and a head within a search result's limits", () => {
    expect(Object.keys(texts).sort()).toEqual(POSTS.map((post) => `./posts/${post.slug}.mdx`).sort());
    for (const post of manifest.posts) {
      // The API reads the same file and refuses any other field (site/blog.rs).
      expect(Object.keys(post).filter((key) => !["headline", "imageAlt"].includes(key))).toEqual([
        "date",
        "description",
        "slug",
        "title",
      ]);
      // Only where the page's heading says more than the title has room for.
      if ("headline" in post) expect([...post.headline!].length).toBeGreaterThan([...post.title].length);
      expect(post.slug).toMatch(/^\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*$/);
      expect(post.slug.startsWith(post.date)).toBe(true);
      // A real calendar day: "2026-13-01" would show as "Invalid Date".
      expect(new Date(`${post.date}T00:00:00Z`).toISOString().slice(0, 10)).toBe(post.date);
      // The API's limits (site/blog.rs), kept here because a new post alone skips the Rust job.
      expect([...post.title].length).toBeGreaterThanOrEqual(16);
      // Lengths in code points, as the API counts them (site/blog.rs), not UTF-16 units.
      expect([...`${post.title} · US News Map`].length).toBeLessThanOrEqual(60);
      expect([...post.description].length).toBeGreaterThanOrEqual(110);
      expect([...post.description].length).toBeLessThanOrEqual(160);
    }
  });

  it("have a preview image of the right size exactly where they describe one", () => {
    const described = POSTS.filter((post) => post.imageAlt?.trim());
    expect(Object.keys(images).sort()).toEqual(
      described.map((post) => `../../public/blog-images/${post.slug}.png`).sort(),
    );
    expect(POSTS.filter((post) => "imageAlt" in post)).toEqual(described);
    // The size index.html states, checked here because a new post alone skips the Rust job.
    for (const post of described) {
      const png = readFileSync(`public/blog-images/${post.slug}.png`);
      expect(png.toString("latin1", 0, 8), post.slug).toBe("\x89PNG\r\n\x1a\n");
      expect([png.readUInt32BE(16), png.readUInt32BE(20)], post.slug).toEqual([1200, 630]);
    }
  });

  it("are found by path and listed newest first", () => {
    const post = POSTS[0]!;
    expect(postForPath(postPath(post))).toBe(post);
    expect(postForPath(`${postPath(post)}/`)).toBe(post);
    expect(postForPath("/blog")).toBeNull();
    expect(postForPath("/blog/no-such-post")).toBeNull();
    expect(POSTS.map((p) => p.date)).toEqual(
      POSTS.map((p) => p.date)
        .sort()
        .reverse(),
    );
    expect(longDate("2026-12-13")).toBe("13 December 2026");
  });

  it("use no em dash, as the rest of the site's text", () => {
    for (const text of Object.values(texts)) expect(text).not.toContain("—");
  });
});

describe("BlogPage", () => {
  afterEach(cleanup);

  it("lists every post with a link and its date", () => {
    render(<BlogPage post={null} />);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Blog");
    expect(document.title).toBe("Blog: search and OCR updates · US News Map");
    for (const post of POSTS) {
      expect(screen.getByRole("link", { name: postHeadline(post) })).toHaveProperty("pathname", postPath(post));
      expect(screen.getByText(longDate(post.date))).toBeTruthy();
    }
  });

  it("shows a post's longer headline on the page and its title in the tab", () => {
    const post = { ...POSTS[0]!, headline: "A headline with more room than the title", title: "A short title" };
    render(<BlogPage post={post} />);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(post.headline);
    expect(document.title).toBe("A short title · US News Map");
  });

  it("shows a post under its title, with its charts' values as text", async () => {
    const post = postForPath("/blog/2026-12-13-update")!;
    render(<BlogPage post={post} />);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(post.title);
    expect(document.title).toBe(`${post.title} · US News Map`);
    expect(
      await screen.findByRole("heading", { level: 2, name: "Volunteer computing and transcription" }),
    ).toBeTruthy();
    expect(screen.getByText("Pages by language, the ten largest after English")).toBeTruthy();
    expect(screen.getByText("15,661")).toBeTruthy();
    expect(screen.getByText("4.62%")).toBeTruthy();
  });
});
