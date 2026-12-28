import { memo, useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useQuery } from "@tanstack/react-query";
import { ApiError, api, submitWordFeedback } from "../api/client";
import type { PageLayout, WordVerdict } from "../api/types";
import { Brand } from "../components/Brand";
import { SERVED, TITLES } from "../route";
import { formatDate } from "../lib/time";
import {
  canMarkWords,
  canvasMeasure,
  clampZoom,
  confidenceHue,
  docParts,
  locViewerUrl,
  viewerFromSearch,
  MAX_ZOOM,
  MIN_ZOOM,
  nextIndex,
  hasWordBoxes,
  placeWords,
  viewerSite,
  ZOOM_STEP,
  type PlacedWord,
} from "./placement";
import { browserKey } from "./browserKey";
import { loadMarks, saveMark } from "./marks";
import { DeepZoom, type DeepZoomHandle, type DeepZoomState } from "./DeepZoom";
import { canDeepZoom, DEEP_STEP } from "./deepzoomGeometry";

const ext = { target: "_blank", rel: "noopener noreferrer" } as const;

type Mode = "text" | "overlay" | "scan";

/** `/page/<doc_id>`: one page redrawn in its scan layout (#2026, 07 §7.14). */
export default function PageViewPage({ docId }: { docId: string }) {
  const layout = useQuery({
    queryKey: ["page-layout", docId],
    queryFn: ({ signal }) => api.pageLayout(docId, signal),
  });
  const parts = docParts(docId);
  const label = parts ? `Page ${parts.seq}, ${formatDate(parts.date)}` : "Newspaper page";
  useEffect(() => {
    // The server's title names the newspaper and place, which the app doesn't know.
    const served = window.location.pathname === SERVED.path && SERVED.title !== TITLES.search;
    document.title = served ? SERVED.title : `${label} · US News Map`;
  }, [label]);
  // The hit's own link knows its archive (LoC, Penn State); a direct visit can only guess LoC from
  // the id, so that guess is dropped once the layout shows the scan is not LoC's.
  const given = viewerFromSearch(window.location.search);
  const scanHost = layout.data?.image?.iiif_base
    ? new URL(layout.data.image.iiif_base, "https://x.invalid").hostname
    : null;
  const viewer =
    given ?? (scanHost && !(scanHost === "loc.gov" || scanHost.endsWith(".loc.gov")) ? null : locViewerUrl(docId));
  const site = viewer ? viewerSite(viewer) : null;
  return (
    <div className="app pv-app">
      <header className="topbar">
        <Brand />
      </header>
      <main className="pv-main">
        <h1>{label}</h1>
        {parts && (
          <p className="pv-sub">
            LCCN {parts.lccn} · edition {parts.edition}
            {viewer && (
              <>
                {" · "}
                <a href={viewer} {...ext}>
                  View page at {site?.name}
                </a>
              </>
            )}
          </p>
        )}
        {layout.isPending ? (
          <p role="status" className="pv-state">
            Loading the page…
          </p>
        ) : layout.isError ? (
          layout.error instanceof ApiError && layout.error.problem.status === 404 ? (
            <section className="pv-state" aria-labelledby="pv-none">
              <h2 id="pv-none">No layout for this page yet</h2>
              <p>
                We hold no text with positions for this page, neither our own nor the Library of Congress's.{" "}
                {viewer ? (
                  <>
                    You can read it at{" "}
                    <a href={viewer} {...ext}>
                      {site?.name}
                    </a>
                    .
                  </>
                ) : (
                  <>
                    <a href="/">Search the newspapers</a> for other pages.
                  </>
                )}
              </p>
            </section>
          ) : (
            <div role="alert" className="pv-state">
              <p>The page could not be loaded. {layout.error.message}</p>
              <button type="button" onClick={() => void layout.refetch()}>
                Try again
              </button>
            </div>
          )
        ) : (
          <Viewer layout={layout.data} docId={docId} viewer={viewer} />
        )}
      </main>
    </div>
  );
}

