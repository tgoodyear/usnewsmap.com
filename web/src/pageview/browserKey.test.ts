import { afterEach, describe, expect, it, vi } from "vitest";
import { browserKey } from "./browserKey";

const KEY = "usnm:word-mark-key:v1";

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** A storage that keeps what it is given. */
function memory(initial: Record<string, string> = {}) {
  const kept = new Map(Object.entries(initial));
  return {
    kept,
    getItem: (k: string) => kept.get(k) ?? null,
    setItem: (k: string, v: string) => void kept.set(k, v),
  };
}

describe("browserKey (#2044)", () => {
  it("makes 32 lowercase hex digits from the browser's random source and keeps them", () => {
    const storage = memory();
    const random = vi.fn((bytes: Uint8Array) => bytes.set(Array.from(bytes, (_, i) => i * 17)));
    const key = browserKey({ storage, random });
    expect(key).toBe("00112233445566778899aabbccddeeff");
    expect(random).toHaveBeenCalledTimes(1);
    expect(random.mock.calls[0]![0]).toHaveLength(16);
    expect(storage.kept.get(KEY)).toBe(key);
  });

  it("uses Web Crypto and real localStorage by default, and gives the same key every time", () => {
    const spy = vi.spyOn(crypto, "getRandomValues");
    const key = browserKey();
    expect(key).toMatch(/^[0-9a-f]{32}$/);
    expect(window.localStorage.getItem(KEY)).toBe(key);
    expect(browserKey()).toBe(key);
    expect(browserKey()).toBe(key);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("makes a different key once the site's data is cleared", () => {
    const first = browserKey();
    window.localStorage.clear();
    const second = browserKey();
    expect(second).toMatch(/^[0-9a-f]{32}$/);
    expect(second).not.toBe(first);
  });

  it("replaces a kept value of any other shape", () => {
    for (const bad of ["", "abc", "00112233445566778899AABBCCDDEEFF", "00112233445566778899aabbccddeeff\n", "{}"]) {
      const storage = memory({ [KEY]: bad });
      const key = browserKey({ storage });
      expect(key).toMatch(/^[0-9a-f]{32}$/);
      expect(storage.kept.get(KEY)).toBe(key);
    }
  });

  it("gives no key, and makes none, when the reader set Do Not Track or Global Privacy Control", () => {
    for (const deps of [
      { nav: { doNotTrack: "1" } },
      { nav: {}, win: { doNotTrack: "1" } },
      { nav: { globalPrivacyControl: true } },
    ]) {
      const storage = memory();
      const random = vi.fn((bytes: Uint8Array) => void bytes.fill(1));
      expect(browserKey({ ...deps, storage, random })).toBeUndefined();
      expect(random).not.toHaveBeenCalled();
      expect(storage.kept.size).toBe(0);
    }
    // A key kept before the signal was set is not sent either.
    const storage = memory({ [KEY]: "00112233445566778899aabbccddeeff" });
    expect(browserKey({ nav: { globalPrivacyControl: true }, storage })).toBeUndefined();
  });

  it("gives no key when storage can't be read or written", () => {
    const blocked = {
      getItem: () => {
        throw new DOMException("blocked", "SecurityError");
      },
      setItem: () => undefined,
    };
    expect(browserKey({ storage: blocked })).toBeUndefined();
    const full = {
      getItem: () => null,
      setItem: () => {
        throw new DOMException("full", "QuotaExceededError");
      },
    };
    expect(browserKey({ storage: full })).toBeUndefined();
  });

  it("gives no key when storage doesn't keep what it was given", () => {
    const forgetful = { getItem: () => null, setItem: () => undefined };
    expect(browserKey({ storage: forgetful })).toBeUndefined();
  });

  it("gives no key when the browser has no random source", () => {
    vi.stubGlobal("crypto", undefined);
    expect(browserKey()).toBeUndefined();
    expect(window.localStorage.getItem(KEY)).toBeNull();
    const broken = () => {
      throw new Error("no entropy");
    };
    expect(browserKey({ storage: memory(), random: broken })).toBeUndefined();
  });
});
