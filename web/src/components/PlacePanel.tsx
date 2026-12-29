import { creditHref } from "../lib/ocrCredits";
import { useInfiniteQuery } from "@tanstack/react-query";
import { ApiError, type SearchParams } from "../api/client";
import type { HitItem, HitSort } from "../api/types";
import { CONGRESS_SITES, hitTitle } from "../lib/congress";
import {
  AMERICAN_STORIES_BADGE,
  LOC_ORIGINAL_BADGE,
  LONG_S_BADGE,
  americanStoriesNote,
  locOriginalNote,
  longSNote,
} from "../lib/matchSource";
import { snippetSegments } from "../lib/snippet";
import { formatDate } from "../lib/time";
import { pageHref } from "../pageview/placement";
import { pagePath } from "../route";
import { placeHitsQuery } from "./placeHits";
import { skewSentence, type SkewInfo } from "../lib/skewText";

interface Props {
  params: SearchParams;
  version: string;
  placeId: string;
  placeName: string;
  sort: HitSort;
  onSort: (sort: HitSort) => void;
  windowHits: number;
  /** The place's relative rate in the current window (relative-rate view). */
  note?: SkewInfo;
  /** Synthetic fixtures: their LCCNs are invented, so LoC has no such pages. */
  synthetic: boolean;
  onClose: () => void;
}

const SORT_LABELS: Record<HitSort, string> = {
  oldest: "Oldest first",
  newest: "Newest first",
  relevant: "Most mentions",
};

/** Why a page is marked "Our OCR" (#139). */
const OCR_NOTE =
  "Machine-read text: we read this page again from its image to replace missing or poorly read Library of Congress text. Expect some misread characters. See the engine and model credits.";

/** Place drill-down (F-03): pages by date or by mentions, with snippets and LoC links. */
export function PlacePanel({
  params,
  version,
  placeId,
  placeName,
  sort,
  onSort,
  windowHits,
  note,
  synthetic,
  onClose,
}: Props) {
  // The same query as the prefetch after a search (#265): a prefetched list shows at once.
  const query = useInfiniteQuery(placeHitsQuery(params, version, placeId, sort));
  const first = query.data?.pages[0];
  const items = query.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <aside className="panel" aria-label={`Pages from ${placeName}`}>
      <header className="panel__head">
        <h2>{first?.place ? `${first.place.name}, ${first.place.state}` : placeName}</h2>
        <button type="button" className="button button--quiet" onClick={onClose} aria-label="Close">
          ✕
        </button>
      </header>
      {note && <p className="panel__skew">{skewSentence(placeName, note)}</p>}
      <p className="panel__summary">
        {first ? `${first.total.toLocaleString()} pages in this search` : "Loading…"}
        {first?.days !== undefined && ` on ${first.days.toLocaleString()} ${first.days === 1 ? "day" : "days"}`}
        {first && windowHits !== first.total ? ` · ${windowHits.toLocaleString()} up to the current date` : ""}
      </p>
      <div className="segmented" role="group" aria-label="Order of pages">
        {(["oldest", "newest", "relevant"] as const).map((s) => (
          <button key={s} type="button" aria-pressed={sort === s} onClick={() => onSort(s)}>
            {SORT_LABELS[s]}
          </button>
        ))}
      </div>
      {query.error && (
        <p role="alert" className="notice notice--error">
          {query.error instanceof ApiError
            ? (query.error.problem.hint ?? query.error.message)
            : "Could not load pages."}
        </p>
      )}
      <ol className="hits">
        {items.map((h) => (
          <Hit key={h.doc_id} h={h} synthetic={synthetic} />
        ))}
      </ol>
      {query.hasNextPage && (
        <button
          type="button"
          className="button"
          disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
        >
          {query.isFetchingNextPage ? "Loading…" : "Load more"}
        </button>
      )}
    </aside>
  );
}

/** One page in the list: date, newspaper (or Congress document), snippets and the viewer link. */
export function Hit({ h, synthetic }: { h: HitItem; synthetic: boolean }) {
  const asNote = americanStoriesNote(h);
  const locNote = locOriginalNote(h);
  const sNote = longSNote(h);
  // A Congress page opens in its series' viewer, not LoC's, and the badge's
  // note is about LoC's newspapers (#229).
  const site = h.congress ? (CONGRESS_SITES[h.congress.series] ?? "its source") : null;
  return (
    <li className="hit">
      <div className="hit__meta">
        <time dateTime={h.date}>{formatDate(h.date)}</time> · {hitTitle(h)} · page {h.seq}
        {h.front_page ? " (front page)" : ""}
        {h.ocr && !site && (
          <>
            {" "}
            <a className="badge badge--ocr" title={OCR_NOTE} href={creditHref(h.ocr.engine)}>
              Our OCR
              {/* The title isn't announced reliably or shown on touch: say it in text too. */}
              <span className="visually-hidden">. {OCR_NOTE}</span>
            </a>
          </>
        )}
        {asNote && (
          <>
            {" "}
            <span className="badge badge--ocr" title={asNote}>
              {AMERICAN_STORIES_BADGE}
              <span className="visually-hidden">. {asNote}</span>
            </span>
          </>
        )}
        {locNote && (
          <>
            {" "}
            <span className="badge badge--ocr" title={locNote}>
              {LOC_ORIGINAL_BADGE}
              <span className="visually-hidden">. {locNote}</span>
            </span>
          </>
        )}
        {sNote && (
          <>
            {" "}
            {/* The words shown differ from the search, so the reason opens by keyboard and touch too. */}
            <details className="badge-note">
              <summary className="badge badge--ocr">{LONG_S_BADGE}</summary>
              <p>{sNote}</p>
            </details>
          </>
        )}
      </div>
      {h.snippets.map((s, i) => (
        <p key={i} className="hit__snippet">
          {snippetSegments(s).map((seg, j) => (seg.mark ? <mark key={j}>{seg.text}</mark> : seg.text))}
        </p>
      ))}
      {synthetic ? (
        <p className="hit__demo">Demo page: not a real {site ? "Congress" : "Library of Congress"} page.</p>
      ) : (
        <>
          {h.links.viewer && (
            <a href={h.links.viewer} target="_blank" rel="noopener noreferrer">
              {site
                ? `View page at ${site}`
                : h.ocr
                  ? "View the page image at the Library of Congress"
                  : "View page at the Library of Congress"}
            </a>
          )}
          {/* The page view needs a layout, ours or LoC's, which the API says it has (#2026, #1907). */}
          {h.links.layout && (
            <>
              {h.links.viewer && " · "}
              <a href={pageHref(pagePath(h.doc_id), h.links.viewer)}>View page</a>
            </>
          )}
        </>
      )}
    </li>
  );
}
