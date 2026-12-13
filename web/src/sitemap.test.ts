// @vitest-environment node
import { afterEach, expect, it } from "vitest";
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { blogFingerprints, pageFingerprint } from "../sitemap";

const root = resolve(".sitemap-test-sources");
afterEach(() => rmSync(root, { recursive: true, force: true }));

it("tracks page copy and shared visible sources, not emitted chunk names or build metadata", () => {
  mkdirSync(resolve(root, "assets"), { recursive: true });
  writeFileSync(resolve(root, "page.tsx"), 'import { Brand } from "./brand"; export const page = <Brand />;');
  writeFileSync(resolve(root, "brand.tsx"), "export const Brand = () => <h1>US News Map</h1>;");
  writeFileSync(resolve(root, "index.html"), "<title>US News Map</title>");
  const first = pageFingerprint(root, "page.tsx");
  writeFileSync(resolve(root, "assets/chunk-new-hash.js"), "generated bundle");
  writeFileSync(resolve(root, "sitemap-pages.json"), '{"generated_at":"different build"}');
  expect(pageFingerprint(root, "page.tsx")).toBe(first);
  writeFileSync(resolve(root, "brand.tsx"), "// Not visible copy.\nexport const Brand=()=> <h1>US News Map</h1>;");
  expect(pageFingerprint(root, "page.tsx")).toBe(first);
  writeFileSync(resolve(root, "brand.tsx"), "export const Brand = () => <h1>New shared copy</h1>;");
  expect(pageFingerprint(root, "page.tsx")).not.toBe(first);
  const shared = pageFingerprint(root, "page.tsx");
  writeFileSync(
    resolve(root, "page.tsx"),
    'import { Brand } from "./brand"; export const page = <><Brand /><p>New page copy</p></>;',
  );
  expect(pageFingerprint(root, "page.tsx")).not.toBe(shared);
  const copy = pageFingerprint(root, "page.tsx");
  writeFileSync(resolve(root, "index.html"), "<!-- source-only note --><title>US News Map</title>");
  expect(pageFingerprint(root, "page.tsx")).not.toBe(copy);
});

it("dates a post by its own entry and text, and the blog's index by the list", () => {
  mkdirSync(resolve(root, "src/blog/posts"), { recursive: true });
  const post = (slug: string, title = `Post ${slug}`) => ({
    date: "2026-12-13",
    description: `About ${slug}`,
    slug,
    title,
  });
  const write = (posts: object[]) =>
    writeFileSync(resolve(root, "src/blog/posts.json"), JSON.stringify({ posts }, null, 2));
  writeFileSync(resolve(root, "src/blog/posts/2026-12-13-a.mdx"), "First post.");
  writeFileSync(resolve(root, "src/blog/posts/2026-12-13-b.mdx"), "Second post.");
  write([post("2026-12-13-a"), post("2026-12-13-b")]);
  const first = blogFingerprints(root);
  expect(Object.keys(first)).toEqual(["/blog", "/blog/2026-12-13-a", "/blog/2026-12-13-b"]);

  // Key order and spacing in posts.json are not changes.
  const { date, description, slug, title } = post("2026-12-13-a");
  writeFileSync(
    resolve(root, "src/blog/posts.json"),
    JSON.stringify({ posts: [{ title, slug, description, date }, post("2026-12-13-b")] }),
  );
  expect(blogFingerprints(root)).toEqual(first);

  // A post's text changes only that post.
  writeFileSync(resolve(root, "src/blog/posts/2026-12-13-a.mdx"), "First post, corrected.");
  const edited = blogFingerprints(root);
  expect(edited["/blog/2026-12-13-a"]).not.toBe(first["/blog/2026-12-13-a"]);
  expect(edited["/blog/2026-12-13-b"]).toBe(first["/blog/2026-12-13-b"]);
  expect(edited["/blog"]).toBe(first["/blog"]);

  // A post's entry changes that post and the list.
  write([post("2026-12-13-a"), post("2026-12-13-b", "Post b, retitled")]);
  const retitled = blogFingerprints(root);
  expect(retitled["/blog/2026-12-13-b"]).not.toBe(edited["/blog/2026-12-13-b"]);
  expect(retitled["/blog/2026-12-13-a"]).toBe(edited["/blog/2026-12-13-a"]);
  expect(retitled["/blog"]).not.toBe(edited["/blog"]);

  // A new post changes the list, not the other posts.
  writeFileSync(resolve(root, "src/blog/posts/2026-12-20-c.mdx"), "Third post.");
  write([post("2026-12-13-a"), post("2026-12-13-b", "Post b, retitled"), post("2026-12-20-c")]);
  const added = blogFingerprints(root);
  expect(added["/blog"]).not.toBe(retitled["/blog"]);
  expect(added["/blog/2026-12-13-a"]).toBe(retitled["/blog/2026-12-13-a"]);
  expect(added["/blog/2026-12-13-b"]).toBe(retitled["/blog/2026-12-13-b"]);
  expect(added["/blog/2026-12-20-c"]).toBeTruthy();
});
