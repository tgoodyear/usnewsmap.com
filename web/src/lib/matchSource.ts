import type { HitItem } from "../api/types";

// Which OCR a search matched (#218, #925). The API says so only for a version
// that searches American Stories' text too, or keeps the Library of Congress's
// text beside ours on the pages our OCR replaced it on; without either these
// say nothing.

/** The badge on a page that matched only in American Stories' text. */
export const AMERICAN_STORIES_BADGE = "American Stories OCR";

/**
 * Why a page carries the American Stories badge, or null when it doesn't:
 * the page matched in American Stories' text and not in LoC's. The snippet's
 * source decides the middle sentence.
 */
export function americanStoriesNote(h: Pick<HitItem, "matched_in" | "snippet_source">): string | null {
  const m = h.matched_in;
  if (!m || m.length !== 1 || m[0] !== "american_stories") return null;
  const snippet =
    h.snippet_source === "american_stories"
      ? "The snippet comes from that text."
      : "The snippet comes from the Library of Congress text, which matches only part of the search.";
  return (
    "The Library of Congress text for this page doesn't contain the match. " +
    "It was found in American Stories (Dell et al. 2023), a second machine reading of Chronicling America's scans. " +
    `${snippet} The page image at the Library of Congress shows what was printed.`
  );
}

/** The badge on a page that matched in the Library of Congress's text, not in ours. */
export const LOC_ORIGINAL_BADGE = "Library of Congress OCR";

/**
 * Why a page carries the Library of Congress badge, or null when it doesn't:
 * the page's own text is our OCR, which replaced the Library of Congress text,
 * and the search matched in the Library of Congress text and not in ours. The
 * snippet's source decides the second sentence.
 */
export function locOriginalNote(h: Pick<HitItem, "matched_in" | "snippet_source">): string | null {
  const m = h.matched_in;
  // With its long s read as s (#2400) our text has the match, and longSNote says so.
  if (!m || !m.includes("loc_original") || m.includes("loc") || m.includes("long_s")) return null;
  const snippet =
    h.snippet_source === "loc_original"
      ? "The snippet comes from that text."
      : h.snippet_source === "american_stories"
        ? "The snippet comes from American Stories' text."
        : "The snippet comes from our OCR text, which matches only part of the search.";
  return (
    "Our OCR text for this page doesn't contain the match. " +
    "It was found in the Library of Congress OCR text of the page, which the search keeps beside ours. " +
    `${snippet} The page image at the Library of Congress shows what was printed.`
  );
}

/** The badge on a page found by a word whose long s our OCR read as f. */
export const LONG_S_BADGE = "Long s";

/**
 * Why a page carries the long-s badge, or null when it doesn't: its own text
 * matches only with some f's taken as a misread long s (#2400). The API lists
 * `long_s` only then, also beside `loc` when a word comes from each. The
 * snippet still shows the text as read, so the note says why it differs from
 * the search.
 */
export function longSNote(h: Pick<HitItem, "matched_in">): string | null {
  const m = h.matched_in;
  if (!m?.includes("long_s")) return null;
  return (
    "Our OCR may have read a long s (\u017f) as f in a word that matches here. " +
    "On early pages the search also tries such words with an s, by a dictionary rule that is sometimes wrong. " +
    "The text here is shown as our OCR read it. The page image at the Library of Congress shows what was printed."
  );
}

/**
 * The note on the search's page count: how many of the matching pages
 * matched only in American Stories' text. Null when the API doesn't say, or
 * none did, or the count shown isn't every matching page (playback stopped
 * short of the end, or a trailing window): the number is for the whole search.
 */
export function americanStoriesOnlyNote(only: number | undefined, total: number, shown: number): string | null {
  if (only === undefined || only <= 0 || shown !== total) return null;
  const n = only.toLocaleString("en-US");
  return `${n} of the ${total.toLocaleString("en-US")} pages in this search ${only === 1 ? "matches" : "match"} only in American Stories' text (Dell et al. 2023), not in the Library of Congress text.`;
}
