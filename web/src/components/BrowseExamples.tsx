import { useState } from "react";
import { exampleForPath } from "../examples";

interface Props {
  /** The server's list of indexable example searches (#common-searches in the static page). */
  links: readonly { href: string; label: string }[];
}

/** The group for listed searches that aren't curated examples. */
const OTHER = "Other";

const eraLabel = (era: string) => (era === OTHER ? era : era.replace("-", "–"));

/**
 * "Browse examples by era", closed by default below the home page's cards.
 * Opened, it shows one era's examples at a time, picked with a row of era
 * buttons. Every listed example stays in the rendered page (the other eras are
 * only hidden), so a crawler that renders the page still finds a link to each
 * example page, not just the three cards.
 */
export function BrowseExamples({ links }: Props) {
  const groups = new Map<string, { href: string; label: string }[]>();
  for (const link of links) {
    const era = exampleForPath(link.href)?.era ?? OTHER;
    groups.set(era, [...(groups.get(era) ?? []), link]);
  }
  const eras = [...groups.keys()].sort((a, b) => (a === OTHER ? 1 : b === OTHER ? -1 : a.localeCompare(b)));
  const [picked, setPicked] = useState<string | undefined>(undefined);
  if (eras.length === 0) return null;
  const shown = picked !== undefined && groups.has(picked) ? picked : eras[0]!;
  return (
    <details className="browse-examples">
      <summary>Browse examples by era</summary>
      <nav aria-label="Example searches by era">
        <div className="browse-examples__eras" role="group" aria-label="Era">
          {eras.map((era) => (
            <button key={era} type="button" aria-pressed={era === shown} onClick={() => setPicked(era)}>
              {eraLabel(era)}
            </button>
          ))}
        </div>
        {eras.map((era) => (
          <ul key={era} hidden={era !== shown} aria-label={`Examples from ${eraLabel(era)}`}>
            {[...groups.get(era)!]
              .sort((a, b) => a.label.localeCompare(b.label, "en"))
              .map(({ href, label }) => (
                <li key={href}>
                  <a href={href}>{label}</a>
                </li>
              ))}
          </ul>
        ))}
      </nav>
    </details>
  );
}
