import type { ReactNode } from "react";
import type { Meta, OcrJa, ScanSource, Sources, Status, Versions, YearPages } from "../api/types";
import { languageName } from "../lib/languages";
import { AMERICAN_STORIES_BADGE } from "../lib/matchSource";
import { Rights } from "../sources/Rights";
import { servedSources, sourceById } from "../sources/registry";
import { count, when } from "./format";
import { auditRate, japaneseOcr, lastUpdate, localDate, longDate, ocrAudit } from "./now";
import { LanguagesSection, PageLanguagesSection, SortableTable, StatesSection, type Column } from "./PagesTables";
import { Bar, Ext, OCR_STATUS, Table, Time, Unavailable } from "./parts";
import {
  byDecade,
  dayDate,
  featureChanges,
  mainIndexPages,
  pagesChange,
  publishedVersions,
  reasonLabel,
  statesWithPages,
  type DecadePages,
} from "./datasets";

/**
 * The sections of the dataset details page that say what the site searches
 * (07 §7.10): what's in the index, each dataset, the pages we read
 * ourselves, languages, places and versions. Every number comes from
 * `/v1/status`, `/v1/meta` or `/v1/versions`; the rest is fixed text, or a source's entry in
 * `catalog/sources.toml`. The `meta` given here is for the version
 * `/v1/status` describes, or undefined.
 */

const REPO = "https://github.com/tgoodyear/usnewsmap.com";
const LANGUAGE_REPORT = `${REPO}/tree/main/docs/reports/2026-10-language-analysis`;
const OVERRIDES = `${REPO}/tree/main/catalog/overrides`;
const issue = (n: number) => `${REPO}/issues/${n}`;

const plural = (n: number, one: string, many: string) => `${count(n)} ${n === 1 ? one : many}`;

/** 1. What's in the index: the totals, then pages by decade. */
export function InTheIndex({ s }: { s: Status }) {
  const p = s.published;
  const states = statesWithPages(s);
  const years = p.by_year;
  const main = mainIndexPages(s);
  return (
    <section aria-labelledby="in-the-index" className="status-section">
      <h2 id="in-the-index">What&apos;s in the index</h2>
      <p className="status-lead">
        The site covers {plural(p.pages, "newspaper page", "newspaper pages")} from{" "}
        {plural(p.titles, "newspaper", "newspapers")} published in {plural(p.places, "place", "places")}
        {states !== null && <> in {plural(states, "state or territory", "states and territories")}</>}, dated{" "}
        {longDate(p.bounds.from)} to {longDate(p.bounds.to)}
        {years && years.length > 0 && <>, with pages from {plural(years.length, "year", "different years")}</>}.
        {main !== null && (
          <>
            {" "}
            The main index has text for {count(main)} of these pages
            {p.ja ? `, and the Japanese index for ${count(p.ja.pages)}` : ""}. A page with no text at all can&apos;t
            come up in a search.
          </>
        )}
      </p>
      <p className="status-meta">
        This is the version of the search index the site searches now (<code>{p.index_version}</code>), whose build
        finished {localDate(lastUpdate(s))}.
      </p>
      {years && years.length > 0 && <Coverage years={years} />}
    </section>
  );
}

const W = 960;
const H = 140;

