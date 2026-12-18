import { describe, expect, it } from "vitest";
import type { Prepared } from "./engine/skewInput";
import { MIN_PLACES } from "./engine/skewInput";
import { skewStatus } from "./App";

const ready = {} as Prepared;

describe("skewStatus: why the relative rate is not showing", () => {
  it("settles on page counts, with an error, when the publication counts could not be loaded", () => {
    const s = skewStatus(ready, "ready", true);
    expect(s).toMatchObject({ error: true, settled: true });
    expect(s.text).toMatch(/Publication counts could not be loaded/);
  });

  it("puts a failed coverage load before every other reason", () => {
    expect(skewStatus("filters", "error", true).text).toMatch(/could not be loaded/);
    expect(skewStatus("mismatch", "computing", true).text).toMatch(/could not be loaded/);
  });

  it("explains a language filter without calling it an error", () => {
    expect(skewStatus("filters", "idle", false)).toMatchObject({ error: false, settled: true });
    expect(skewStatus("filters", "idle", false).text).toMatch(/language filter/);
  });

  it("names the number of places a fit needs", () => {
    const s = skewStatus("few-places", "idle", false);
    expect(s).toMatchObject({ error: false, settled: true });
    expect(s.text).toContain(`at least ${MIN_PLACES} places`);
  });

  it("reports a failed fit as an error, and so a mismatch of time buckets", () => {
    expect(skewStatus(ready, "error", false)).toMatchObject({ error: true, settled: true });
    expect(skewStatus(ready, "error", false).text).toMatch(/could not be worked out/);
    expect(skewStatus("mismatch", "idle", false)).toMatchObject({ error: true, settled: true });
    expect(skewStatus("mismatch", "idle", false).text).toMatch(/don't match/);
  });

  it("stays unsettled while the counts load or the places are compared", () => {
    expect(skewStatus(null, "idle", false)).toEqual({
      text: "Loading publication counts…",
      error: false,
      settled: false,
    });
    expect(skewStatus(ready, "computing", false)).toEqual({ text: "Comparing places…", error: false, settled: false });
  });
});
