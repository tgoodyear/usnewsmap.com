/**
 * The API puts an example page's "About this search" section and its links
 * to other examples of its era at the end of <body> (`about_section` and
 * `related_links` in crates/usnm-api/src/site.rs), outside the app. They
 * describe the page that was loaded, so they show only while the address is
 * still that page's path: a search or another example picked in the app
 * hides them, and Back shows them again.
 */
export function syncRelatedSearches(): () => void {
  const parts = ["search-about", "related-searches"]
    .map((id) => document.getElementById(id))
    .filter((el): el is HTMLElement => el !== null);
  if (parts.length === 0) return () => {};
  const path = window.location.pathname;
  const sync = () => {
    for (const el of parts) el.hidden = window.location.pathname !== path;
  };
  window.addEventListener("popstate", sync);
  return () => window.removeEventListener("popstate", sync);
}
