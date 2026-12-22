import { describe, expect, it } from "vitest";
import { languageCounts, languageLabel, languageMix, languageName } from "./languages";

describe("languageName", () => {
  it("names a catalog code", () => {
    expect(languageName("ger")).toBe("German");
    expect(languageName("nob")).toBe("Norwegian Bokmål");
  });

  it("prefers the table over the fallback for a listed code", () => {
    expect(languageName("ger", "Deutsch")).toBe("German");
  });

  it("uses the fallback for an unlisted code, and ignores an empty one", () => {
    expect(languageName("xyz", "Xyzzy")).toBe("Xyzzy");
    expect(languageName("xyz", "")).toBe("Xyz");
  });

  it("title-cases each word of an unlisted name, across spaces and hyphens", () => {
    expect(languageName("pennsylvania german")).toBe("Pennsylvania German");
    expect(languageName("serbo-croatian")).toBe("Serbo-Croatian");
    expect(languageName("łódzki")).toBe("Łódzki");
  });

  it("does not throw on an empty code", () => {
    expect(languageName("")).toBe("");
  });

  it("treats a name every object inherits as an unlisted code", () => {
    expect(languageName("constructor")).toBe("Constructor");
    expect(languageName("toString", "fallback")).toBe("fallback");
  });
});

describe("languageLabel", () => {
  it("is null for no languages, and for English alone", () => {
    expect(languageLabel(undefined)).toBeNull();
    expect(languageLabel([])).toBeNull();
    expect(languageLabel(["eng"])).toBeNull();
    expect(languageLabel(["eng", "eng"])).toBeNull();
  });

  it("names one language", () => {
    expect(languageLabel(["ger"])).toBe("Papers in German");
  });

  it("puts other languages first, sorted, and English last", () => {
    expect(languageLabel(["eng", "srp"])).toBe("Papers in Serbian and English");
    expect(languageLabel(["spa", "eng", "ger"])).toBe("Papers in German, Spanish and English");
    expect(languageLabel(["spa", "ger", "fre"])).toBe("Papers in French, German and Spanish");
  });

  it("counts a repeated code once", () => {
    expect(languageLabel(["ger", "ger"])).toBe("Papers in German");
  });
});

describe("languageCounts", () => {
  it("is null without counts, with only zero counts, or without papers", () => {
    expect(languageCounts(undefined, 5)).toBeNull();
    expect(languageCounts({}, 5)).toBeNull();
    expect(languageCounts({ fre: 0 }, 5)).toBeNull();
    expect(languageCounts({ fre: 3 }, 0)).toBeNull();
    expect(languageCounts({ fre: 3 }, -1)).toBeNull();
  });

  it("lists languages most papers first, with shares", () => {
    expect(languageCounts({ eng: 1, fre: 3, ger: 1 }, 5)).toBe(
      "Of its 5 papers, 3 are in French (60%), 1 in English (20%) and 1 in German (20%).",
    );
  });

  it("breaks a tie by name", () => {
    expect(languageCounts({ ger: 2, eng: 2 }, 4)).toBe(
      "Of its 4 papers, 2 are in English (50%) and 2 in German (50%).",
    );
  });

  it("says 'is' for a single paper in the leading language, and handles one paper in all", () => {
    expect(languageCounts({ fre: 1, eng: 1 }, 10)).toBe(
      "Of its 10 papers, 1 is in English (10%) and 1 in French (10%).",
    );
    expect(languageCounts({ fre: 1, ger: 1 }, 1)).toBe("Its one paper is in French and German.");
  });

  it("shows a share under one percent as 'under 1%' and groups thousands", () => {
    expect(languageCounts({ fre: 1, eng: 1999 }, 2000)).toBe(
      "Of its 2,000 papers, 1,999 are in English (100%) and 1 in French (under 1%).",
    );
  });

  it("notes that shares can exceed the whole when papers have several languages", () => {
    expect(languageCounts({ eng: 3, ger: 2 }, 3)).toBe(
      "Of its 3 papers, 3 are in English (100%) and 2 in German (67%). A paper in more than one language counts in each.",
    );
  });
});

describe("languageMix", () => {
  const langs = { code: ["eng", "ger", "spa"], hits: [96, 3, 1] };

  it("is null without two languages or without hits", () => {
    expect(languageMix(undefined, 100, 5)).toBeNull();
    expect(languageMix({ code: ["eng"], hits: [10] }, 10, 5)).toBeNull();
    expect(languageMix({ code: [], hits: [] }, 10, 5)).toBeNull();
    expect(languageMix(langs, 0, 5)).toBeNull();
  });

  it("writes the shares in the order given", () => {
    expect(languageMix(langs, 100, 312)).toBe("Matches in 312 newspapers: English 96%, German 3% and Spanish 1%.");
  });

  it("says newspaper for one, and leaves the count out when unknown", () => {
    expect(languageMix(langs, 100, 1)).toBe("Matches in 1 newspaper: English 96%, German 3% and Spanish 1%.");
    expect(languageMix(langs, 100, undefined)).toBe("Matches: English 96%, German 3% and Spanish 1%.");
  });

  it("marks page-language counts", () => {
    const byPage = { code: ["eng", "ger"], hits: [90, 12], by: "page" as const };
    expect(languageMix(byPage, 100, 12)).toBe("Matches in 12 newspapers: pages in English 90% and German 12%.");
  });

  it("shows five languages, then how many more", () => {
    const many = { code: ["eng", "ger", "fre", "spa", "ita", "pol", "cze"], hits: [50, 20, 10, 5, 4, 3, 2] };
    expect(languageMix(many, 100, 9)).toBe(
      "Matches in 9 newspapers: English 50%, German 20%, French 10%, Spanish 5%, Italian 4% and 2 more.",
    );
  });

  it("treats a missing hit count as zero and a tiny share as 'under 1%'", () => {
    expect(languageMix({ code: ["eng", "ger"], hits: [1] }, 100, 2)).toBe(
      "Matches in 2 newspapers: English 1% and German 0%.",
    );
    expect(languageMix({ code: ["eng", "ger"], hits: [10000, 1] }, 10001, 2)).toBe(
      "Matches in 2 newspapers: English 100% and German under 1%.",
    );
  });
});
