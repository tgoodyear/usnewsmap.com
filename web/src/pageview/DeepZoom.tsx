import { useEffect, useImperativeHandle, useRef, useState, type ReactNode, type Ref } from "react";
import { createPortal } from "react-dom";
import type OpenSeadragon from "openseadragon";
import { iiifTileSource, PAGE_BASE, pageTransform, revealDelta, visibleView } from "./deepzoomGeometry";

export type DeepZoomHandle = {
  /** Multiplies the zoom by `factor`, within the viewer's limits. */
  zoomBy(factor: number): void;
  /** Back to the page at the width of the viewer, from its top. */
  reset(): void;
  /** Pans so that a word of the layer is in view. */
  reveal(el: HTMLElement): void;
};

/** `zoom` is 1 when the page is as wide as the viewer; `min` shows the whole page. */
export type DeepZoomState = { zoom: number; min: number; max: number };

type Props = {
  ref?: Ref<DeepZoomHandle>;
  iiifBase: string;
  width: number;
  height: number;
  className: string;
  onZoom: (state: DeepZoomState) => void;
  /** The viewer could not be loaded or could not show the scan: the caller falls back. */
  onFail: () => void;
  /** The word layer has been mounted in the viewer. */
  onLayer: () => void;
  /** A click or tap (not a drag) on the element of the layer marked `data-i`. */
  onWordClick: (index: number) => void;
  /** The word layer, drawn over the scan and moved with it. */
  children: ReactNode;
};

/** A scan that shows no tile for this long is treated as failed. */
const FIRST_TILE_MS = 10_000;

/**
 * The scan as a tiled deep-zoom image with the word layer on top (#2088). OpenSeadragon is
 * loaded only when this mounts, so pages shown as text never fetch it.
 */
