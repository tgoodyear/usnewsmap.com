import { afterEach, describe, expect, it, vi } from "vitest";
import type { PageLayout } from "../api/types";
import {
  canMarkWords,
  canvasMeasure,
  clampZoom,
  confidenceHue,
  docParts,
  fontCqw,
  locViewerUrl,
  nextIndex,
  roughMeasure,
  WORD_FONT_FAMILY,
  pageHref,
  viewerFromSearch,
  percentBox,
  placeWords,
  scaleXFor,
  viewerSite,
  wordId,
} from "./placement";

const layout: PageLayout = {
  doc_id: "loc:sn85055101_1917-04-03_ed-1_seq-3",
  engine: "usnm-tesseract",
  source: "ours",
  units: "image_px",
  stamp: "20261101T120000Z",
  node: "n1",
  width: 5000,
  height: 7000,
  granularity: "word",
  image: null,
  lines: [
    {
      b: 2,
      l: 1,
      rect: [500, 700, 2000, 100],
      words: [
        { i: 0, t: "Liberty", rect: [500, 700, 700, 90], c: 0.93 },
        { i: 1, t: "bell", rect: [1300, 705, 300, 95], c: null },
      ],
    },
    { b: 2, l: 2, rect: [500, 800, 1000, 0], words: [{ i: 0, t: "rung", rect: [500, 800, 500, 80], c: null }] },
  ],
};

describe("placeWords", () => {
  it("places each word by percent of the page and keeps reading order", () => {
    const words = placeWords(layout);
    expect(words.map((w) => w.text)).toEqual(["Liberty", "bell", "rung"]);
    expect(words.map((w) => w.index)).toEqual([0, 1, 2]);
    expect(words[0]!.left).toBeCloseTo(10);
    expect(words[0]!.top).toBeCloseTo(10);
    expect(words[0]!.width).toBeCloseTo(14);
    expect(words[0]!.height).toBeCloseTo((90 / 7000) * 100);
  });

  it("sizes the font from the line's height, else the word's", () => {
    const [a, b, c] = placeWords(layout);
    expect(a!.fontCqw).toBeCloseTo(fontCqw(100, 5000));
    expect(b!.fontCqw).toBe(a!.fontCqw);
    expect(c!.fontCqw).toBeCloseTo(fontCqw(80, 5000));
  });

  it("fits each word's width with scaleX from one measurement", () => {
    const measure = (t: string) => t.length * 0.5;
    const [a] = placeWords(layout, measure);
    // Natural: 7 chars * 0.5em at fontCqw; box: 14% of the page's width.
    expect(a!.scaleX).toBeCloseTo(14 / (3.5 * fontCqw(100, 5000)));
  });

  it("keeps confidence, or null when the engine gave none", () => {
    expect(placeWords(layout).map((w) => w.conf)).toEqual([0.93, null, null]);
  });

  it("keys words by the stamp", () => {
    expect(placeWords(layout).map((w) => w.id)).toEqual([
      "20261101T120000Z:2:1:0",
      "20261101T120000Z:2:1:1",
      "20261101T120000Z:2:2:0",
    ]);
  });

  it("places one span per line, in the line's rect, when boxes are coarser than words", () => {
    const coarse: PageLayout = {
      ...layout,
      granularity: "line",
      lines: layout.lines.map((l) => ({ ...l, words: l.words.map((w) => ({ ...w, rect: l.rect })) })),
    };
    const placed = placeWords(coarse);
    expect(placed.map((w) => w.text)).toEqual(["Liberty bell", "rung"]);
    expect(placed.map((w) => w.index)).toEqual([0, 1]);
    expect(placed[0]!.left).toBeCloseTo(10);
    expect(placed[0]!.width).toBeCloseTo(40);
    expect(placed[0]!.fontCqw).toBeCloseTo(fontCqw(100, 5000));
    expect(placed[0]!.conf).toBe(0.93);
    expect(placed[1]!.conf).toBeNull();
  });

  it("gives lines that share their block's rect a strip of it each", () => {
    const rect: [number, number, number, number] = [500, 700, 2000, 1400];
    const line = (b: number, l: number, t: string) => ({
      b,
      l,
      rect,
      words: t ? [{ i: 0, t, rect, c: null }] : [],
    });
    const placed = placeWords({
      ...layout,
      granularity: "block",
      // An empty line takes no strip, and another block with the same rect starts again.
      lines: [line(1, 0, "one"), line(1, 1, ""), line(1, 2, "two"), line(2, 0, "three")],
    });
    expect(placed.map((w) => w.text)).toEqual(["one", "two", "three"]);
    [10, 20, 10].forEach((top, i) => expect(placed[i]!.top).toBeCloseTo(top));
    [10, 10, 20].forEach((height, i) => expect(placed[i]!.height).toBeCloseTo(height));
    expect(placed[0]!.fontCqw).toBeCloseTo(fontCqw(700, 5000));
  });

  it("returns nothing for a page without a size", () => {
    expect(placeWords({ ...layout, width: 0 })).toEqual([]);
  });
});

