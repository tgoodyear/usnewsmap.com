/**
 * The blog's posts. `posts.json` names each one (the API reads the same file
 * for its page list and page heads, `crates/usnm-api/src/site/blog.rs`); a
 * post's text is the MDX file `posts/<slug>.mdx`. A slug is lowercase letters,
 * digits and hyphens and starts with the post's date. `title` is short enough for
 * the browser tab and a search result; a post may have a longer `headline` for the
 * page itself. A post with `imageAlt` has its own link preview image, described by
 * that text: `web/public/blog-images/<slug>.png`, 1200 by 630 pixels. Only the API
 * uses it, in the page's head.
 */
import manifest from "./posts.json";

export type Post = {
  date: string;
  description: string;
  headline?: string;
  imageAlt?: string;
  slug: string;
  title: string;
};

export const BLOG_PATH = "/blog";

/** Newest first. */
export const POSTS: Post[] = [...manifest.posts].sort((a, b) => b.date.localeCompare(a.date));

export function postPath(post: Post): string {
  return `${BLOG_PATH}/${post.slug}`;
}

/** A post's name as the blog's pages show it. */
export function postHeadline(post: Post): string {
  return post.headline ?? post.title;
}

/** The post at `/blog/<slug>`, with or without a trailing slash. */
export function postForPath(pathname: string): Post | null {
  const match = /^\/blog\/([a-z0-9-]+)\/?$/.exec(pathname);
  return (match && POSTS.find((post) => post.slug === match[1])) || null;
}

/** A post's date as written on the page: 13 December 2026. */
export function longDate(date: string): string {
  return new Date(`${date}T12:00:00Z`).toLocaleDateString("en-GB", {
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  });
}