function Viewer({ layout, docId: urlId, viewer }: { layout: PageLayout; docId: string; viewer: string | null }) {
  // The bare and `loc:` forms are one page: marks and feedback use the id the API returns.
  const docId = layout.doc_id || urlId;
  const scan = layout.image?.full || null;
  const wordLevel = hasWordBoxes(layout);
  const markable = canMarkWords(layout);
  const site = viewer ? viewerSite(viewer) : null;
  const [mode, setMode] = useState<Mode>(scan ? "overlay" : "text");
  const [conf, setConf] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [popoverRaw, setPopover] = useState<{ words: PlacedWord[]; index: number; x: number; y: number } | null>(null);
  const [scanFailed, setScanFailed] = useState(false);
  const hasScan = scan !== null && !scanFailed;
  const shown: Mode = hasScan ? mode : "text";
  // The scan is shown as a tiled deep-zoom image (#2088); if the viewer or its tiles fail, the
  // page falls back to the one full image below, and from there to text alone.
  const iiif = layout.image?.iiif_base;
  const [deepFailed, setDeepFailed] = useState(false);
  const deep = hasScan && shown !== "text" && !deepFailed && canDeepZoom(iiif, layout.width, layout.height);
  const deepRef = useRef<DeepZoomHandle>(null);
  const [deepState, setDeepState] = useState<DeepZoomState | null>(null);
  const failDeep = useCallback(() => setDeepFailed(true), []);

  // Measured once per layout, with a canvas: no DOM layout for 10,000 words.
  const words = useMemo(() => placeWords(layout, canvasMeasure()), [layout]);
  // A selection belongs to the layout it was made on: a refetch that replaces it drops the popover.
  const popover = popoverRaw && popoverRaw.words === words ? popoverRaw : null;
  // In Scan view the buttons are hidden, so the words stay readable to a screen reader as text.
  const transcript = useMemo(() => layout.lines.map((l) => l.words.map((w) => w.t).join(" ")).join("\n"), [layout]);
  // The word layer is mounted again when the view moves between the tiled scan and the plain
  // page, and the viewer mounts it a moment after it is asked to: `mounts` counts those, so
  // what is written onto the buttons is written again on the new ones.
  const wordsRef = useRef<HTMLDivElement>(null);
  const [mounts, setMounts] = useState(0);
  const layerMounted = useCallback(() => setMounts((n) => n + 1), []);
  const active = useRef(0);
  // This reader's marks on this page: a Viewer is mounted per page, so read once.
  const [marks, setMarks] = useState(() => loadMarks(docId));
  // Whether the last mark couldn't be sent. The mark itself stays in this browser.
  const [sendFailed, setSendFailed] = useState(false);
  // Sends can finish out of order: only the latest one decides the notice.
  const sendSeq = useRef(0);

  const el = (i: number) => wordsRef.current?.children[i] as HTMLButtonElement | undefined;

  const setActive = useCallback(
    (i: number, focus: boolean) => {
      const prev = wordsRef.current?.children[active.current] as HTMLElement | undefined;
      if (prev) prev.tabIndex = -1;
      active.current = i;
      const next = wordsRef.current?.children[i] as HTMLElement | undefined;
      if (next) {
        next.tabIndex = 0;
        // Over the tiled scan the viewer pans to the word (see `onFocus`); the browser's own
        // scrolling would move the layer inside the viewer instead.
        if (focus) next.focus({ preventScroll: deep });
      }
    },
    [deep],
  );

  // One tab stop for the whole page; arrow keys move it. Reapply the reader's marks.
  const tabStopFor = useRef<PlacedWord[] | null>(null);
  useEffect(() => {
    // A new layout starts at its first word; a layer mounted again keeps the reader's place.
    const same = tabStopFor.current === words;
    tabStopFor.current = words;
    setActive(same ? Math.min(active.current, Math.max(0, words.length - 1)) : 0, false);
  }, [words, deep, mounts, setActive]);
  useEffect(() => {
    // A new layout's buttons are reused by index: drop the last layout's marks first.
    wordsRef.current?.querySelectorAll("[data-verdict]").forEach((n) => n.removeAttribute("data-verdict"));
    if (!markable) return;
    const known = new Map(words.map((w) => [w.id, w.index]));
    for (const [id, verdict] of Object.entries(marks)) {
      const i = known.get(id);
      if (i !== undefined) {
        const node = wordsRef.current?.children[i] as HTMLElement | undefined;
        node?.setAttribute("data-verdict", verdict);
      }
    }
  }, [marks, words, markable, deep, mounts]);

  const indexOf = (target: EventTarget | null): number | null => {
    const node = (target as HTMLElement | null)?.closest?.("[data-i]") as HTMLElement | null;
    return node ? Number(node.dataset.i) : null;
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    const i = indexOf(e.target);
    if (i === null || e.altKey || e.ctrlKey || e.metaKey) return;
    const next = nextIndex(e.key, i, words.length);
    if (next !== null) {
      e.preventDefault();
      setActive(next, true);
      if (!deep) el(next)?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  };

  const onFocus = (e: React.FocusEvent) => {
    const i = indexOf(e.target);
    if (i === null) return;
    if (i !== active.current) setActive(i, false);
    if (deep) deepRef.current?.reveal(e.target as HTMLElement);
  };

  const openAt = (i: number) => {
    if (!markable) return;
    const box = el(i)?.getBoundingClientRect();
    if (box) setPopover({ words, index: i, x: box.left, y: box.bottom });
  };

  const onClick = (e: React.MouseEvent) => {
    // Over the tiled scan a pointer's click comes from the viewer, which can tell it from a
    // drag (`openAt` below); only a keyboard click, which has no detail, is taken here.
    if (deep && e.detail !== 0) return;
    const i = indexOf(e.target);
    if (i !== null) openAt(i);
  };

  const choose = (verdict: WordVerdict) => {
    if (!popover) return;
    const id = words[popover.index]?.id;
    if (!id) return;
    setMarks((m) => ({ ...m, [id]: verdict }));
    saveMark(docId, id, verdict);
    // One try, no retry: a failure keeps the local mark and says so, without blocking the page.
    const seq = ++sendSeq.current;
    submitWordFeedback(docId, id, verdict, browserKey()).then(
      () => {
        if (seq === sendSeq.current) setSendFailed(false);
      },
      () => {
        if (seq === sendSeq.current) setSendFailed(true);
      },
    );
    closePopover();
  };

  const closePopover = () => {
    const i = popover?.index;
    setPopover(null);
    if (i !== undefined) el(i)?.focus();
  };

  const marked = Object.keys(marks).length;
  const dz = deep ? deepState : null;
  const percent = Math.round((deep ? (dz?.zoom ?? 1) : zoom) * 100);
  // The words are in reading order; a roving tabindex keeps them to one tab stop.
  const wordLayer = (
    <div
      ref={wordsRef}
      className="pv-words"
      role="group"
      aria-label="Words on the page"
      onKeyDown={onKeyDown}
      onFocus={onFocus}
      onClick={onClick}
    >
      <Words words={words} />
    </div>
  );
  return (
    <>
      <div className="pv-toolbar">
        <fieldset className="pv-modes">
          <legend>Show</legend>
          <label>
            <input type="radio" name="pv-mode" checked={shown === "text"} onChange={() => setMode("text")} /> Text
          </label>
          {hasScan && (
            <>
              <label>
                <input type="radio" name="pv-mode" checked={shown === "overlay"} onChange={() => setMode("overlay")} />{" "}
                Text over scan
              </label>
              <label>
                <input type="radio" name="pv-mode" checked={shown === "scan"} onChange={() => setMode("scan")} /> Scan
              </label>
            </>
          )}
        </fieldset>
        <label className="pv-check">
          <input type="checkbox" checked={conf} onChange={(e) => setConf(e.target.checked)} /> Colour by confidence
        </label>
        <div className="pv-zoom" role="group" aria-label="Zoom">
          <button
            type="button"
            aria-label="Zoom out"
            disabled={deep ? !dz || dz.zoom <= dz.min * 1.001 : zoom <= MIN_ZOOM}
            onClick={() => (deep ? deepRef.current?.zoomBy(1 / DEEP_STEP) : setZoom((z) => clampZoom(z - ZOOM_STEP)))}
          >
            −
          </button>
          <output aria-live="polite">{percent}%</output>
          <button
            type="button"
            aria-label="Zoom in"
            disabled={deep ? !dz || dz.zoom >= dz.max / 1.001 : zoom >= MAX_ZOOM}
            onClick={() => (deep ? deepRef.current?.zoomBy(DEEP_STEP) : setZoom((z) => clampZoom(z + ZOOM_STEP)))}
          >
            +
          </button>
          <button
            type="button"
            disabled={deep ? !dz : zoom === 1}
            onClick={() => (deep ? deepRef.current?.reset() : setZoom(1))}
          >
            Reset
          </button>
        </div>
      </div>
      {conf && (
        <p className="pv-legend">
          Words are coloured from red (the engine was unsure) to green (the engine was sure). Words with no confidence
          keep their colour.
        </p>
      )}
      <p className="pv-hint">
        {words.length.toLocaleString("en-US")} {wordLevel ? "words" : "lines"}
        {readBy(layout)}.{" "}
        {markable ? (
          <>
            Tab to the page, move between words with the arrow keys, and press Enter on a word to mark it right or
            wrong.
            {marked > 0 && ` You have marked ${marked} on this page.`}
          </>
        ) : wordLevel ? (
          <>
            Tab to the page and move between words with the arrow keys. Only text from our own files can be marked right
            or wrong.
          </>
        ) : (
          <>This page's OCR has line-level boxes only, so words can't be marked right or wrong.</>
        )}
        {viewer && site && (
          <>
            {" "}
            <a href={viewer} {...ext}>
              Open at {site.host || site.name}
            </a>
            .
          </>
        )}
      </p>
      {sendFailed && (
        <p className="pv-notice" role="status">
          Your last mark is saved in this browser, but it could not be sent. Marks are not sent again on their own.
        </p>
      )}
      {shown === "scan" && <p className="visually-hidden">{transcript}</p>}
      {deep ? (
        <DeepZoom
          ref={deepRef}
          iiifBase={iiif}
          width={layout.width}
          height={layout.height}
          className={`pv-deep pv--${shown}${conf ? " pv--conf" : ""}`}
          onZoom={setDeepState}
          onFail={failDeep}
          onLayer={layerMounted}
          onWordClick={openAt}
        >
          {wordLayer}
        </DeepZoom>
      ) : (
        <div className="pv-scroll" tabIndex={0} role="region" aria-label="Page">
          <div className={`pv-sizer pv--${shown}${conf ? " pv--conf" : ""}`} style={sizerStyle(layout, zoom)}>
            <div
              className="pv-layer"
              style={{ width: `${100 / zoom}%`, height: `${100 / zoom}%`, transform: `scale(${zoom})` }}
            >
              {hasScan && shown !== "text" && (
                // Decorative: the words are the text alternative.
                <img className="pv-scan" src={scan} alt="" decoding="async" onError={() => setScanFailed(true)} />
              )}
              {wordLayer}
            </div>
          </div>
        </div>
      )}
      {popover && (
        <Popover
          word={words[popover.index]!}
          x={popover.x}
          y={popover.y}
          previous={marks[words[popover.index]!.id ?? ""]}
          onChoose={choose}
          onClose={closePopover}
        />
      )}
    </>
  );
}

/** Whose reading the text is, to follow "N words" (#1907). An engine is named only for our own. */
function readBy(layout: PageLayout): string {
  if (layout.source === "loc") return " from the Library of Congress's OCR of the scan";
  if (layout.source === "merged") {
    return " from the Library of Congress's OCR of the scan, with some lines read again by US News Map";
  }
  return layout.engine ? ` read by ${layout.engine}` : "";
}

function sizerStyle(layout: PageLayout, zoom: number): CSSProperties {
  return { width: `${zoom * 100}%`, aspectRatio: `${layout.width} / ${layout.height}` };
}

/** Rendered once per page: toggles, zoom and focus never re-render the words. */
const Words = memo(function Words({ words }: { words: PlacedWord[] }) {
  return (
    <>
      {words.map((w) => {
        const hue = confidenceHue(w.conf);
        const style = {
          left: `${w.left.toFixed(3)}%`,
          top: `${w.top.toFixed(3)}%`,
          height: `${w.height.toFixed(3)}%`,
          fontSize: `${w.fontCqw.toFixed(3)}cqw`,
          transform: `scaleX(${w.scaleX.toFixed(3)})`,
          ...(hue === null ? {} : { "--pv-h": hue }),
        } as CSSProperties;
        return (
          <button key={w.index} type="button" className="pv-word" data-i={w.index} tabIndex={-1} style={style}>
            {w.text}
          </button>
        );
      })}
    </>
  );
});

function Popover({
  word,
  x,
  y,
  previous,
  onChoose,
  onClose,
}: {
  word: PlacedWord;
  x: number;
  y: number;
  previous: WordVerdict | undefined;
  onChoose: (v: WordVerdict) => void;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.querySelector("button")?.focus();
  }, [word.index]);
  useEffect(() => {
    const away = (e: PointerEvent) => {
      if (!ref.current?.contains(e.target as Node) && !(e.target as HTMLElement).closest?.(".pv-word")) onClose();
    };
    document.addEventListener("pointerdown", away);
    return () => document.removeEventListener("pointerdown", away);
  });
  const left = Math.max(8, Math.min(x, window.innerWidth - 232));
  const top = Math.max(8, Math.min(y + 6, window.innerHeight - 140));
  return (
    <div
      ref={ref}
      className="pv-popover"
      role="dialog"
      aria-label={`Mark the word ${word.text}`}
      style={{ left, top }}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.stopPropagation();
          onClose();
        }
      }}
    >
      <p>
        Is “<strong>{word.text}</strong>” read correctly?
      </p>
      <div className="pv-popover__actions">
        <button type="button" aria-pressed={previous === "right"} onClick={() => onChoose("right")}>
          Right
        </button>
        <button type="button" aria-pressed={previous === "wrong"} onClick={() => onChoose("wrong")}>
          Wrong
        </button>
        <button type="button" className="link-button" onClick={onClose}>
          Close
        </button>
      </div>
    </div>
  );
}