describe("placement helpers", () => {
  it("percentBox", () => {
    expect(percentBox([250, 700, 500, 70], 5000, 7000)).toEqual({ left: 5, top: 10, width: 10, height: 1 });
  });

  it("scaleXFor clamps and ignores a word with no width", () => {
    expect(scaleXFor(2, 10, 20)).toBe(1);
    expect(scaleXFor(2, 10, 1)).toBe(0.3);
    expect(scaleXFor(0.1, 10, 100)).toBe(3);
    expect(scaleXFor(0, 10, 100)).toBe(1);
    expect(scaleXFor(2, 10, 0)).toBe(1);
  });

  it("a layout with no stamp gives no ids and no marking (#1907)", () => {
    expect(wordId({ stamp: null }, 2, 3, 4)).toBeNull();
    expect(canMarkWords({ granularity: "word", stamp: null })).toBe(false);
    expect(canMarkWords({ granularity: "word", stamp: "20261101" })).toBe(true);
    expect(canMarkWords({ granularity: "line", stamp: "20261101" })).toBe(false);
  });

  it("wordId is stamp:block:line:word", () => {
    expect(wordId({ stamp: "20261101" }, 2, 3, 4)).toBe("20261101:2:3:4");
  });

  it("names the archive from the viewer link's host", () => {
    expect(viewerSite("https://www.loc.gov/resource/x/?sp=3")).toEqual({
      name: "the Library of Congress",
      host: "www.loc.gov",
    });
    expect(viewerSite("https://panewsarchive.psu.edu/lccn/sn1/")).toEqual({
      name: "Penn State",
      host: "panewsarchive.psu.edu",
    });
    expect(viewerSite("https://example.org/x")).toEqual({ name: "example.org", host: "example.org" });
  });

  it("confidenceHue runs red to green", () => {
    expect(confidenceHue(0)).toBe(0);
    expect(confidenceHue(0.5)).toBe(60);
    expect(confidenceHue(1)).toBe(120);
    expect(confidenceHue(7)).toBe(120);
    expect(confidenceHue(null)).toBeNull();
  });

  it("reads a loc.gov link from the document id", () => {
    const want = "https://www.loc.gov/resource/sn85055101/1917-04-03/ed-1/?sp=3";
    expect(locViewerUrl("loc:sn85055101_1917-04-03_ed-1_seq-3")).toBe(want);
    expect(locViewerUrl("sn85055101_1917-04-03_ed-1_seq-3")).toBe(want);
    expect(locViewerUrl("psu:sn85055101_1917-04-03_ed-1_seq-3")).toBeNull();
    expect(locViewerUrl("nonsense")).toBeNull();
    expect(docParts("loc:sn85055101_1917-04-03_ed-2_seq-10")).toEqual({
      lccn: "sn85055101",
      date: "1917-04-03",
      edition: 2,
      seq: 10,
    });
  });

  it("moves between words with the arrow keys and stops at the ends", () => {
    expect(nextIndex("ArrowRight", 0, 3)).toBe(1);
    expect(nextIndex("ArrowRight", 2, 3)).toBe(2);
    expect(nextIndex("ArrowLeft", 0, 3)).toBe(0);
    expect(nextIndex("Home", 2, 3)).toBe(0);
    expect(nextIndex("End", 0, 3)).toBe(2);
    expect(nextIndex("PageDown", 0, 100)).toBe(25);
    expect(nextIndex("a", 0, 3)).toBeNull();
    expect(nextIndex("ArrowRight", 0, 0)).toBeNull();
  });

  it("clampZoom", () => {
    expect(clampZoom(0.2)).toBe(1);
    expect(clampZoom(9)).toBe(4);
    expect(clampZoom(1.5)).toBe(1.5);
  });
});

