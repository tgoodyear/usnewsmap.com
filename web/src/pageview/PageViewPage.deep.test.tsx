import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode, Ref } from "react";
import { useImperativeHandle, useEffect } from "react";
import type { PageLayout } from "../api/types";
import type { DeepZoomHandle, DeepZoomState } from "./DeepZoom";

// The tiled viewer is replaced by a stand-in that gives the test the viewer's side of the
// conversation: the zoom it reports, a failure, and a click on a word. What is checked here is
// how the page view behaves when it has a viewer (DeepZoom.test.tsx covers the viewer's own part).
const stand = vi.hoisted(() => ({
  handle: { zoomBy: vi.fn(), reset: vi.fn(), reveal: vi.fn() },
  last: null as null | {
    onZoom: (s: DeepZoomState) => void;
    onFail: () => void;
    onWordClick: (i: number) => void;
  },
}));

vi.mock("./DeepZoom", () => ({
  DeepZoom: (p: {
    ref?: Ref<DeepZoomHandle>;
    children: ReactNode;
    className: string;
    onZoom: (s: DeepZoomState) => void;
    onFail: () => void;
    onLayer: () => void;
    onWordClick: (i: number) => void;
  }) => {
    useImperativeHandle(p.ref, () => stand.handle, []);
    stand.last = p;
    // Once, as the real viewer does when its layer first mounts.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    useEffect(() => p.onLayer(), []);
    return (
      <div data-testid="deep" className={p.className}>
        {p.children}
      </div>
    );
  },
}));

const mocks = vi.hoisted(() => ({ pageLayout: vi.fn() }));
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: { pageLayout: mocks.pageLayout },
  submitWordFeedback: vi.fn().mockResolvedValue(undefined),
}));

import PageViewPage from "./PageViewPage";

const LOC_ID = "loc:sn85055101_1917-04-03_ed-1_seq-3";
const layout: PageLayout = {
  doc_id: LOC_ID,
  engine: "tesseract",
  source: "ours",
  units: "image_px",
  stamp: "s1",
  node: "n1",
  width: 1000,
  height: 2000,
  granularity: "word",
  image: { iiif_base: "https://tile.loc.gov/i/1", full: "https://tile.loc.gov/f.jpg" },
  lines: [
    {
      b: 0,
      l: 0,
      rect: [100, 100, 400, 40],
      words: [
        { i: 0, t: "Weather", rect: [100, 100, 200, 40], c: null },
        { i: 1, t: "fair", rect: [320, 100, 100, 40], c: null },
      ],
    },
  ],
};

async function show(l: PageLayout = layout) {
  mocks.pageLayout.mockResolvedValue(l);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PageViewPage docId={LOC_ID} />
    </QueryClientProvider>,
  );
  await screen.findByRole("group", { name: "Words on the page" });
}

const percent = () => screen.getByRole("group", { name: "Zoom" }).querySelector("output")!.textContent;
const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const words = () => screen.getAllByRole("button").filter((b) => b.classList.contains("pv-word"));

describe("PageViewPage over the tiled viewer (#2088)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", `/page/${LOC_ID}`);
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    Element.prototype.scrollIntoView = vi.fn();
    stand.handle.zoomBy.mockReset();
    stand.handle.reset.mockReset();
    stand.handle.reveal.mockReset();
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("uses the viewer for a scan with a tile server and puts the words inside it", async () => {
    await show();
    const deep = screen.getByTestId("deep");
    expect(deep.className).toBe("pv-deep pv--overlay");
    expect(deep.querySelectorAll(".pv-word").length).toBe(2);
    expect(document.querySelector("img.pv-scan")).toBeNull();
  });

  it("shows no viewer for the text view, nor for a scan without a tile server", async () => {
    await show();
    fireEvent.click(screen.getByRole("radio", { name: "Text" }));
    expect(screen.queryByTestId("deep")).toBeNull();
    expect(screen.getByRole("region", { name: "Page" })).toBeTruthy();
    cleanup();
    await show({ ...layout, image: { iiif_base: "", full: "https://tile.loc.gov/f.jpg" } });
    expect(screen.queryByTestId("deep")).toBeNull();
    expect(document.querySelector("img.pv-scan")).toBeTruthy();
  });

  it("falls back to the one full image when the viewer fails", async () => {
    await show();
    act(() => stand.last!.onFail());
    expect(screen.queryByTestId("deep")).toBeNull();
    expect(document.querySelector("img.pv-scan")!.getAttribute("src")).toBe("https://tile.loc.gov/f.jpg");
    expect(screen.getByRole("radio", { name: "Scan" })).toBeTruthy();
  });

  describe("zoom buttons", () => {
    it("wait for the viewer to report, then show its zoom as a percentage", async () => {
      await show();
      expect(percent()).toBe("100%");
      expect(button("Zoom in").disabled).toBe(true);
      expect(button("Zoom out").disabled).toBe(true);
      expect(button("Reset").disabled).toBe(true);
      act(() => stand.last!.onZoom({ zoom: 2.5, min: 0.5, max: 8 }));
      expect(percent()).toBe("250%");
      expect(button("Zoom in").disabled).toBe(false);
      expect(button("Zoom out").disabled).toBe(false);
      expect(button("Reset").disabled).toBe(false);
    });

    it("ask the viewer to zoom by a step, or to reset", async () => {
      await show();
      act(() => stand.last!.onZoom({ zoom: 2, min: 0.5, max: 8 }));
      fireEvent.click(button("Zoom in"));
      expect(stand.handle.zoomBy).toHaveBeenLastCalledWith(1.5);
      fireEvent.click(button("Zoom out"));
      expect(stand.handle.zoomBy).toHaveBeenLastCalledWith(1 / 1.5);
      fireEvent.click(button("Reset"));
      expect(stand.handle.reset).toHaveBeenCalledTimes(1);
    });

    it("stop at the viewer's own limits", async () => {
      await show();
      act(() => stand.last!.onZoom({ zoom: 8, min: 0.5, max: 8 }));
      expect(button("Zoom in").disabled).toBe(true);
      expect(button("Zoom out").disabled).toBe(false);
      act(() => stand.last!.onZoom({ zoom: 0.5, min: 0.5, max: 8 }));
      expect(button("Zoom out").disabled).toBe(true);
      expect(button("Zoom in").disabled).toBe(false);
    });
  });

  describe("words over the viewer", () => {
    it("leave a pointer's click to the viewer, which can tell it from a drag", async () => {
      await show();
      fireEvent.click(words()[0]!, { detail: 1 });
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("take a keyboard click, which has no detail, themselves", async () => {
      await show();
      fireEvent.click(words()[0]!, { detail: 0 });
      expect(screen.getByRole("dialog", { name: "Mark the word Weather" })).toBeTruthy();
    });

    it("open the word the viewer reports as clicked", async () => {
      await show();
      act(() => stand.last!.onWordClick(1));
      expect(screen.getByRole("dialog", { name: "Mark the word fair" })).toBeTruthy();
    });

    it("are panned into view when focused from the keyboard", async () => {
      await show();
      const second = words()[1]!;
      fireEvent.keyDown(words()[0]!, { key: "ArrowRight" });
      await waitFor(() => expect(stand.handle.reveal).toHaveBeenCalledWith(second));
      // The browser's own scrolling would move the layer inside the viewer, so the viewer pans.
      expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled();
    });
  });
});
