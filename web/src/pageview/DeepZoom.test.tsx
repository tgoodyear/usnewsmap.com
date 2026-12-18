import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

// OpenSeadragon draws on a canvas and measures the layout, neither of which jsdom has, so the
// viewer is replaced by one that records what DeepZoom asks of it and lets a test raise its
// events. What this checks is DeepZoom's own part: how it sets the viewer up, what it reports,
// when it gives up, and what it does with clicks and keys. Drawing and panning are left to the
// browser tests.
const fake = vi.hoisted(() => {
  type Handler = (e?: never) => void;
  class FakeViewer {
    static all: FakeViewer[] = [];
    static throwOnCreate = false;
    static openAtOnce = false;
    options: Record<string, unknown>;
    handlers = new Map<string, Handler[]>();
    canvas = document.createElement("div");
    container = document.createElement("div");
    destroyed = false;
    fitBounds = vi.fn();
    zoomBy = vi.fn();
    applyConstraints = vi.fn();
    panBy = vi.fn();
    zoom = 2;
    size = { x: 800, y: 600 };
    constructor(options: Record<string, unknown>) {
      if (FakeViewer.throwOnCreate) throw new Error("no canvas");
      this.options = options;
      FakeViewer.all.push(this);
    }
    viewport = {
      pixelFromPoint: (p: { x: number; y: number }) => ({ x: 100 + p.x * 1000, y: 50 + p.y * 1000 }),
      getZoom: () => this.zoom,
      getMinZoom: () => 0.5,
      getMaxZoom: () => 8,
      getContainerSize: () => this.size,
      fitBounds: (...a: unknown[]) => this.fitBounds(...a),
      zoomBy: (f: number) => this.zoomBy(f),
      applyConstraints: () => this.applyConstraints(),
      panBy: (...a: unknown[]) => this.panBy(...a),
      deltaPointsFromPixels: (p: { x: number; y: number }) => ({ dx: p.x, dy: p.y }),
    };
    isOpen() {
      return FakeViewer.openAtOnce;
    }
    addHandler(name: string, fn: Handler) {
      this.handlers.set(name, [...(this.handlers.get(name) ?? []), fn]);
    }
    emit(name: string, event?: unknown) {
      for (const fn of this.handlers.get(name) ?? []) fn(event as never);
    }
    destroy() {
      this.destroyed = true;
    }
  }
  class Point {
    constructor(
      public x: number,
      public y: number,
    ) {}
  }
  class Rect {
    constructor(
      public x: number,
      public y: number,
      public width: number,
      public height: number,
    ) {}
  }
  return { FakeViewer, Point, Rect };
});

vi.mock("openseadragon", () => ({
  default: { Viewer: fake.FakeViewer, Point: fake.Point, Rect: fake.Rect },
}));

import { DeepZoom, type DeepZoomHandle, type DeepZoomState } from "./DeepZoom";

type Props = Partial<{
  iiifBase: string;
  width: number;
  height: number;
  onZoom: Mock<(state: DeepZoomState) => void>;
  onFail: Mock<() => void>;
  onLayer: Mock<() => void>;
  onWordClick: Mock<(index: number) => void>;
  children: ReactNode;
  handle: { current: DeepZoomHandle | null };
}>;

function mount(p: Props = {}) {
  const spies = {
    onZoom: p.onZoom ?? vi.fn<(state: DeepZoomState) => void>(),
    onFail: p.onFail ?? vi.fn<() => void>(),
    onLayer: p.onLayer ?? vi.fn<() => void>(),
    onWordClick: p.onWordClick ?? vi.fn<(index: number) => void>(),
  };
  const view = render(
    <DeepZoom
      ref={p.handle}
      iiifBase={p.iiifBase ?? "https://iiif.example.org/image/1"}
      width={p.width ?? 2000}
      height={p.height ?? 4000}
      className="pv-deep"
      {...spies}
    >
      {p.children ?? <button data-i="4">word</button>}
    </DeepZoom>,
  );
  return { ...view, ...spies };
}