/** Pages by decade as bars; the table under it has the same numbers. */
function Coverage({ years }: { years: YearPages[] }) {
  const decades = byDecade(years);
  const max = Math.max(1, ...decades.map((d) => d.pages));
  const peak = decades.reduce<DecadePages>((a, d) => (d.pages > a.pages ? d : a), decades[0]!);
  const bw = W / Math.max(decades.length, 1);
  const first = decades[0]!.decade;
  const last = decades[decades.length - 1]!.decade;
  const summary =
    first === last
      ? `Pages by decade: all ${count(peak.pages)} are from the ${first}s.`
      : `Pages by decade, ${first}s to ${last}s; the most are from the ${peak.decade}s, ${count(peak.pages)} pages.`;
  return (
    <section aria-labelledby="coverage" className="status-subsection">
      <h3 id="coverage">Coverage over time</h3>
      <figure className="throughput coverage">
        <div className="throughput__plot">
          <span className="throughput__max" aria-hidden="true">
            {count(max)}
          </span>
          <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={summary}>
            <line className="throughput__base" x1={0} x2={W} y1={H - 0.5} y2={H - 0.5} />
            {decades.map((d, i) => {
              const bh = d.pages > 0 ? Math.max(2, (d.pages / max) * (H - 4)) : 0;
              return (
                <rect
                  key={d.decade}
                  className="throughput__bar"
                  x={i * bw + 1}
                  y={H - bh}
                  width={Math.max(bw - 2, 1)}
                  height={bh}
                >
                  <title>{`${d.decade}s: ${count(d.pages)} pages`}</title>
                </rect>
              );
            })}
          </svg>
        </div>
        <figcaption className="throughput__axis">
          <span>{first}s</span>
          <span>{summary}</span>
          <span>{last}s</span>
        </figcaption>
      </figure>
      <details className="status-table">
        <summary>Show the table of pages by decade</summary>
        <Table
          caption="Pages by decade"
          head={["Decade", "Pages"]}
          numeric={[1]}
          empty="No pages."
          rows={decades.map((d) => [`${d.decade}s`, count(d.pages)])}
        />
      </details>
    </section>
  );
}

