import type { LayoutLine, LayoutRect, PageLayout } from "../api/types";

/**
 * Placement maths for the page view (#2026). Every length is a share of the page's width or
 * height, so the layer scales with its container. Font sizes use `cqw`, hundredths of the
 * layer's width, and the horizontal fit is a `scaleX` measured once, off-screen, with a canvas.
 */

/** The face words are drawn and measured in. */
export const WORD_FONT_FAMILY = 'Georgia, "Times New Roman", serif';

/** A glyph run's em is about this much taller than the ALTO box that holds it. */
export const EM_PER_BOX_HEIGHT = 0.85;

/** Words are never squeezed or stretched past these, so one bad box can't wreck a line. */
export const MIN_SCALE_X = 0.3;
export const MAX_SCALE_X = 3;

export interface PlacedWord {
  /** Position in reading order, across the whole page. */
  index: number;
  /** Null when the layout has no stamp (LoC's ALTO): the word can't be marked. */
  id: string | null;
  text: string;
  /** Percent of the page's width. */
  left: number;
  /** Percent of the page's height. */
  top: number;
  width: number;
  height: number;
  /** Font size in `cqw` (percent of the layer's width). */
  fontCqw: number;
  scaleX: number;
  /** Confidence 0 to 1, or null. */
  conf: number | null;
}

/** `{stamp}:{block}:{line}:{word}`, stable within one ALTO file (#2026); null without a stamp. */
export function wordId(layout: Pick<PageLayout, "stamp">, b: number, l: number, i: number): string | null {
  return layout.stamp === null ? null : `${layout.stamp}:${b}:${l}:${i}`;
}

/** A rect as percentages of the page. */
export function percentBox(rect: LayoutRect, width: number, height: number) {
  const [x, y, w, h] = rect;
  return {
    left: (x / width) * 100,
    top: (y / height) * 100,
    width: (w / width) * 100,
    height: (h / height) * 100,
  };
}

/** Font size in `cqw` for a box `heightPx` tall on a page `pageWidth` wide. */
export function fontCqw(heightPx: number, pageWidth: number): number {
  return (heightPx / pageWidth) * 100 * EM_PER_BOX_HEIGHT;
}

/**
 * The `scaleX` that makes `text`, `widthEm` wide at one em, fill a box `boxWidthPx` wide when
 * its font is `fontPx` tall. Independent of the layer's size, since both scale with it.
 */
export function scaleXFor(widthEm: number, fontPx: number, boxWidthPx: number): number {
  const natural = widthEm * fontPx;
  if (!(natural > 0) || !(boxWidthPx > 0)) return 1;
  return Math.min(MAX_SCALE_X, Math.max(MIN_SCALE_X, boxWidthPx / natural));
}

/** Width of `text` at an em of 1, from a measuring function (or a rough guess without one). */
export type Measure = (text: string) => number;

export function roughMeasure(text: string): number {
  return [...text].length * 0.5;
}

/** A canvas-backed {@link Measure}: no DOM layout, so 10,000 words cost a few milliseconds. */
export function canvasMeasure(): Measure {
  if (typeof document === "undefined") return roughMeasure;
  const ctx = document.createElement("canvas").getContext("2d");
  if (!ctx) return roughMeasure;
  const REF = 100;
  ctx.font = `${REF}px ${WORD_FONT_FAMILY}`;
  // jsdom's context has no real measureText.
  if (typeof ctx.measureText !== "function") return roughMeasure;
  return (text) => ctx.measureText(text).width / REF;
}

/** True when words have their own boxes; below that a word's rect is its line's. */
export function hasWordBoxes(layout: Pick<PageLayout, "granularity">): boolean {
  return layout.granularity === "word";
}

/** True when a reader can mark a word: it has its own box and an id (LoC's words have none, #1907). */
export function canMarkWords(layout: Pick<PageLayout, "granularity" | "stamp">): boolean {
  return hasWordBoxes(layout) && layout.stamp !== null;
}

/**
 * Every word of the page in reading order (lines as given, words left to right), placed. When the
 * boxes are coarser than words, each line is placed once, its words joined with spaces, in the
 * line's rect: words that share a rect would otherwise be drawn on top of each other. Lines that
 * all have their block's rect share its height equally, for the same reason.
 */
export function placeWords(layout: PageLayout, measure: Measure = roughMeasure): PlacedWord[] {
  const out: PlacedWord[] = [];
  const { width, height } = layout;
  if (!(width > 0) || !(height > 0)) return out;
  if (!hasWordBoxes(layout)) {
    const lines = layout.lines.filter((line) => line.words.length > 0);
    for (const { line, rect } of ownStrips(lines)) {
      const text = line.words.map((w) => w.t).join(" ");
      const box = percentBox(rect, width, height);
      const font = fontCqw(rect[3], width);
      const confs = line.words.map((w) => w.c).filter((c): c is number => typeof c === "number");
      out.push({
        index: out.length,
        id: layout.stamp === null ? null : `${layout.stamp}:${line.b}:${line.l}`,
        text,
        ...box,
        fontCqw: font,
        scaleX: scaleXFor(measure(text), font, box.width),
        conf: confs.length ? Math.min(...confs) : null,
      });
    }
    return out;
  }
  for (const line of layout.lines) {
    for (const word of line.words) {
      out.push(placeWord(layout, line, word, out.length, measure));
    }
  }
  return out;
}

