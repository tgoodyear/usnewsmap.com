import { useSyncExternalStore } from "react";
import { exampleForUrl } from "./state/url";

/**
 * The API puts an example page's "About this search" section and its links
 * to other examples of its era at the end of <body> (`about_section` and
 * `related_links` in crates/usnm-api/src/site.rs), outside the app. They
 * describe one example's pages, so they are on the page only while the
 * address is that example's and its filters are unchanged. For an example
 * opened in the app they come from its own page, fetched once.
 */
const IDS = ["search-about", "related-searches"];

/** The path of the example whose pages the address finds, or "". */
const exampleNow = () => {
  const { pathname, search } = window.location;
  return exampleForUrl(pathname + search) ? pathname.replace(/\/$/, "") : "";
};

const partsOf = (page: Document) =>
  IDS.map((id) => page.getElementById(id)).filter((el): el is HTMLElement => el !== null);

/** The written summary of the example on the page: "" when it has none, null while its page loads. */
let summary: string | null = "";
const listeners = new Set<() => void>();

/** Where the app's footer goes on an example's page: after these parts, so it stays last. */
const footerHost = document.createElement("div");
footerHost.id = "page-footer";
let hosting = false;

/** `next` is the summary; `host` whether the footer follows the parts, which may still be loading. */
function update(next: string | null, host: boolean) {
  if (!host) footerHost.remove();
  else if (!footerHost.isConnected) document.body.append(footerHost);
  if (next === summary && host === hosting) return;
  summary = next;
  hosting = host;
  for (const listener of listeners) listener();
}

const summaryIn = (parts: readonly HTMLElement[]) =>
  parts.map((el) => el.querySelector(".written-summary")?.textContent ?? "").join("");

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

export const useExampleSummary = (): string | null => useSyncExternalStore(subscribe, () => summary);

/** The element after an example's parts for the app's footer, or null where the footer ends the app. */
export const useFooterHost = (): HTMLElement | null =>
  useSyncExternalStore(subscribe, () => (hosting ? footerHost : null));

async function fetchParts(path: string): Promise<HTMLElement[]> {
  const response = await fetch(path, { headers: { accept: "text/html" } });
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  return partsOf(page).map((el) => document.importNode(el, true));
}

export function syncRelatedSearches(): () => void {
  let path = exampleNow();
  let shown = partsOf(document);
  // The server leaves the parts out of an address with parameters, so none
  // here does not mean the example has none.
  const known = new Map<string, HTMLElement[]>(shown.length ? [[path, shown]] : []);
  const loading = new Set<string>();
  update(summaryIn(shown), shown.length > 0);

  const show = (parts: HTMLElement[]) => {
    for (const el of shown) el.remove();
    shown = parts;
    // Moving the footer would drop the keyboard focus from a link in it, so the parts go before it.
    if (footerHost.isConnected) footerHost.before(...shown);
    else document.body.append(...shown);
    update(summaryIn(shown), shown.length > 0);
  };
  const load = async (wanted: string) => {
    loading.add(wanted);
    update(null, true);
    try {
      const parts = await fetchParts(wanted);
      known.set(wanted, parts);
      if (path === wanted) show(parts);
    } catch {
      // The search itself still works; the next visit to the example tries again.
      if (path === wanted) update("", false);
    } finally {
      loading.delete(wanted);
    }
  };
  const loadMissing = () => {
    if (!path || known.has(path)) return;
    if (loading.has(path)) update(null, true);
    else void load(path);
  };
  const sync = () => {
    if (exampleNow() === path) return;
    path = exampleNow();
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