/** What one dataset is, where it's from, and how it's searched. */
function Facts({ items }: { items: [string, ReactNode][] }) {
  const overview = items.filter(([key]) => key === "What it is" || key === "In the index");
  const details = items.filter(([key]) => key !== "What it is" && key !== "In the index");
  return (
    <>
      {overview.map(([key, value]) => (
        <p key={key}>
          {key === "In the index" && <strong>Search index: </strong>}
          {value}
        </p>
      ))}
      <details>
        <summary>Sources, rights and search behavior</summary>
        <dl className="dataset-facts">
          {details.map(([key, value]) => (
            <div key={key}>
              <dt>{key}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      </details>
    </>
  );
}

/** 2. The datasets, one subsection each. */
export function TheDatasets({ s, meta, now }: { s: Status; meta: Meta | undefined; now: number }) {
  const sources = s.published.sources;
  const as = sources?.american_stories ?? null;
  const loc = sourceById("loc");
  const psu = sourceById("psu");
  const penn = scansOf(s, "psu");
  const hasLoc = servedSources(sources).includes(loc);
  return (
    <section aria-labelledby="datasets" className="status-section">
      <h2 id="datasets">The datasets</h2>
      <p>
        Newspaper scans come from {hasLoc && loc.name}
        {hasLoc && penn && " and from "}
        {penn && <>Penn State&apos;s {psu.name}</>}. Search combines {hasLoc && "the Library of Congress text, "}
        {penn && <>Penn State&apos;s text, </>}
        {as?.searched ? "American Stories' text" : "American Stories where enabled"}, and selected replacement OCR
        described below.
      </p>
      {hasLoc && <ChroniclingAmerica s={s} layout={meta?.text_layout} />}
      {penn && <PennState scans={penn} layout={meta?.text_layout} />}
      <AmericanStories as={as} known={sources !== undefined} layout={meta?.text_layout} />
      <JapanesePages s={s} now={now} />
      <section aria-labelledby="ds-later" className="status-subsection">
        <h3 id="ds-later">More to come</h3>
        <p>
          Records of Congress (the Congressional Globe, the Annals of Congress, the Register of Debates and the Serial
          Set) are planned as a second collection, searched apart from the newspapers. They will be listed here when
          they go live (<Ext href={issue(229)}>#229</Ext>).
        </p>
      </section>
    </section>
  );
}

/**
 * The sources of scans this page has a section for. A test holds it to
 * `catalog/sources.toml`, so a release can't have pages from a source the
 * page doesn't describe.
 */
export const DESCRIBED_SCANS = ["loc", "psu"];

/** The version's scans from one source, or null when it has none or doesn't say. */
function scansOf(s: Status, id: string): ScanSource | null {
  return s.published.sources?.scans?.find((c) => c.id === id && c.pages > 0) ?? null;
}

/**
 * `layout` is the served version's `text_layout` (`/v1/meta`): from layout 3
 * the text of a page we read again is searched beside the Library of
 * Congress's, not in its place.
 */
function ChroniclingAmerica({ s, layout }: { s: Status; layout: Meta["text_layout"] }) {
  const p = s.published;
  const loc = sourceById("loc");
  // LoC's own pages, or all of the version's when it doesn't count pages by source.
  const scans = scansOf(s, "loc");
  const pages = scans?.pages ?? p.pages;
  // The pages with text aren't counted by source.
  const main = pages === p.pages ? mainIndexPages(s) : null;
  return (
    <section aria-labelledby="ds-loc" className="status-subsection">
      <h3 id="ds-loc">{loc.name}</h3>
      <Facts
        items={[
          [
            "What it is",
            <>
              Historic American newspapers digitized through the National Digital Newspaper Program (NEH and Library of
              Congress), with machine-readable text produced by optical character recognition (OCR).
            </>,
          ],
          [
            "Source",
            <>
              <Ext href={loc.home}>{loc.name}</Ext>, at the Library of Congress
            </>,
          ],
          ["Rights", <Rights key="r" source={loc} />],
          [
            "In the index",
            <>
              {plural(pages, "page", "pages")} from {plural(scans?.titles ?? p.titles, "newspaper", "newspapers")},
              dated {longDate(scans?.first ?? p.bounds.from)} to {longDate(scans?.last ?? p.bounds.to)}
              {main !== null && <>, {count(main)} of them with text in the main index</>}
            </>,
          ],
          [
            "How it's searched",
            <>
              {layout === 3 || layout === 4
                ? "Every search reads the Library of Congress's text, and on the pages we read again ourselves (below) our text too."
                : "Every search reads the Library of Congress's text, except on the pages we read again ourselves (below), where our text is searched in its place."}{" "}
              Each result links to the page image at the Library of Congress.
            </>,
          ],
        ]}
      />
    </section>
  );
}

/** Penn State's own scans, beside the ones it sent to LoC (04 §4.12). */
function PennState({ scans, layout }: { scans: ScanSource; layout: Meta["text_layout"] }) {
  const psu = sourceById("psu");
  return (
    <section aria-labelledby="ds-psu" className="status-subsection">
      <h3 id="ds-psu">{psu.name}</h3>
      <Facts
        items={[
          [
            "What it is",
            <>
              Pennsylvania newspapers digitized by Penn State University Libraries and served from its own site, with
              text produced by optical character recognition (OCR).
            </>,
          ],
          [
            "Source",
            <>
              <Ext href={psu.home}>{psu.name}</Ext>, at {psu.holder}
            </>,
          ],
          ["Dates", psu.dates],
          ["Rights", <Rights key="r" source={psu} />],
          [
            "In the index",
            <>
              {plural(scans.pages, "page", "pages")} from {plural(scans.titles, "newspaper", "newspapers")}, in{" "}
              {plural(scans.batches, "batch", "batches")}
              {scans.first && scans.last && (
                <>
                  , dated {longDate(scans.first)} to {longDate(scans.last)}
                </>
              )}
            </>,
          ],
          [
            "Pages in both collections",
            <>
              Some of these pages are also in Chronicling America. Each is counted and searched once. We keep a copy
              with text over one without. When both have text, we normally keep the Library of Congress&apos;s.
            </>,
          ],
          [
            "How it's searched",
            <>
              {layout === 3 || layout === 4
                ? "Every search reads Penn State's text of these pages, and on the pages we read again ourselves (below) our text too."
                : "Every search reads Penn State's text of these pages, except on the pages we read again ourselves (below), where our text is searched in its place."}{" "}
              Each result links to the page at Penn State.
            </>,
          ],
        ]}
      />
    </section>
  );
}

/**
 * American Stories' facts. `layout` is the served version's `text_layout`
 * (`/v1/meta`): with one field for the texts (2, or 3 with our OCR's
 * replaced LoC text too) its text is always searched, and the search's count
 * has no American Stories-only pages; undefined when the API doesn't say.
 */
function AmericanStories({
  as,
  known,
  layout,
}: {
  as: Sources["american_stories"];
  known: boolean;
  layout: Meta["text_layout"];
}) {
  const source = sourceById("american-stories");
  return (
    <section aria-labelledby="ds-american-stories" className="status-subsection">
      <h3 id="ds-american-stories">{source.name}</h3>
      <Facts
        items={[
          [
            "What it is",
            <>
              A second reading of most of Chronicling America&apos;s scans (Dell et al. 2023), made with a model that
              reads each page&apos;s layout, article by article.
            </>,
          ],
          [
            "Source",
            <>
              <Ext href={source.home}>{source.name} on Hugging Face</Ext>; paper:{" "}
              <Ext href="https://arxiv.org/abs/2308.12477">arXiv:2308.12477</Ext>
            </>,
          ],
          ["Licence", <Rights key="l" source={source} />],
          ["In the index", americanStoriesPages(as, known)],
          ["How it's searched", americanStoriesSearch(as, layout)],
        ]}
      />
    </section>
  );
}

function americanStoriesSearch(as: Sources["american_stories"], layout: Meta["text_layout"]): ReactNode {
  const oneField = layout !== undefined && layout >= 2;
  if (as && !as.searched && !oneField) {
    return "This server has its text switched off, so searches read the Library of Congress text alone.";
  }
  const match = "a page when its Library of Congress and American Stories texts together have the words";
  const badge = `When a page matched only in American Stories' text, the result says so with an "${AMERICAN_STORIES_BADGE}" badge`;
  // One field for the texts: always searched, and no count of the pages only American Stories matched.
  if (as && oneField) return `Every search reads both texts: it finds ${match}. ${badge}.`;
  const finds = as ? "A search finds" : "Once its text is in the index, a search will find";
  return `${finds} ${match}. ${badge}${layout === 1 ? ", and the search's page count says how many pages that is" : ""}.`;
}

function americanStoriesPages(as: Sources["american_stories"], known: boolean): ReactNode {
  if (!known) return "This server doesn't say.";
  if (!as) return "Not yet: the search index the site uses now doesn't have its text.";
  if (as.pages === null) return "Its text is in the index; this version does not report a page count.";
  return (
    <>
      {plural(as.pages, "page has", "pages have")} its text
      {as.only_pages !== null && as.only_pages > 0 && (
        <>
          , {plural(as.only_pages, "page", "pages")} of them with no Library of Congress text
          {as.searched && ", searchable only through American Stories"}
        </>
      )}
      {as.years !== null && <> ({plural(as.years, "year", "years")} of its text read)</>}
    </>
  );
}

function JapanesePages({ s, now }: { s: Status; now: number }) {
  const line = japaneseOcr(s, now);
  const o = s.ocr_ja?.available ? s.ocr_ja : null;
  const ja = s.published.ja;
  const latin = s.published.sources?.ja_latin ?? null;
  const mixed = latin?.by_reason.find((r) => r.reason === "mixed")?.pages ?? 0;
  // Pages of the newspapers that list Japanese, and of those the ones our OCR reads.
  const titlePages = s.published.by_language?.rows.find((r) => r.code === "jpn")?.pages ?? null;
  const targets = o && o.targets.pages > 0 ? o.targets.pages : null;
  return (
    <section aria-labelledby="ds-japanese" className="status-subsection">
      <h3 id="ds-japanese">Our OCR of the Japanese-language pages</h3>
      <Facts
        items={[
          [
            "What it is",
            <>
              The Library of Congress has little or no searchable text for the pages printed in Japanese in its
              Japanese-language newspapers, mostly those of the World War II incarceration camps
              {targets !== null && titlePages !== null && targets <= titlePages && (
                <>
                  : {count(targets)} of their {count(titlePages)} pages
                </>
              )}
              . We read those page images ourselves with NDLOCR-Lite, text-recognition software from Japan&apos;s
              National Diet Library.
            </>,
          ],
          [
            "Source",
            <>
              The page images at the Library of Congress, read with{" "}
              <Ext href="https://github.com/ndl-lab/ndlocr-lite">NDLOCR-Lite</Ext>
            </>,
          ],
          [
            "Rights",
            <>
              For the page images, the Library of Congress&apos;s{" "}
              <Ext href={sourceById("loc").rights_url}>rights and access statement</Ext>. The text is our own reading of
              them with NDLOCR-Lite, which the National Diet Library releases under{" "}
              <Ext href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</Ext>.
            </>,
          ],
          [
            "In the index",
            ja || latin ? (
              <>
                {ja ? `${plural(ja.pages, "Japanese page", "Japanese pages")} in an index of their own` : null}
                {ja && latin ? "; " : null}
                {latin
                  ? `the English and other Latin-script text we read on ${plural(latin.pages, "page", "pages")} in the main search${
                      mixed > 0
                        ? `, ${plural(mixed, "page", "pages")} of them where the Library of Congress text was partly readable`
                        : ""
                    }`
                  : null}
              </>
            ) : (
              "No Japanese OCR is reported for this search index."
            ),
          ],
          [
            "How it's searched",
            <>
              A search with any Japanese character searches only the Japanese pages, by character. Other searches read
              the Library of Congress text, or the Latin-script text we found on a page in its place when the Library of
              Congress has none for that page or ours reads more words. Results from our OCR carry an &quot;Our
              OCR&quot; badge.
            </>,
          ],
        ]}
      />
      {line && <JapaneseProgress line={line} o={o} now={now} />}
    </section>
  );
}

function JapaneseProgress({
  line,
  o,
  now,
}: {
  line: NonNullable<ReturnType<typeof japaneseOcr>>;
  o: OcrJa | null;
  now: number;
}) {
  return (
    <>
      <p className="status-ocr__line">{line.text}</p>
      {line.progress && <Bar value={line.progress.done} max={line.progress.total} label={line.progress.label} />}
      <p>{line.searchable}</p>
      {o && (
        <p className="status-meta">
          Last report <Time iso={o.updated_at} now={now} />
          {o.engine && <> · {o.engine.replace(/^(\S+ [0-9a-f]{7})[0-9a-f]+$/, "$1")}</>}
        </p>
      )}
    </>
  );
}

const REASON_COLUMNS: Column<{ reason: string; pages: number }>[] = [
  { key: "reason", label: "Why we read it", value: (r) => reasonLabel(r.reason) },
  { key: "pages", label: "Pages", numeric: true, value: (r) => r.pages, cell: (r) => count(r.pages) },
];

const TITLE_COLUMNS: Column<{ lccn: string; name: string; pages: number }>[] = [
  { key: "name", label: "Newspaper", value: (r) => r.name },
  { key: "lccn", label: "LCCN", value: (r) => r.lccn },
  { key: "pages", label: "Pages", numeric: true, value: (r) => r.pages, cell: (r) => count(r.pages) },
];

const ENGINE_COLUMNS: Column<{ source: string; engine: string; pages: number }>[] = [
  { key: "engine", label: "Software", value: (r) => r.engine },
  { key: "pages", label: "Pages", numeric: true, value: (r) => r.pages, cell: (r) => count(r.pages) },
];

/** 3. Pages we read ourselves, and why. */
export function OurOcr({ s, now }: { s: Status; now: number }) {
  const sources = s.published.sources;
  const latin = sources?.ja_latin ?? null;
  const local = sources?.ocr_local ?? null;
  const audit = ocrAudit(s, now);
  return (
    <section aria-labelledby="own-ocr" className="status-section">
      <h2 id="own-ocr">Pages we read ourselves</h2>
      <p>
        <a href="/credits">OCR engine and model credits</a>, with their sources and licences.
      </p>
      <p>
        Missing or garbled text hides search matches. We reprocess selected scans and use replacement text only after
        quality checks. The counts below include replacements in the published index, not work still being processed.
      </p>
      <p>
        The <Ext href={OCR_STATUS}>processing status page</Ext> shows the work still under way: scans fetched, pages per
        day and accuracy.
      </p>
      {sources === undefined ? (
        <p className="status-empty">This server doesn&apos;t say how many pages that is.</p>
      ) : !latin && !local ? (
        <p className="status-empty">The search index the site uses now has none of our own text in place of theirs.</p>
      ) : null}
      {latin && (
        <section aria-labelledby="own-ocr-japanese" className="status-subsection">
          <h3 id="own-ocr-japanese">Japanese-language newspapers</h3>
          <p>
            {plural(latin.pages, "page", "pages")} of {plural(latin.by_title.length, "newspaper", "newspapers")} are
            searched with the Latin-script text of our Japanese OCR.
          </p>
          <details className="status-table">
            <summary>Show the tables by reason and by newspaper</summary>
            <SortableTable
              caption="Pages we read, by reason"
              columns={REASON_COLUMNS}
              rows={latin.by_reason}
              rowKey={(r) => r.reason}
              initial={{ key: "pages", desc: true }}
            />
            <SortableTable
              caption="Pages we read, by newspaper"
              columns={TITLE_COLUMNS}
              rows={latin.by_title}
              rowKey={(r) => r.lccn}
              initial={{ key: "pages", desc: true }}
            />
          </details>
        </section>
      )}
      {local && (
        <section aria-labelledby="own-ocr-other" className="status-subsection">
          <h3 id="own-ocr-other">Other newspapers</h3>
          <p>
            On {plural(local.pages, "page", "pages")} our reading replaced the Library of Congress&apos;s, where ours is
            in the same language and misreads clearly fewer common words.
          </p>
          <details className="status-table">
            <summary>Show the table by OCR software</summary>
            <SortableTable
              caption="Pages with our text, by OCR software"
              columns={ENGINE_COLUMNS}
              rows={local.by_engine}
              rowKey={(r) => `${r.source} ${r.engine}`}
              initial={{ key: "pages", desc: true }}
            />
          </details>
        </section>
      )}
      {audit && <OcrAudit audit={audit} s={s} />}
    </section>
  );
}

/** The OCR quality audit: progress, then the summary by language. */
function OcrAudit({ audit, s }: { audit: NonNullable<ReturnType<typeof ocrAudit>>; s: Status }) {
  const q = s.ocr_quality?.available ? s.ocr_quality : null;
  const rows = q?.finished_at ? (q.summary?.languages ?? []) : [];

  return (
    <section aria-labelledby="ocr-audit" className="status-subsection">
      <h3 id="ocr-audit">How well the Library of Congress text reads</h3>
      <p>
        To find the pages worth reading again, we check how readable the Library of Congress&apos;s text is. For a
        sample of pages, we detect each page&apos;s language and count how often that language&apos;s 20 most common
        words are misread by one letter (&quot;tbe&quot; for &quot;the&quot;, &quot;ift&quot; for German
        &quot;ist&quot;) instead of read correctly. The table calls this the misread rate.
      </p>
      <p className="status-ocr__line">{audit.text}</p>
      {audit.progress && <Bar value={audit.progress.done} max={audit.progress.total} label={audit.progress.label} />}
      {audit.agreement && <p>{audit.agreement}</p>}
      {rows.length > 0 && (
        <Table
          caption="Misread rate by page language"
          head={["Language", "Pages sampled", "Misread rate, median page", "Pages with misread rate over 10%"]}
          numeric={[1, 2, 3]}
          empty="No languages."
          rows={rows.map((r) => [
            languageName(r.language),
            count(r.pages),
            auditRate(r.damage_rate_median),
            auditRate(r.damaged_share),
          ])}
        />
      )}
      {rows.some((r) => r.damage_rate_median === null) && (
        <p className="status-note">– means we have no word list for that language.</p>
      )}
    </section>
  );
}

/**
 * 4. Languages: by each page's own language when the version has it (the
 * language filter's counts, `/v1/meta`), then by catalog language
 * (`/v1/status`); by catalog language alone on a version without.
 */
export function Languages({ s, meta }: { s: Status; meta: Meta | undefined }) {
  const l = s.published.by_language;
  const byPage =
    meta?.language_filter === "page" && meta.languages?.every((r) => r.pages !== null) ? meta.languages : null;
  const report = (
    <>
      The <Ext href={LANGUAGE_REPORT}>language report</Ext> describes each language&apos;s pages, where their text comes
      from and how well it reads.
    </>
  );
  return (
    <section aria-labelledby="languages" className="status-section">
      <h2 id="languages">Languages</h2>
      {byPage ? (
        <p>
          Pages are counted by their own language, found from the words on each page, which is what the search&apos;s
          language filter matches. A page that mixes two languages counts in each. A page too short or too garbled to
          tell counts in the languages the Library of Congress catalogs for its newspaper. A page of a newspaper
          cataloged in a language we have no word list for, such as Japanese, also counts in that language. {report}
        </p>
      ) : (
        <p>
          Pages are counted by the languages the Library of Congress catalogs for their newspaper, so every page of a
          newspaper has its languages. {report}
        </p>
      )}
      {byPage && <PageLanguagesSection rows={byPage} total={s.published.pages} />}
      {l ? (
        <LanguagesSection data={l} byCatalog={byPage !== null} />
      ) : (
        !byPage && <p className="status-empty">This server doesn&apos;t list languages.</p>
      )}
    </section>
  );
}

/** 5. Places: how papers are placed, the corrections and the known gaps. */
export function Places({ s }: { s: Status }) {
  const p = s.published;
  return (
    <section aria-labelledby="places" className="status-section">
      <h2 id="places">Places</h2>
      <p>
        Each newspaper is on the map at the town the Library of Congress says it was published in, and all its pages are
        counted there. The town&apos;s point comes from our own corrections first, then from the Library of
        Congress&apos;s records and the US Census Bureau&apos;s list of places; a town none of them places is put at the
        middle of its state. Towns placed only roughly, at a county or a state, have a hollow marker.
      </p>
      <p>
        Our corrections are in <Ext href={OVERRIDES}>catalog/overrides</Ext> in the site&apos;s source code. Each
        records when it was made, why, its source, and the issue or pull request where it was decided, and keeps its
        earlier values when it changes.
      </p>
      <p>
        Known gaps: a few towns couldn&apos;t be placed from the sources we checked. A correction that moves a newspaper
        to another town takes effect at the next full rebuild; a corrected point or name for a town takes effect at the
        next update. The checks and their sources are on <Ext href={issue(235)}>#235</Ext>.
      </p>
      {p.by_state && <StatesSection rows={p.by_state} pages={p.pages} />}
    </section>
  );
}

/** 7. Versions: the published index versions, newest first, and what each changed. */
export function VersionsSection({
  versions,
  error,
  now,
}: {
  versions: Versions | undefined;
  error: boolean;
  now: number;
}) {
  return (
    <section aria-labelledby="versions" className="status-section">
      <h2 id="versions">Versions</h2>
      <p>
        The site searches one version of the index at a time. An update adds new pages to it; a full rebuild makes the
        whole index again, and is when changes to every page, such as a new source of text, take effect.
      </p>
      {!versions ? (
        error ? (
          <Unavailable reason="The list of versions could not be loaded." />
        ) : (
          <p role="status">Loading…</p>
        )
      ) : !versions.available ? (
        <Unavailable reason={versions.reason ?? "The list of versions isn't available on this server."} />
      ) : (
        <VersionsTable versions={versions} now={now} />
      )}
    </section>
  );
}

function VersionsTable({ versions, now }: { versions: Versions; now: number }) {
  const list = publishedVersions(versions.versions);
  return (
    <>
      <p className="status-meta">
        From the pipeline&apos;s records, read <Time iso={versions.read_at} now={now} />.
      </p>
      <Table
        caption="Published versions, newest first"
        head={["Version", "Built", "Kind", "Pages", "Change in pages", "What changed"]}
        numeric={[3, 4]}
        empty="No version has been published yet."
        rows={list.map(({ v, before }) => {
          const changes = featureChanges(v, before);
          return [
            <span key="v">
              <code>{v.index_version}</code>
              {v.serving && <> (the site searches this one)</>}
            </span>,
            <time key="t" dateTime={v.published_at!} title={when(v.published_at!)}>
              {dayDate(v.published_at!)}
            </time>,
            v.full ? "Full rebuild" : "Update",
            count(v.pages),
            pagesChange(v, before),
            changes.length > 0 ? changes.join("; ") : "–",
          ];
        })}
      />
    </>
  );
}

/**
 * "The last update, …, was built on …": the newest published version and
 * what it added. Its `published_at` is when its build finished (`lastUpdate`).
 */
export function lastPublished(versions: Versions | undefined): string | null {
  if (!versions?.available) return null;
  const [newest] = publishedVersions(versions.versions);
  if (!newest) return null;
  const { v, before } = newest;
  const kind = v.full ? "full rebuild" : "update";
  const change = before ? v.pages - before.pages : null;
  const added =
    change === null
      ? ""
      : change > 0
        ? `, adding ${plural(change, "page", "pages")}`
        : change < 0
          ? `, with ${plural(-change, "page", "pages")} fewer`
          : ", with the same number of pages";
  const features = featureChanges(v, before);
  return `The last ${kind}, ${v.index_version}, was built on ${dayDate(v.published_at!)}: ${plural(v.pages, "page", "pages")}${added}.${
    features.length > 0 ? ` ${features.join("; ")}.` : ""
  }`;
}
