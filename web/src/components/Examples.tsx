import { useEffect, useRef } from "react";
import { exampleForPath, examplePath, examplesShown, type Example } from "../examples";
import { DEFAULTS, type ViewState } from "../state/url";

interface Props {
  /** Every example, in the order to show them. */
  order: readonly Example[];
  /** How many times "Show more" has been pressed. */
  clicks: number;
  onMore: () => void;
  onPick: (view: ViewState) => void;
  /** Undefined when no server discovery list is available; [] is verified empty. */
  searchLinks?: readonly { href: string; label: string }[];
}

/**
 * The home page's example cards: the first few of `order`, and a button that
 * adds the next ones below them until every example has shown.
 */
export function Examples({ order, clicks, onMore, onPick, searchLinks }: Props) {
  const eligible = searchLinks === undefined ? null : new Set(searchLinks.map(({ href }) => href));
  const cards = order
    .map((ex) => {
      const view = { ...DEFAULTS, ...ex.view };
      return { title: ex.title, blurb: ex.blurb, href: examplePath(ex), view };
    })
    .filter((card) => eligible === null || eligible.has(card.href));
  const linked = new Set(cards.map((card) => card.href));
  const additional = (searchLinks ?? [])
    // Searches that aren't curated examples; language examples stay out of the cards.
    .filter(({ href }) => !linked.has(href) && !exampleForPath(href))
    .map(({ href, label }) => ({
      title: label,
      blurb: "Explore matching newspaper pages on the map.",
      href,
      view: null,
    }));
  const all = [...cards, ...additional];
  const shown = examplesShown(all, clicks);
  const left = all.length - shown.length;
  const list = useRef<HTMLUListElement>(null);
  // After "Show more", the index of the first card it added, to move focus
  // there: keyboard and screen reader users land on the new cards, and focus
  // isn't lost when the button goes away after the last ones.
  const focusFrom = useRef<number | null>(null);

  useEffect(() => {
    const index = focusFrom.current;
    if (index === null) return;
    focusFrom.current = null;
    list.current?.children[index]?.querySelector("a")?.focus();
  }, [shown.length]);

  return (
    <>
      <ul className="examples" id="examples" ref={list}>
        {shown.map((ex) => {
          return (
            <li key={ex.href}>
              <a
                href={ex.href}
                className="example"
                onClick={(event) => {
                  if (
                    !ex.view ||
                    event.button !== 0 ||
                    event.metaKey ||
                    event.ctrlKey ||
                    event.shiftKey ||
                    event.altKey
                  )
                    return;
                  event.preventDefault();
                  onPick(ex.view);
                }}
              >
                <strong>{ex.title}</strong>
                <span>{ex.blurb}</span>
              </a>
            </li>
          );
        })}
      </ul>
      {left > 0 && (
        <p className="examples__more">
          <button
            type="button"
            className="link-button"
            aria-controls="examples"
            onClick={() => {
              focusFrom.current = shown.length;
              onMore();
            }}
          >
            Show more examples
          </button>
        </p>
      )}
    </>
  );
}
