import { useState } from "react";
import { exampleForPath } from "../examples";
import { languageName } from "../lib/languages";

interface Link {
  href: string;
  label: string;
  /** Shown on hover: the example's English description. */
  tip?: string;
}

interface Props {
  /** The server's list of indexable example searches (#common-searches in the static page). */
  links: readonly { href: string; label: string }[];
}

/** The group for listed searches that aren't curated examples. */
const OTHER = "Other";

const eraLabel = (era: string) => (era === OTHER ? era : era.replace("-", "–"));

interface GroupedProps {
  /** Group key to its links, in the order the buttons show. */
  groups: Map<string, Link[]>;
  /** "era" or "language": the summary, nav and list names use it. */
  noun: string;
  label: (key: string) => string;
  /** The list's accessible name for a group. */
  listName: (label: string) => string;
}

/**
 * A closed `<details>` that, opened, shows one group's examples at a time,
 * picked with a row of buttons. Every listed example stays in the rendered
 * page (the other groups are only hidden), so a crawler that renders the page
 * still finds a link to each example page, not just the three cards.
 */
function GroupedExamples({ groups, noun, label, listName }: GroupedProps) {
  const keys = [...groups.keys()];
  const [picked, setPicked] = useState<string | undefined>(undefined);
  if (keys.length === 0) return null;
  const shown = picked !== undefined && groups.has(picked) ? picked : keys[0]!;
  const Noun = noun[0]!.toUpperCase() + noun.slice(1);
  return (
    <details className="browse-examples">
      <summary>Browse examples by {noun}</summary>
      <nav aria-label={`Example searches by ${noun}`}>
        <div className="browse-examples__groups" role="group" aria-label={Noun}>
          {keys.map((key) => (
            <button key={key} type="button" aria-pressed={key === shown} onClick={() => setPicked(key)}>
              {label(key)}
            </button>
          ))}
        </div>
        {keys.map((key) => (
          <ul key={key} hidden={key !== shown} aria-label={listName(label(key))}>
            {[...groups.get(key)!]
              .sort((a, b) => a.label.localeCompare(b.label, "en"))
              .map(({ href, label: text, tip }) => (
                <li key={href}>
                  <a href={href} title={tip}>
                    {text}
                  </a>
                </li>
              ))}
          </ul>
        ))}
      </nav>
    </details>
  );
}

/** "Browse examples by era", closed by default below the home page's cards. */
export function BrowseExamples({ links }: Props) {
  const byEra = new Map<string, Link[]>();
  for (const link of links) {
    const era = exampleForPath(link.href)?.era ?? OTHER;
    byEra.set(era, [...(byEra.get(era) ?? []), link]);
  }
  const groups = new Map([...byEra].sort(([a], [b]) => (a === OTHER ? 1 : b === OTHER ? -1 : a.localeCompare(b))));
  return <GroupedExamples groups={groups} noun="era" label={eraLabel} listName={(l) => `Examples from ${l}`} />;
}

/**
 * "Browse examples by language": the listed curated examples that search one
 * language's papers (`view.lang`), one language at a time, each link titled
 * with its English description.
 */
export function BrowseExamplesByLanguage({ links }: Props) {
  const byLang = new Map<string, Link[]>();
  for (const link of links) {
    const example = exampleForPath(link.href);
    for (const code of example?.view.lang ?? []) {
      byLang.set(code, [...(byLang.get(code) ?? []), { ...link, tip: example!.blurb }]);
    }
  }
  const groups = new Map([...byLang].sort(([a], [b]) => languageName(a).localeCompare(languageName(b), "en")));
  return (
    <GroupedExamples
      groups={groups}
      noun="language"
      label={(code) => languageName(code)}
      listName={(l) => `Examples in ${l}`}
    />
  );
}
