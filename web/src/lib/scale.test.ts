import { describe, expect, it } from "vitest";
import { colorFor, cssColor, cssTimeColor, formatRel, timeColor } from "./scale";

describe("colour scales", () => {
  it("runs the pages ramp from its first to its last stop", () => {
    expect(colorFor(0)).toEqual([253, 224, 139, 220]);
    expect(colorFor(1)).toEqual([120, 28, 90, 220]);
    // A quarter of the way is exactly the second stop; halfway between two stops is their mean.
    expect(colorFor(0.25)).toEqual([252, 174, 97, 220]);
    expect(colorFor(0.125)).toEqual([253, 199, 118, 220]);
  });

  it("keeps out-of-range and missing values on the ramp", () => {
    expect(colorFor(-3)).toEqual(colorFor(0));
    expect(colorFor(7)).toEqual(colorFor(1));
    expect(colorFor(Number.NaN)).toEqual(colorFor(0));
    expect(colorFor(Number.POSITIVE_INFINITY)).toEqual(colorFor(0));
  });

  it("runs the time ramp from early to late and clamps to it", () => {
    expect(timeColor(0)).toEqual([68, 1, 84, 220]);
    expect(timeColor(0.5)).toEqual([33, 145, 140, 220]);
    expect(timeColor(1)).toEqual([253, 231, 37, 220]);
    expect(timeColor(-1)).toEqual(timeColor(0));
    expect(timeColor(2)).toEqual(timeColor(1));
  });

  it("draws a place with no known date in grey, apart from both ramps", () => {
    const grey = timeColor(Number.NaN);
    expect(grey.slice(0, 3)).toEqual([150, 150, 150]);
    expect(grey[3]).toBeLessThan(220);
    expect(timeColor(Number.POSITIVE_INFINITY)).toEqual(grey);
  });

  it("writes the colours for CSS without the alpha", () => {
    expect(cssColor(0)).toBe("rgb(253 224 139)");
    expect(cssTimeColor(1)).toBe("rgb(253 231 37)");
  });
});

describe("formatRel", () => {
  it("writes shares as percentages, one decimal below 10%", () => {
    expect(formatRel(0.5)).toBe("50%");
    expect(formatRel(0.1)).toBe("10%");
    expect(formatRel(0.0456)).toBe("4.6%");
    expect(formatRel(0.0004)).toBe("0.0%");
  });

  it("writes zero as 0 and an unknown share as a dash", () => {
    expect(formatRel(0)).toBe("0");
    expect(formatRel(Number.NaN)).toBe("—");
    expect(formatRel(Number.POSITIVE_INFINITY)).toBe("—");
  });
});
