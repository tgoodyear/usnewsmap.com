import { describe, expect, it } from "vitest";
import { canDeepZoom, iiifTileSource, pageTransform, revealDelta, scaleFactors } from "./deepzoom";

describe("scaleFactors", () => {
  it("stops at the first level where the scan fits one tile", () => {
    expect(scaleFactors(5000, 7000)).toEqual([1, 2, 4, 8, 16]);
    expect(scaleFactors(400, 300)).toEqual([1]);
    expect(scaleFactors(512, 513)).toEqual([1, 2]);
  });
});

describe("iiifTileSource", () => {
  it("describes the scan from the layout alone", () => {
    const src = iiifTileSource("https://tile.loc.gov/image-services/iiif/service:a:b/", 5000, 7000);
    expect(src["@id"]).toBe("https://tile.loc.gov/image-services/iiif/service:a:b");
    expect(src["@context"]).toBe("http://iiif.io/api/image/2/context.json");
    expect(src.width).toBe(5000);
    expect(src.height).toBe(7000);
    expect(src.tiles).toEqual([{ width: 512, scaleFactors: [1, 2, 4, 8, 16] }]);
  });
});

describe("canDeepZoom", () => {
  it("needs an https address and a real size", () => {
    expect(canDeepZoom("https://tile.loc.gov/image-services/iiif/x", 5000, 7000)).toBe(true);
    expect(canDeepZoom("http://tile.loc.gov/image-services/iiif/x", 5000, 7000)).toBe(false);
    expect(canDeepZoom("https://tile.loc.gov/", 5000, 7000)).toBe(false);
    expect(canDeepZoom("", 5000, 7000)).toBe(false);
    expect(canDeepZoom(null, 5000, 7000)).toBe(false);
    expect(canDeepZoom("https://tile.loc.gov/image-services/iiif/x", 0, 7000)).toBe(false);
    expect(canDeepZoom("https://tile.loc.gov/image-services/iiif/x", 5000, Number.NaN)).toBe(false);
  });
});

describe("pageTransform", () => {
  it("moves the layer to the scan's corner and scales it to the drawn width", () => {
    expect(pageTransform(12, -30.5, 1500)).toBe("translate(12.00px, -30.50px) scale(1.50000)");
    expect(pageTransform(0, 0, 250, 500)).toBe("translate(0.00px, 0.00px) scale(0.50000)");
  });
});

describe("revealDelta", () => {
  const view = { left: 100, top: 100, right: 500, bottom: 400 };
  it("is zero for a word in view", () => {
    expect(revealDelta({ left: 200, top: 200, right: 260, bottom: 220 }, view)).toEqual({ dx: 0, dy: 0 });
  });
  it("brings a word below or to the right back with a margin", () => {
    expect(revealDelta({ left: 480, top: 420, right: 540, bottom: 440 }, view)).toEqual({ dx: 64, dy: 64 });
  });
  it("brings a word above or to the left back with a margin", () => {
    expect(revealDelta({ left: 60, top: 80, right: 110, bottom: 95 }, view)).toEqual({ dx: -64, dy: -44 });
  });
  it("aligns a word wider than the view to its start", () => {
    expect(revealDelta({ left: 150, top: 200, right: 700, bottom: 220 }, view).dx).toBe(50);
  });
});
