import { exampleForPath } from "../examples";

interface Props {
  /** The server's list of indexable example searches (#common-searches in the static page). */
  links: readonly { href: string; label: string }[];
}

/** The heading of the group for searches that aren't curated examples. */
const OTHER = "More searches";

/**
 * Every listed example search as a plain link, below the home page's cards,
 * grouped by era (oldest first) and sorted by label within each era. The
 * static page carries the same list, but the app replaces it, and the cards
 * show only a few until "Show more" is pressed: without this, the rendered
 * home page links to three example pages, so a crawler that renders the page
 * finds the rest only through the sitemap.
 */
export function AllSearches({ links }: Props) {
  if (links.length === 0) return null;
  const groups = new Map<string, { href: string; label: string }[]>();
  for (const link of links) {
    const era = exampleForPath(link.href)?.era ?? OTHER;
    groups.set(era, [...(groups.get(era) ?? []), link]);
  }
  const eras = [...groups.keys()].sort((a, b) => (a === OTHER ? 1 : b === OTHER ? -1 : a.localeCompare(b)));
  return (
    <nav id="all-searches" aria-labelledby="all-searches-title">
      <h2 id="all-searches-title">All {links.length} newspaper searches</h2>
      <div className="all-searches__eras">
        {eras.map((era) => {
          const id = `all-searches-${era.replace(/[^0-9a-z]+/gi, "-").toLowerCase()}`;
          const sorted = [...groups.get(era)!].sort((a, b) => a.label.localeCompare(b.label, "en"));
          return (
            <section key={era} className="all-searches__era" aria-labelledby={id}>
              <h3 id={id}>{era === OTHER ? era : era.replace("-", "–")}</h3>
              <ul>
                {sorted.map(({ href, label }) => (
                  <li key={href}>
                    <a href={href}>{label}</a>
                  </li>
                ))}
              </ul>
            </section>
          );
        })}
      </div>
    </nav>
  );
}