/** Each line with its rect, or with its strip of the rect when a run of its block's lines share one. */
function ownStrips(lines: LayoutLine[]): { line: LayoutLine; rect: LayoutRect }[] {
  const out: { line: LayoutLine; rect: LayoutRect }[] = [];
  for (let start = 0; start < lines.length;) {
    const first = lines[start]!;
    let end = start + 1;
    while (end < lines.length && lines[end]!.b === first.b && lines[end]!.rect.every((v, i) => v === first.rect[i])) {
      end += 1;
    }
    const [x, y, w, h] = first.rect;
    const strip = h / (end - start);
    for (let i = start; i < end; i += 1) {
      out.push({ line: lines[i]!, rect: [x, y + (i - start) * strip, w, strip] });
    }
    start = end;
  }
  return out;
}

function placeWord(
  layout: PageLayout,
  line: LayoutLine,
  word: LayoutLine["words"][number],
  index: number,
  measure: Measure,
): PlacedWord {
  const { width, height } = layout;
  const box = percentBox(word.rect, width, height);
  // The line's height keeps a line's words one size; a word box can be short ("a", "--").
  const heightPx = line.rect[3] > 0 ? line.rect[3] : word.rect[3];
  const font = fontCqw(heightPx, width);
  // The font is in percent of the layer's width and the box in percent of the page's, the same
  // unit, so the fit needs no pixel size.
  return {
    index,
    id: wordId(layout, line.b, line.l, word.i),
    text: word.t,
    ...box,
    fontCqw: font,
    scaleX: scaleXFor(measure(word.t), font, box.width),
    conf: typeof word.c === "number" ? word.c : null,
  };
}

/**
 * A hue for confidence: 0 is red, 1 is green, anything above `GOOD` is left unshaded by the
 * stylesheet. Returned in degrees for `hsl()`.
 */
export function confidenceHue(conf: number | null): number | null {
  if (conf === null || Number.isNaN(conf)) return null;
  return Math.round(Math.min(1, Math.max(0, conf)) * 120);
}

/**
 * The loc.gov viewer for a page, from its document id (`loc:sn85055101_1917-04-03_ed-1_seq-3`
 * or the bare form), or null for another source's ids.
 */
export function locViewerUrl(docId: string): string | null {
  if (docId.includes(":") && !docId.startsWith("loc:")) return null;
  const p = docParts(docId);
  return p ? `https://www.loc.gov/resource/${p.lccn}/${p.date}/ed-${p.edition}/?sp=${p.seq}` : null;
}

export interface DocParts {
  lccn: string;
  date: string;
  edition: number;
  seq: number;
}

/** The parts of a newspaper page's document id (`loc:` prefix optional), or null. */
export function docParts(docId: string): DocParts | null {
  const bare = docId.includes(":") ? docId.slice(docId.indexOf(":") + 1) : docId;
  const m = /^([a-z0-9]+)_(\d{4}-\d{2}-\d{2})_ed-(\d+)_seq-(\d+)$/i.exec(bare);
  return m ? { lccn: m[1]!, date: m[2]!, edition: Number(m[3]), seq: Number(m[4]) } : null;
}

/** The next word to focus for an arrow key, or null for a key that isn't navigation. */
export function nextIndex(key: string, current: number, count: number): number | null {
  if (count === 0) return null;
  switch (key) {
    case "ArrowRight":
    case "ArrowDown":
      return Math.min(count - 1, current + 1);
    case "ArrowLeft":
    case "ArrowUp":
      return Math.max(0, current - 1);
    case "Home":
      return 0;
    case "End":
      return count - 1;
    case "PageDown":
      return Math.min(count - 1, current + 25);
    case "PageUp":
      return Math.max(0, current - 25);
    default:
      return null;
  }
}

export const MIN_ZOOM = 1;
export const MAX_ZOOM = 4;
export const ZOOM_STEP = 0.5;

export function clampZoom(z: number): number {
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.round(z * 100) / 100));
}

/** The archive a viewer link points to, named from its host (the host itself for an unknown one). */
export function viewerSite(viewer: string): { name: string; host: string } {
  let host: string;
  try {
    host = new URL(viewer).hostname;
  } catch {
    return { name: "the archive", host: "" };
  }
  if (host === "loc.gov" || host.endsWith(".loc.gov")) return { name: "the Library of Congress", host };
  if (host === "psu.edu" || host.endsWith(".psu.edu")) return { name: "Penn State", host };
  return { name: host, host };
}

/** Hosts a page's viewer link may point to (the sources' own archives). */
const VIEWER_HOSTS = ["www.loc.gov", "loc.gov", "panewsarchive.psu.edu"];

/**
 * The viewer link a hit passed in `?viewer=`, if it is https on a known archive. A link is never
 * taken from the address otherwise, so the page can't be made to point anywhere else.
 */
export function viewerFromSearch(search: string): string | null {
  const raw = new URLSearchParams(search).get("viewer");
  if (!raw) return null;
  try {
    const url = new URL(raw);
    return url.protocol === "https:" && VIEWER_HOSTS.includes(url.hostname) ? url.toString() : null;
  } catch {
    return null;
  }
}

/** A page's own path, carrying the hit's source-aware viewer link when it has one. */
export function pageHref(path: string, viewer: string | null): string {
  return viewer ? `${path}?viewer=${encodeURIComponent(viewer)}` : path;
}