describe("viewer link", () => {
  it("takes a hit's archive link only from a known https host", () => {
    const psu = "https://panewsarchive.psu.edu/lccn/sn1/1900-01-01/ed-1/seq-2/";
    expect(viewerFromSearch(`?viewer=${encodeURIComponent(psu)}`)).toBe(psu);
    expect(viewerFromSearch(`?viewer=${encodeURIComponent("https://evil.example/x")}`)).toBeNull();
    expect(viewerFromSearch(`?viewer=${encodeURIComponent("http://www.loc.gov/x")}`)).toBeNull();
    expect(viewerFromSearch(`?viewer=${encodeURIComponent("javascript:alert(1)")}`)).toBeNull();
    expect(viewerFromSearch("")).toBeNull();
    expect(pageHref("/page/a", null)).toBe("/page/a");
    expect(pageHref("/page/a", psu)).toBe(`/page/a?viewer=${encodeURIComponent(psu)}`);
  });
});

describe("canvasMeasure", () => {
  afterEach(() => vi.restoreAllMocks());

  it("measures with a canvas set to the word face, as an em of 1", () => {
    const ctx = { font: "", measureText: vi.fn((t: string) => ({ width: t.length * 55 })) };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx as unknown as CanvasRenderingContext2D);
    const measure = canvasMeasure();
    expect(ctx.font).toBe(`100px ${WORD_FONT_FAMILY}`);
    // The font is set at 100px, so a width in pixels is a hundred times the width in ems.
    expect(measure("abcd")).toBe(2.2);
    expect(ctx.measureText).toHaveBeenCalledWith("abcd");
  });

  it("guesses when there is no canvas context, and when the context cannot measure", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    expect(canvasMeasure()).toBe(roughMeasure);
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({} as CanvasRenderingContext2D);
    expect(canvasMeasure()).toBe(roughMeasure);
  });

  it("guesses half an em for each character, counting a character outside the BMP once", () => {
    expect(roughMeasure("abcd")).toBe(2);
    expect(roughMeasure("a\u{1F600}")).toBe(1);
    expect(roughMeasure("")).toBe(0);
  });
});

describe("placement of unusable input", () => {
  it("places nothing on a page with no size", () => {
    expect(placeWords({ ...layout, width: 0 })).toEqual([]);
    expect(placeWords({ ...layout, height: Number.NaN })).toEqual([]);
  });

  it("leaves a document id that is not a newspaper page without parts or a viewer link", () => {
    expect(docParts("not-a-page")).toBeNull();
    expect(docParts("loc:sn1_1900-13_ed-1_seq-1")).toBeNull();
    expect(locViewerUrl("not-a-page")).toBeNull();
    // Another source's id is never turned into a loc.gov address.
    expect(locViewerUrl("psu:sn85055101_1917-04-03_ed-1_seq-3")).toBeNull();
  });

  it("names an unparseable viewer link generically and an unknown host by itself", () => {
    expect(viewerSite("not a url")).toEqual({ name: "the archive", host: "" });
    expect(viewerSite("https://archive.example.org/p")).toEqual({
      name: "archive.example.org",
      host: "archive.example.org",
    });
    expect(viewerSite("https://tile.loc.gov/p").name).toBe("the Library of Congress");
    expect(viewerSite("https://panewsarchive.psu.edu/p").name).toBe("Penn State");
    expect(viewerFromSearch("?viewer=%25%25")).toBeNull();
  });

  it("does not move on arrow keys with nothing to move to, or on other keys", () => {
    expect(nextIndex("ArrowRight", 0, 0)).toBeNull();
    expect(nextIndex("a", 0, 5)).toBeNull();
  });
});
