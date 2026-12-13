/**
 * The blog's posts. `posts.json` names each one (the API reads the same file
 * for its page list and page heads, `crates/usnm-api/src/site/blog.rs`); a
 * post's text is the MDX file `posts/<slug>.mdx`. A slug is lowercase letters,
 * digits and hyphens and starts with the post's date.
 */
import manifest from "./posts.json";

export type Post = { date: string; description: string; slug: string; title: string };

export const BLOG_PATH = "/blog";

/** Newest first. */
export const POSTS: Post[] = [...manifest.posts].sort((a, b) => b.date.localeCompare(a.date));

export function postPath(post: Post): string {
  return `${BLOG_PATH}/${post.slug}`;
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
