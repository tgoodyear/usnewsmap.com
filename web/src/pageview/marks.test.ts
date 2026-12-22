import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadMarks, saveMark } from "./marks";

const KEY = "usnm:word-marks:v1";

beforeEach(() => window.localStorage.clear());
afterEach(() => vi.restoreAllMocks());

describe("loadMarks", () => {
  it("is empty when nothing is stored", () => {
    expect(loadMarks("doc-1")).toEqual({});
  });

  it("returns only the requested page's marks", () => {
    window.localStorage.setItem(KEY, JSON.stringify({ "doc-1": { w1: "right" }, "doc-2": { w9: "wrong" } }));
    expect(loadMarks("doc-1")).toEqual({ w1: "right" });
    expect(loadMarks("doc-3")).toEqual({});
  });

  it("returns a copy, so a caller's edits do not reach the store", () => {
    window.localStorage.setItem(KEY, JSON.stringify({ "doc-1": { w1: "right" } }));
    const marks = loadMarks("doc-1");
    marks.w2 = "wrong";
    expect(loadMarks("doc-1")).toEqual({ w1: "right" });
  });

  it.each([
    ["not JSON", "{oops"],
    ["a JSON array", "[1,2]"],
    ["a JSON string", '"x"'],
    ["JSON null", "null"],
    ["a number", "7"],
  ])("treats %s in storage as no marks", (_name, raw) => {
    window.localStorage.setItem(KEY, raw);
    expect(loadMarks("doc-1")).toEqual({});
  });

  it("treats a page entry that is not an object as no marks", () => {
    window.localStorage.setItem(KEY, JSON.stringify({ "doc-1": "right" }));
    expect(loadMarks("doc-1")).toEqual({});
  });

  it("is empty when reading storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    expect(loadMarks("doc-1")).toEqual({});
  });
});

describe("saveMark", () => {
  it("round-trips a verdict", () => {
    saveMark("doc-1", "w1", "right");
    expect(loadMarks("doc-1")).toEqual({ w1: "right" });
  });

  it("keeps earlier marks, other pages, and lets a later verdict replace an earlier one", () => {
    saveMark("doc-1", "w1", "right");
    saveMark("doc-1", "w2", "wrong");
    saveMark("doc-2", "w1", "wrong");
    saveMark("doc-1", "w1", "wrong");
    expect(loadMarks("doc-1")).toEqual({ w1: "wrong", w2: "wrong" });
    expect(loadMarks("doc-2")).toEqual({ w1: "wrong" });
  });

  it("starts afresh over corrupt storage instead of failing", () => {
    window.localStorage.setItem(KEY, "{oops");
    saveMark("doc-1", "w1", "right");
    expect(loadMarks("doc-1")).toEqual({ w1: "right" });
  });

  it("loses the mark quietly when storage is full or blocked", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    expect(() => saveMark("doc-1", "w1", "right")).not.toThrow();
    expect(loadMarks("doc-1")).toEqual({});
  });

  it("stores under the versioned key, as plain JSON", () => {
    saveMark("doc-1", "w1", "right");
    expect(JSON.parse(window.localStorage.getItem(KEY) ?? "null")).toEqual({ "doc-1": { w1: "right" } });
  });
});