const viewer = () => fake.FakeViewer.all[fake.FakeViewer.all.length - 1]!;
async function started(p: Props = {}) {
  const m = mount(p);
  await waitFor(() => expect(fake.FakeViewer.all.length).toBe(1));
  return { ...m, v: viewer(), layer: viewer().canvas.firstElementChild as HTMLElement };
}

describe("DeepZoom (#2088)", () => {
  beforeEach(() => {
    fake.FakeViewer.all = [];
    fake.FakeViewer.throwOnCreate = false;
    fake.FakeViewer.openAtOnce = false;
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete (window as { matchMedia?: unknown }).matchMedia;
  });

  describe("setting up the viewer", () => {
    it("labels the region and hands the viewer a tile description built from the layout", async () => {
      const { v } = await started();
      expect(screen.getByRole("region", { name: "Page" })).toBeTruthy();
      expect(v.options.drawer).toBe("canvas");
      expect(v.options.showNavigationControl).toBe(false);
      const source = v.options.tileSources as { "@id": string; width: number; height: number };
      expect([source["@id"], source.width, source.height]).toEqual(["https://iiif.example.org/image/1", 2000, 4000]);
      // A click on the scan must not zoom it: a click opens a word's dialog instead.
      expect(v.options.gestureSettingsMouse).toEqual({ clickToZoom: false, dblClickToZoom: false });
      expect(v.options.gestureSettingsTouch).toEqual({ clickToZoom: false, dblClickToZoom: false });
    });

    it("animates unless the reader prefers reduced motion", async () => {
      const { v } = await started();
      expect(v.options.animationTime).toBe(0.5);
      cleanup();
      fake.FakeViewer.all = [];
      window.matchMedia = vi.fn().mockReturnValue({ matches: true }) as unknown as typeof window.matchMedia;
      const still = await started();
      expect(still.v.options.animationTime).toBe(0);
    });

    it("draws the children in a layer of the page's shape inside the viewer's canvas, and says so", async () => {
      const { layer, onLayer } = await started({ width: 2000, height: 3000 });
      expect(layer.style.width).toBe("1000px");
      expect(layer.style.height).toBe("1500px");
      expect(layer.querySelector("[data-i='4']")).toBeTruthy();
      await waitFor(() => expect(onLayer).toHaveBeenCalledTimes(1));
    });

    it("keeps the layer hidden until the viewer has opened, then places it over the scan", async () => {
      const { v, layer, onZoom } = await started();
      expect(layer.style.visibility).toBe("hidden");
      act(() => v.emit("open"));
      expect(layer.style.visibility).toBe("");
      // The scan's top left is at (100, 50) and it is drawn 1000 pixels wide: a scale of 1.
      expect(layer.style.transform).toBe("translate(100px, 50px) scale(1)");
      expect(onZoom).toHaveBeenLastCalledWith({ zoom: 2, min: 0.5, max: 8 });
    });

    it("places the layer at once when the viewer is already open", async () => {
      fake.FakeViewer.openAtOnce = true;
      const { layer, onZoom } = await started();
      expect(layer.style.visibility).toBe("");
      expect(onZoom).toHaveBeenCalled();
    });

    it("moves the layer and reports the zoom as the viewer moves", async () => {
      const { v, layer, onZoom } = await started();
      v.zoom = 3;
      act(() => v.emit("update-viewport"));
      act(() => v.emit("zoom"));
      expect(layer.style.transform).toContain("translate(100px, 50px)");
      expect(onZoom).toHaveBeenLastCalledWith({ zoom: 3, min: 0.5, max: 8 });
      v.zoom = 4;
      act(() => v.emit("resize"));
      expect(onZoom).toHaveBeenLastCalledWith({ zoom: 4, min: 0.5, max: 8 });
    });

    it("starts again for a different scan and drops the old viewer", async () => {
      const { rerender, onZoom, onFail, onLayer, onWordClick } = await started();
      const first = viewer();
      rerender(
        <DeepZoom
          iiifBase="https://iiif.example.org/image/2"
          width={2000}
          height={4000}
          className="pv-deep"
          onZoom={onZoom}
          onFail={onFail}
          onLayer={onLayer}
          onWordClick={onWordClick}
        >
          <span />
        </DeepZoom>,
      );
      await waitFor(() => expect(fake.FakeViewer.all.length).toBe(2));
      expect(first.destroyed).toBe(true);
      expect((viewer().options.tileSources as { "@id": string })["@id"]).toBe("https://iiif.example.org/image/2");
    });
  });

  describe("the handle", () => {
    it("zooms by a factor within the viewer's limits and fits the page width on reset", async () => {
      const handle: { current: DeepZoomHandle | null } = { current: null };
      const { v } = await started({ handle, width: 2000, height: 4000 });
      handle.current!.zoomBy(1.5);
      expect(v.zoomBy).toHaveBeenCalledWith(1.5);
      expect(v.applyConstraints).toHaveBeenCalled();

      handle.current!.reset();
      // A viewer 800 by 600 and a page twice as tall as wide: the top of the page, as high as fits.
      const [rect, immediately] = v.fitBounds.mock.calls.at(-1)!;
      expect(rect).toMatchObject({ x: 0, y: 0, width: 1, height: 0.75 });
      expect(immediately).toBe(false);
    });

    it("fits a short page whole when the viewer is taller than the page", async () => {
      const { v } = await started({ width: 2000, height: 1000 });
      act(() => v.emit("open"));
      const [rect, immediately] = v.fitBounds.mock.calls.at(-1)!;
      expect(rect).toMatchObject({ width: 1, height: 0.5 });
      expect(immediately).toBe(true);
    });

    it("does nothing before the viewer exists", () => {
      const handle: { current: DeepZoomHandle | null } = { current: null };
      mount({ handle });
      expect(() => {
        handle.current!.zoomBy(2);
        handle.current!.reset();
        handle.current!.reveal(document.createElement("div"));
      }).not.toThrow();
    });

    describe("reveal", () => {
      async function revealing(word: { left: number; top: number; right: number; bottom: number }) {
        const handle: { current: DeepZoomHandle | null } = { current: null };
        const m = await started({ handle });
        // The layer is 1000 wide at the page's top left; the viewer shows 800 by 600 of it.
        m.layer.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 2000 }) as DOMRect;
        const el = m.layer.querySelector("[data-i]") as HTMLElement;
        el.getBoundingClientRect = () => ({ ...word, width: word.right - word.left }) as DOMRect;
        return { ...m, handle, el };
      }

      it("pans just far enough to bring a word in from the right with a margin", async () => {
        const { v, handle, el } = await revealing({ left: 1500, top: 100, right: 1550, bottom: 130 });
        handle.current!.reveal(el);
        // The fake maps a point to 100 + 1000 x, 50 + 1000 y: the word's right edge is at 1650.
        // The view ends at 800 and the margin is 24: 1650 - 776.
        expect(v.panBy).toHaveBeenCalledTimes(1);
        const [delta] = v.panBy.mock.calls[0]!;
        expect(delta).toEqual({ dx: 874, dy: 0 });
      });

      it("does not move when the word is already in view", async () => {
        const { v, handle, el } = await revealing({ left: 100, top: 100, right: 150, bottom: 130 });
        // At 100 + 100 = 200 in a view from 0 to 800 and 150 to 650: inside on both axes.
        handle.current!.reveal(el);
        expect(v.panBy).not.toHaveBeenCalled();
      });

      it("does not move when the layer has no width yet", async () => {
        const { v, handle, el, layer } = await revealing({ left: 1500, top: 100, right: 1550, bottom: 130 });
        layer.getBoundingClientRect = () => ({ left: 0, top: 0, width: 0, height: 0 }) as DOMRect;
        handle.current!.reveal(el);
        expect(v.panBy).not.toHaveBeenCalled();
      });
    });
  });

  describe("when the viewer fails", () => {
    it("fails when the viewer reports it could not open", async () => {
      const { v, onFail } = await started();
      act(() => v.emit("open-failed"));
      expect(onFail).toHaveBeenCalledTimes(1);
    });

    it("fails when the viewer cannot be set up", async () => {
      fake.FakeViewer.throwOnCreate = true;
      const { onFail } = mount();
      await waitFor(() => expect(onFail).toHaveBeenCalledTimes(1));
    });

    it("fails when a tile fails before any tile has loaded, but not afterwards", async () => {
      const { v, onFail } = await started();
      act(() => v.emit("tile-load-failed"));
      expect(onFail).toHaveBeenCalledTimes(1);

      cleanup();
      fake.FakeViewer.all = [];
      const again = await started();
      act(() => again.v.emit("tile-loaded"));
      act(() => again.v.emit("tile-load-failed"));
      expect(again.onFail).not.toHaveBeenCalled();
    });

    it("gives up when no tile has shown after ten seconds", async () => {
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      const { onFail } = mount();
      await vi.advanceTimersByTimeAsync(9_999);
      expect(onFail).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1);
      expect(onFail).toHaveBeenCalledTimes(1);
    });

    it("does not give up once a tile has shown", async () => {
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      const { onFail } = mount();
      await vi.advanceTimersByTimeAsync(10);
      act(() => viewer().emit("tile-loaded"));
      await vi.advanceTimersByTimeAsync(20_000);
      expect(onFail).not.toHaveBeenCalled();
    });

    it("stays quiet after it is unmounted", async () => {
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      const { onFail, unmount } = mount();
      await vi.advanceTimersByTimeAsync(10);
      const v = viewer();
      unmount();
      expect(v.destroyed).toBe(true);
      v.emit("open-failed");
      await vi.advanceTimersByTimeAsync(20_000);
      expect(onFail).not.toHaveBeenCalled();
    });
  });

  describe("clicks and keys on the word layer", () => {
    it("opens the word under a click that was not a drag", async () => {
      const { v, onWordClick, layer } = await started();
      const word = layer.querySelector("[data-i]")!;
      act(() => v.emit("canvas-click", { quick: true, originalTarget: word, originalEvent: {} }));
      expect(onWordClick).toHaveBeenCalledWith(4);
    });

    it("finds the word by position when the viewer names another target", async () => {
      const { v, onWordClick, layer } = await started();
      const word = layer.querySelector("[data-i]")!;
      document.elementFromPoint = vi.fn().mockReturnValue(word);
      act(() =>
        v.emit("canvas-click", {
          quick: true,
          originalTarget: document.body,
          originalEvent: { clientX: 5, clientY: 6 },
        }),
      );
      expect(document.elementFromPoint).toHaveBeenCalledWith(5, 6);
      expect(onWordClick).toHaveBeenCalledWith(4);
    });

    it("ignores a drag and a click on something that is not a word of the layer", async () => {
      const { v, onWordClick, layer } = await started();
      const word = layer.querySelector("[data-i]")!;
      act(() => v.emit("canvas-click", { quick: false, originalTarget: word, originalEvent: {} }));
      const stray = document.createElement("button");
      stray.dataset.i = "9";
      document.body.append(stray);
      act(() => v.emit("canvas-click", { quick: true, originalTarget: stray, originalEvent: {} }));
      stray.remove();
      expect(onWordClick).not.toHaveBeenCalled();
    });

    it("keeps keys pressed on a word away from the viewer's own pan and zoom keys", async () => {
      const { v, layer } = await started();
      const word = layer.querySelector("[data-i]")!;
      const onWord = { originalEvent: { target: word }, preventDefaultAction: false };
      act(() => v.emit("canvas-key", onWord));
      expect(onWord.preventDefaultAction).toBe(true);

      const elsewhere = { originalEvent: { target: document.body }, preventDefaultAction: false };
      act(() => v.emit("canvas-key", elsewhere));
      expect(elsewhere.preventDefaultAction).toBe(false);
    });
  });
});
