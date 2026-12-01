interface Props {
  /** The server's list of indexable example searches (#common-searches in the static page). */
  links: readonly { href: string; label: string }[];
}

/**
 * Every listed example search as a plain link, below the home page's cards.
 * The static page carries the same list, but the app replaces it, and the
 * cards show only a few until "Show more" is pressed: without this, the
 * rendered home page links to three example pages, so a crawler that renders
 * the page finds the rest only through the sitemap.
 */
export function AllSearches({ links }: Props) {
  if (links.length === 0) return null;
  const sorted = [...links].sort((a, b) => a.label.localeCompare(b.label, "en"));
  return (
    <nav id="all-searches" aria-labelledby="all-searches-title">
      <h2 id="all-searches-title">All {sorted.length} newspaper searches</h2>
      <ul>
        {sorted.map(({ href, label }) => (
          <li key={href}>
            <a href={href}>{label}</a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
