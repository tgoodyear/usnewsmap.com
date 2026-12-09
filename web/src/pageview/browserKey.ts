import { optedOut } from "../pageview";

/**
 * The key this browser sends with its word marks (#2044): 128 random bits as 32 lowercase hex
 * digits, made here once and kept in localStorage. It is drawn from the browser's random
 * source and from nothing about the reader or the device, so it says nothing about either. It
 * lets the stored marks be counted by distinct browser, and it links one browser's marks to
 * each other. Clearing the site's data removes it, and the next mark makes a new one.
 */
const KEY = "usnm:word-mark-key:v1";

const SHAPE = /^[0-9a-f]{32}$/;

type Deps = {
  nav?: Parameters<typeof optedOut>[0];
  win?: { doNotTrack?: string | null };
  storage?: Pick<Storage, "getItem" | "setItem">;
  /** Fills `bytes` with random values, as `crypto.getRandomValues` does. */
  random?: (bytes: Uint8Array) => void;
};

/**
 * The key to send with a mark, or `undefined` to send the mark without one. There is no key
 * when the reader has set Do Not Track or Global Privacy Control, when the browser has no
 * random source, and when localStorage can't keep the key: a key that isn't kept would make
 * every mark count as another browser.
 */
export function browserKey(deps: Deps = {}): string | undefined {
  try {
    const nav = deps.nav ?? navigator;
    const win = deps.win ?? (window as { doNotTrack?: string | null });
    if (optedOut(nav, win)) return undefined;
    const storage = deps.storage ?? window.localStorage;
    const kept = storage.getItem(KEY);
    if (kept !== null && SHAPE.test(kept)) return kept;
    const bytes = new Uint8Array(16);
    if (deps.random) deps.random(bytes);
    else crypto.getRandomValues(bytes);
    const key = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    if (!SHAPE.test(key)) return undefined;
    storage.setItem(KEY, key);
    return storage.getItem(KEY) === key ? key : undefined;
  } catch {
    // Private mode, blocked storage or no Web Crypto: the mark goes without a key.
    return undefined;
  }
}