export function DeepZoom({
  ref,
  iiifBase,
  width,
  height,
  className,
  onZoom,
  onFail,
  onLayer,
  onWordClick,
  children,
}: Props) {
  const hostRef = useRef<HTMLDivElement>(null);
  const osdRef = useRef<HTMLDivElement>(null);
  const [page, setPage] = useState<HTMLDivElement | null>(null);
  const handle = useRef<DeepZoomHandle | null>(null);
  const latest = useRef({ onZoom, onFail, onWordClick });
  useEffect(() => {
    latest.current = { onZoom, onFail, onWordClick };
  });

  useEffect(() => {
    if (page) onLayer();
  }, [page, onLayer]);

  useImperativeHandle(
    ref,
    () => ({
      zoomBy: (factor) => handle.current?.zoomBy(factor),
      reset: () => handle.current?.reset(),
      reveal: (el) => handle.current?.reveal(el),
    }),
    [],
  );

  useEffect(() => {
    const host = hostRef.current;
    const mount = osdRef.current;
    if (!host || !mount) return;
    let dead = false;
    let viewer: OpenSeadragon.Viewer | null = null;
    const fail = () => {
      if (!dead) latest.current.onFail();
    };
    // Focusing a word outside the view makes the browser scroll the viewer's clipped boxes,
    // which would shift the scan and the words apart: undo it; `reveal` pans instead.
    const unscroll = (e: Event) => {
      const t = e.target;
      if (t instanceof HTMLElement && (t.scrollTop || t.scrollLeft)) {
        t.scrollTop = 0;
        t.scrollLeft = 0;
      }
    };
    host.addEventListener("scroll", unscroll, true);

    // One deadline from here to the first tile: it also covers a request for the viewer's
    // code that never ends.
    let loaded = false;
    const timer = setTimeout(() => {
      if (!loaded) fail();
    }, FIRST_TILE_MS);

    const start = (mod: unknown) => {
      if (dead) return;
      const OSD = ((mod as { default?: typeof OpenSeadragon }).default ?? mod) as typeof OpenSeadragon;
      const still = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
      const noClickZoom = { clickToZoom: false, dblClickToZoom: false };
      const v = new OSD.Viewer({
        element: mount,
        tileSources: iiifTileSource(iiifBase, width, height) as unknown as OpenSeadragon.TileSourceOptions,
        // Tiles are drawn as plain images: no cross-origin read of their pixels is needed.
        drawer: "canvas",
        showNavigationControl: false,
        gestureSettingsMouse: noClickZoom,
        gestureSettingsTouch: noClickZoom,
        gestureSettingsPen: noClickZoom,
        gestureSettingsUnknown: noClickZoom,
        minZoomImageRatio: 1,
        maxZoomPixelRatio: 2,
        visibilityRatio: 0.5,
        animationTime: still ? 0 : 0.5,
      });
      viewer = v;

      const layer = document.createElement("div");
      layer.className = "pv-layer pv-deep__page";
      layer.style.width = `${PAGE_BASE}px`;
      layer.style.height = `${((PAGE_BASE * height) / width).toFixed(2)}px`;
      layer.style.visibility = "hidden";
      v.canvas.appendChild(layer);
      setPage(layer);

      const place = () => {
        const a = v.viewport.pixelFromPoint(new OSD.Point(0, 0), true);
        const b = v.viewport.pixelFromPoint(new OSD.Point(1, 0), true);
        layer.style.transform = pageTransform(a.x, a.y, b.x - a.x);
        layer.style.visibility = "";
      };
      const report = () =>
        latest.current.onZoom({
          zoom: v.viewport.getZoom(false),
          min: v.viewport.getMinZoom(),
          max: v.viewport.getMaxZoom(),
        });
      const fitWidth = (immediately: boolean) => {
        const size = v.viewport.getContainerSize();
        const shown = Math.min(size.y / size.x, height / width);
        v.viewport.fitBounds(new OSD.Rect(0, 0, 1, shown), immediately);
      };

      const opened = () => {
        fitWidth(true);
        place();
        report();
      };
      v.addHandler("open", opened);
      if (v.isOpen()) opened();
      v.addHandler("update-viewport", place);
      v.addHandler("zoom", report);
      v.addHandler("resize", report);
      v.addHandler("open-failed", fail);
      v.addHandler("tile-loaded", () => {
        loaded = true;
        clearTimeout(timer);
      });
      v.addHandler("tile-load-failed", () => {
        if (!loaded) fail();
      });

      // A press and release in one place is a click on the word under it; a drag pans.
      v.addHandler("canvas-click", (e) => {
        if (!e.quick) return;
        const at = e.originalEvent as MouseEvent;
        const under =
          (e.originalTarget as Element | null)?.closest?.("[data-i]") ??
          document.elementFromPoint(at.clientX, at.clientY)?.closest("[data-i]");
        if (under instanceof HTMLElement && layer.contains(under)) latest.current.onWordClick(Number(under.dataset.i));
      });
      // Keys pressed on a word belong to the word layer, not to the viewer's own pan and zoom keys.
      v.addHandler("canvas-key", (e) => {
        const target = (e.originalEvent as KeyboardEvent).target;
        if (target instanceof Node && layer.contains(target)) e.preventDefaultAction = true;
      });

      handle.current = {
        zoomBy: (factor) => {
          v.viewport.zoomBy(factor);
          v.viewport.applyConstraints();
        },
        reset: () => fitWidth(false),
        reveal: (el) => {
          for (let n = el.parentElement; n && n !== host.parentElement; n = n.parentElement) {
            n.scrollTop = 0;
            n.scrollLeft = 0;
          }
          // Where the word will be once the viewer has finished moving, not where it is drawn
          // now: a second key can arrive before the last pan has been drawn.
          const box = el.getBoundingClientRect();
          const on = layer.getBoundingClientRect();
          if (!on.width) return;
          const at = (x: number, y: number) =>
            v.viewport.pixelFromPoint(new OSD.Point((x - on.left) / on.width, (y - on.top) / on.width), false);
          const a = at(box.left, box.top);
          const b = at(box.right, box.bottom);
          const size = v.viewport.getContainerSize();
          const { dx, dy } = revealDelta(
            { left: a.x, top: a.y, right: b.x, bottom: b.y },
            // The viewer can extend past the browser's viewport: reveal into what is on screen.
            visibleView(v.container.getBoundingClientRect(), size, window.innerWidth, window.innerHeight),
          );
          if (dx || dy) v.viewport.panBy(v.viewport.deltaPointsFromPixels(new OSD.Point(dx, dy), false), false);
        },
      };
    };
    // `fail` is also called when the viewer throws while it is being set up.
    import("openseadragon").then(start).catch(fail);

    return () => {
      dead = true;
      clearTimeout(timer);
      host.removeEventListener("scroll", unscroll, true);
      handle.current = null;
      setPage(null);
      viewer?.destroy();
    };
  }, [iiifBase, width, height]);

  return (
    <div ref={hostRef} className={className} role="region" aria-label="Page">
      <div ref={osdRef} className="pv-deep__osd" />
      {page && createPortal(children, page)}
    </div>
  );
}
