import { describe, expect, it } from "vitest";
import { americanStoriesNote, americanStoriesOnlyNote, locOriginalNote, longSNote } from "./matchSource";

describe("americanStoriesNote", () => {
  it("explains a page that matched only in American Stories' text, with its snippet", () => {
    expect(americanStoriesNote({ matched_in: ["american_stories"], snippet_source: "american_stories" })).toBe(
      "The Library of Congress text for this page doesn't contain the match. " +
        "It was found in American Stories (Dell et al. 2023), a second machine reading of Chronicling America's scans. " +
        "The snippet comes from that text. The page image at the Library of Congress shows what was printed.",
    );
  });

  it("says when the snippet is still from the Library of Congress text", () => {
    expect(americanStoriesNote({ matched_in: ["american_stories"] })).toMatch(
      /scans\. The snippet comes from the Library of Congress text, which matches only part of the search\. The page image/,
    );
  });

  it("says nothing for a page that matched in LoC's text, in both, or without the field", () => {
    expect(americanStoriesNote({ matched_in: ["loc"] })).toBeNull();
    expect(americanStoriesNote({ matched_in: ["loc", "american_stories"] })).toBeNull();
    expect(americanStoriesNote({})).toBeNull();
  });

  it("never uses an em dash", () => {
    for (const snippet_source of ["american_stories", undefined] as const) {
      expect(americanStoriesNote({ matched_in: ["american_stories"], snippet_source })).not.toMatch(/—/);
    }
  });
});

describe("locOriginalNote", () => {
  it("explains a page that matched only in the Library of Congress text our OCR replaced, with its snippet", () => {
    expect(locOriginalNote({ matched_in: ["loc_original"], snippet_source: "loc_original" })).toBe(
      "Our OCR text for this page doesn't contain the match. " +
        "It was found in the Library of Congress OCR text of the page, which the search keeps beside ours. " +
        "The snippet comes from that text. The page image at the Library of Congress shows what was printed.",
    );
  });

  it("says where the snippet is from when it is not that text", () => {
    expect(
      locOriginalNote({ matched_in: ["american_stories", "loc_original"], snippet_source: "american_stories" }),
    ).toMatch(/beside ours\. The snippet comes from American Stories' text\. The page image/);
    expect(locOriginalNote({ matched_in: ["american_stories", "loc_original"] })).toMatch(
      /beside ours\. The snippet comes from our OCR text, which matches only part of the search\. The page image/,
    );
  });

  it("says nothing for a page that matched in our text, in the original and ours, or without the field", () => {
    expect(locOriginalNote({ matched_in: ["loc"] })).toBeNull();
    expect(locOriginalNote({ matched_in: ["loc", "loc_original"] })).toBeNull();
    expect(locOriginalNote({ matched_in: ["loc", "american_stories", "loc_original"] })).toBeNull();
    expect(locOriginalNote({ matched_in: ["american_stories"] })).toBeNull();
    expect(locOriginalNote({})).toBeNull();
  });

  it("is not the American Stories note, and never uses an em dash", () => {
    const h = { matched_in: ["loc_original" as const], snippet_source: "loc_original" as const };
    expect(americanStoriesNote(h)).toBeNull();
    for (const snippet_source of ["loc_original", "american_stories", undefined] as const) {
      expect(locOriginalNote({ matched_in: ["loc_original"], snippet_source })).not.toMatch(/—/);
    }
  });
});

describe("longSNote", () => {
  it("explains a page found by a word whose f may be a misread long s, with the only badge", () => {
    for (const matched_in of [
      ["long_s"],
      ["long_s", "american_stories"],
      ["long_s", "loc_original"],
      // A word from the text as read and one only corrected ("madifon madison").
      ["loc", "long_s"],
      ["loc", "long_s", "loc_original"],
    ] as const) {
      const h = { matched_in: [...matched_in] };
      expect(longSNote(h)).toMatch(/^Our OCR may have read a long s \(ſ\) as f in a word that matches here\./);
      expect(longSNote(h)).toMatch(/shown as our OCR read it\./);
      expect(longSNote(h)).not.toMatch(/—/);
      expect(locOriginalNote(h)).toBeNull();
      expect(americanStoriesNote(h)).toBeNull();
    }
  });

  it("says nothing when the text as read has the match, or no text needed it", () => {
    expect(longSNote({ matched_in: ["loc"] })).toBeNull();
    expect(longSNote({ matched_in: ["loc", "loc_original"] })).toBeNull();
    expect(longSNote({ matched_in: ["loc_original"] })).toBeNull();
    expect(longSNote({})).toBeNull();
  });
});

describe("americanStoriesOnlyNote", () => {
  it("counts the pages only American Stories' text matched, out of every matching page", () => {
    expect(americanStoriesOnlyNote(1234, 20000, 20000)).toBe(
      "1,234 of the 20,000 pages in this search match only in American Stories' text (Dell et al. 2023), not in the Library of Congress text.",
    );
    expect(americanStoriesOnlyNote(1, 3, 3)).toMatch(/^1 of the 3 pages in this search matches only/);
  });

  it("says nothing when no page or no count", () => {
    expect(americanStoriesOnlyNote(0, 20, 20)).toBeNull();
    expect(americanStoriesOnlyNote(undefined, 20, 20)).toBeNull();
  });

  it("says nothing while the count shown is only part of the search (playback, a trailing window)", () => {
    expect(americanStoriesOnlyNote(5, 20, 12)).toBeNull();
    expect(americanStoriesOnlyNote(5, 20, 0)).toBeNull();
  });
});
