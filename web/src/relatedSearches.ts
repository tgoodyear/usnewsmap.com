import { useSyncExternalStore } from "react";
import { exampleForPath } from "./examples";

/**
 * The API puts an example page's "About this search" section and its links
 * to other examples of its era at the end of <body> (`about_section` and
 * `related_links` in crates/usnm-api/src/site.rs), outside the app. They
 * describe one example, so they are on the page only while the address is
 * that example's path. For an example opened in the app they come from its
 * own page, fetched once.
 */
const IDS = ["search-about", "related-searches"];

const pathNow = () => window.location.pathname.replace(/\/$/, "");

const partsOf = (page: Document) =>
  IDS.map((id) => page.getElementById(id)).filter((el): el is HTMLElement => el !== null);

/** The written summary of the example on the page, or "". */
let summary = "";
const listeners = new Set<() => void>();

function setSummary(parts: readonly HTMLElement[]) {
  const next = parts.map((el) => el.querySelector(".written-summary")?.textContent ?? "").join("");
  if (next === summary) return;
  summary = next;
  for (const listener of listeners) listener();
}

export function useExampleSummary(): string {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => summary,
  );
}

async function fetchParts(path: string): Promise<HTMLElement[]> {
  const response = await fetch(path, { headers: { accept: "text/html" } });
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  return partsOf(page).map((el) => document.importNode(el, true));
}

export function syncRelatedSearches(): () => void {
  let path = pathNow();
  let shown = partsOf(document);
  // The server leaves the parts out of an address with parameters, so none
  // here does not mean the example has none.
  const known = new Map<string, HTMLElement[]>(shown.length ? [[path, shown]] : []);
  const loading = new Set<string>();
  setSummary(shown);

  const show = (parts: HTMLElement[]) => {
    for (const el of shown) el.remove();
    shown = parts;
    document.body.append(...shown);
    setSummary(shown);
  };
  const load = async (wanted: string) => {
    loading.add(wanted);
    try {
      const parts = await fetchParts(wanted);
      known.set(wanted, parts);
      if (path === wanted) show(parts);
    } catch {
      // The search itself still works; the next visit to the example tries again.
    } finally {
      loading.delete(wanted);
    }
  };
  const loadMissing = () => {
    if (!known.has(path) && exampleForPath(path) && !loading.has(path)) void load(path);
  };
  const sync = () => {
    if (pathNow() === path) return;
    path = pathNow();
    show(known.get(path) ?? []);
    loadMissing();
  };
  loadMissing();
  window.addEventListener("popstate", sync);
  return () => {
    window.removeEventListener("popstate", sync);
    path = "";
  };
}
