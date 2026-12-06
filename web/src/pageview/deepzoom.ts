// Deep zoom for the page view (#2088): the pieces that need no viewer, so they can be tested alone.

/** The words are laid out once on a page this many CSS pixels wide and then moved as one layer. */
export const PAGE_BASE = 1000;

/** One click on a zoom button multiplies the zoom by this. */
export const DEEP_STEP = 1.5;

const TILE = 512;

/** Powers of two up to the first at which the whole scan fits in one tile. */
export function scaleFactors(width: number, height: number, tile = TILE): number[] {
  const out = [1];
  const longest = Math.max(width, height);
  while (longest / out[out.length - 1]! > tile && out.length < 16) out.push(out[out.length - 1]! * 2);
  return out;
}

/**
 * An IIIF Image API 2 description of the scan, built from what the layout already says.
 * The viewer is given this instead of the address of the server's `info.json`, so it only ever
 * loads tiles, as images: the site's content security policy allows images from other hosts
 * but not requests for data.
 */
export function iiifTileSource(iiifBase: string, width: number, height: number) {
  return {
    "@context": "http://iiif.io/api/image/2/context.json",
    "@id": iiifBase.replace(/\/+$/, ""),
    protocol: "http://iiif.io/api/image",
    profile: ["http://iiif.io/api/image/2/level1.json"],
    width,
    height,
    tiles: [{ width: TILE, scaleFactors: scaleFactors(width, height) }],
  };
}

/** Whether a scan of this size can be tiled at all. */
export function canDeepZoom(iiifBase: string | null | undefined, width: number, height: number): iiifBase is string {
  return (
    typeof iiifBase === "string" &&
    /^https:\/\/[^/]+\/./.test(iiifBase) &&
    Number.isFinite(width) &&
    Number.isFinite(height) &&
    width > 0 &&
    height > 0
  );
}

/**
 * The CSS transform that puts the word layer over the scan: `x`, `y` is where the scan's top
 * left corner is drawn in the viewer and `shownWidth` how wide the scan is drawn, in pixels.
 */
export function pageTransform(x: number, y: number, shownWidth: number, base = PAGE_BASE): string {
  return `translate(${x.toFixed(2)}px, ${y.toFixed(2)}px) scale(${(shownWidth / base).toFixed(5)})`;
}

type Box = { left: number; top: number; right: number; bottom: number };

/**
 * How far, in pixels, the page has to move for `word` to sit inside `view` with `margin` to
 * spare. Zero on an axis where the word is already in view; a word larger than the view is
 * aligned to its start.
 */
export function revealDelta(word: Box, view: Box, margin = 24): { dx: number; dy: number } {
  const axis = (lo: number, hi: number, vlo: number, vhi: number) => {
    if (hi - lo >= vhi - vlo) return lo - vlo;
    const m = Math.min(margin, (vhi - vlo - (hi - lo)) / 2);
    if (lo < vlo + m) return lo - (vlo + m);
    if (hi > vhi - m) return hi - (vhi - m);
    return 0;
  };
  return {
    dx: axis(word.left, word.right, view.left, view.right),
    dy: axis(word.top, word.bottom, view.top, view.bottom),
  };
}

/**
 * The part of the viewer's container that is on screen, in the container's own pixels. The
 * container can extend past the browser viewport; `container` is its client rectangle and
 * `size` its size, and the page's viewport is `winWidth` by `winHeight`.
 */
export function visibleView(
  container: { left: number; top: number },
  size: { x: number; y: number },
  winWidth: number,
  winHeight: number,
): Box {
  return {
    left: Math.max(0, -container.left),
    top: Math.max(0, -container.top),
    right: Math.min(size.x, winWidth - container.left),
    bottom: Math.min(size.y, winHeight - container.top),
  };
}
