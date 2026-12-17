/**
 * The page for a path. `/`, `/search/<query>` and known `/examples/<id>` are search, `/datasets`
 * the dataset details, `/privacy` the privacy notice, `/credits` the OCR credits, `/blog` the blog and
 * `/blog/<slug>` one of its posts (`blog/posts.json`), `/page/<doc_id>` one page redrawn in its scan
 * layout (#2026), and anything else not found. The API answers the same paths with 200 and the rest with 404
 * (`is_app_page` in crates/usnm-api/src/site.rs). `/index.html` is the home
 * page's file, which the API serves with a 200, with or without a trailing
 * slash. `/status`, the dataset details' old path, is redirected to
 * `/datasets` by the API; the app shows the same page there too, for a
 * server that doesn't redirect (the dev server). The page names are also the
 * routes `/v1/beacon` accepts (`ROUTES` in crates/usnm-api/src/routes/beacon.rs).
 */
import { BLOG_PATH, postForPath } from "./blog/posts";
import { exampleForPath } from "./examples";

export type Page = "search" | "datasets" | "privacy" | "credits" | "blog" | "page" | "not-found";

/** The dataset details page's path, and its old one (#294). */
export const DATASETS_PATH = "/datasets";
export const OLD_DATASETS_PATH = "/status";

const WORD = /^[\p{L}\p{N}]+$/u;
const SLUG = /^[\p{L}\p{N}]+(?:-[\p{L}\p{N}]+)*$/u;

/**
 * The readable path segment for a plain exact-phrase search: lowercase words
 * joined by hyphens, with any surrounding quotes dropped. Search is
 * case-insensitive and a hyphen inside a word is a word break, so this means
 * what the query did. Null when the query has syntax (operators, wildcards,
 * other punctuation) or the mode is not the default, where quotes matter.
 * Mirrored by `slug_for` in crates/usnm-api/src/site.rs.
 */
export function slugFor(q: string, mode = "phrase"): string | null {
  if (mode !== "phrase") return null;
  let text = q.trim();
  const inner = text.slice(1, -1);
  if (text.length >= 2 && text.startsWith('"') && text.endsWith('"') && !inner.includes('"')) {
    text = inner;
  } else if (text.split(/\s+/).some((w) => w === "AND" || w === "OR" || w === "NOT" || w.startsWith("-"))) {
    return null;
  }
  const words = text.split(/[\s-]+/).filter(Boolean);
  if (words.length === 0 || !words.every((w) => WORD.test(w))) return null;
  // Lowercasing can add a combining mark (İ), which splits a token.
  const lower = words.map((w) => w.toLowerCase());
  return lower.every((w) => WORD.test(w)) ? lower.join("-") : null;
}

/** A single encoded segment preserves spaces, punctuation and search syntax. */
export function searchPath(q: string, mode = "phrase"): string {
  // Browsers normalize dot-only path segments, even when percent-encoded.
  if (!q || q === "." || q === "..") return "/";
  const slug = slugFor(q, mode);
  if (slug) return `/search/${encodeURIComponent(slug)}`;
  // Match the API canonical and CDN normalization of unreserved '~'.
  return `/search/${new URLSearchParams({ q }).toString().slice(2).replace(/\+/g, "%20").replace(/%7E/g, "~")}`;
}

export function queryForPath(pathname: string, mode = "phrase"): string | null {
  const match = /^\/search\/([^/]+)\/?$/.exec(pathname);
  if (!match) return null;
  let q: string;
  try {
    q = decodeURIComponent(match[1]!);
  } catch {
    return null;
  }
  // A lowercase hyphenated segment is a readable slug (see `slugFor`); other
  // modes keep the hyphen, since `well-known` there is one adjacent phrase.
  if (mode === "phrase" && SLUG.test(q) && q === q.toLowerCase()) q = q.replace(/-/g, " ");
  return q.length > 0 && q.length <= 256 && q !== "." && q !== ".." ? q : null;
}

/**
 * The document id in a `/page/<doc_id>` path, decoded, or null. A source-qualified id
 * (`loc:sn85055101_1917-04-03_ed-1_seq-3`) and the bare form are both accepted; nothing
 * else is checked here, since the API answers 404 for an id it has no layout for.
 * Mirrored by `page_doc_id` in crates/usnm-api/src/site.rs.
 */
export function docIdForPath(pathname: string): string | null {
  const match = /^\/page\/([^/]+)\/?$/.exec(pathname);
  if (!match) return null;
  let id: string;
  try {
    id = decodeURIComponent(match[1]!);
  } catch {
    return null;
  }
  return id.length > 0 && id.length <= 200 && id !== "." && id !== ".." && !/[\s/\\?#]/.test(id) ? id : null;
}

/** The path of one page's view. A colon is legal in a path segment, so it stays readable. */
export function pagePath(docId: string): string {
  return `/page/${encodeURIComponent(docId).replace(/%3A/gi, ":")}`;
}

export function pageFor(pathname: string): Page {
  if (exampleForPath(pathname) || queryForPath(pathname) !== null) return "search";
  if (docIdForPath(pathname) !== null) return "page";
  if (postForPath(pathname)) return "blog";
  switch (pathname.replace(/\/+$/, "")) {
    case "":
    case "/index.html":
      return "search";
    case DATASETS_PATH:
    case OLD_DATASETS_PATH:
      return "datasets";
    case "/credits":
      return "credits";
    case "/privacy":
      return "privacy";
    case BLOG_PATH:
      return "blog";
    default:
      return "not-found";
  }
}

/**
 * The address and title of the document as the server sent it, read when the app starts (this
 * module loads with it), before any client-side navigation changes either.
 */
export const SERVED = {
  path: typeof window === "undefined" ? "" : window.location.pathname,
  title: typeof document === "undefined" ? "" : document.title,
};

/** Each page's document title. None of them holds search text. */
export const TITLES: Record<Page, string> = {
  search: "US News Map: historic American newspaper search",
  datasets: "Dataset details and index status · US News Map",
  privacy: "Privacy and data handling · US News Map",
  credits: "OCR engine and model credits · US News Map",
  blog: "Blog: search and OCR updates · US News Map",
  page: "Newspaper page · US News Map",
  "not-found": "Page not found · US News Map",
};
