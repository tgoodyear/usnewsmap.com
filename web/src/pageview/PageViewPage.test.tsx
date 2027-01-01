import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
// The page loads the viewer on demand, and a page with a scan shows its words only after that.
// Loaded here, so that the first test with a scan doesn't spend its wait for the words on it.
import "openseadragon";
import type { PageLayout } from "../api/types";

const mocks = vi.hoisted(() => ({
  pageLayout: vi.fn(),
  submitWordFeedback: vi.fn(),
}));

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: { pageLayout: mocks.pageLayout },
  submitWordFeedback: mocks.submitWordFeedback,
}));
vi.mock("./browserKey", () => ({ browserKey: () => "a-key" }));

import { ApiError } from "../api/client";
import PageViewPage from "./PageViewPage";

const LOC_ID = "loc:sn85055101_1917-04-03_ed-1_seq-3";

/** Two lines: "Weather fair" and "tonight", one word below 0.5 confidence. */
function layout(over: Partial<PageLayout> = {}): PageLayout {
  return {
    doc_id: LOC_ID,
    engine: "tesseract",
    source: "ours",
    units: "image_px",
    stamp: "s1",
    node: "n1",
    width: 1000,
    height: 2000,
    granularity: "word",
    image: null,
    lines: [
      {
        b: 0,
        l: 0,
        rect: [100, 100, 400, 40],
        words: [
          { i: 0, t: "Weather", rect: [100, 100, 200, 40], c: 0.2 },
          { i: 1, t: "fair", rect: [320, 100, 100, 40], c: null },
        ],
      },
      { b: 0, l: 1, rect: [100, 200, 300, 40], words: [{ i: 0, t: "tonight", rect: [100, 200, 300, 40], c: 0.99 }] },
    ],
    ...over,
  };
}

function show(docId = LOC_ID) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <PageViewPage docId={docId} />
    </QueryClientProvider>,
  );
}

const words = () => screen.getAllByRole("button").filter((b) => b.classList.contains("pv-word"));

async function loaded(l: PageLayout = layout(), docId = LOC_ID) {
  mocks.pageLayout.mockResolvedValue(l);
  const view = show(docId);
  await screen.findByRole("group", { name: "Words on the page" });
  return view;
}

function problem(status: number, detail: string) {
  return new ApiError({ type: "about:blank", title: "Problem", status, detail });
}

describe("PageViewPage (#2026)", () => {
  let scrolled: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", `/page/${LOC_ID}`);
    mocks.pageLayout.mockReset();
    mocks.submitWordFeedback.mockReset();
    mocks.submitWordFeedback.mockResolvedValue(undefined);
    // jsdom has neither a canvas context (the words are then measured roughly) nor scrollIntoView.
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled as unknown as typeof Element.prototype.scrollIntoView;
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  describe("the page and its state", () => {
    it("says it is loading, then names the page from its id", async () => {
      mocks.pageLayout.mockReturnValue(new Promise(() => {}));
      show();
      expect(screen.getByRole("status").textContent).toContain("Loading the page");
      expect(screen.getByRole("heading", { level: 1 }).textContent).toMatch(/^Page 3, .*1917/);
      expect(screen.getByText(/LCCN sn85055101 · edition 1/)).toBeTruthy();
      expect(document.title).toMatch(/^Page 3, .*1917 · US News Map$/);
    });

    it("links to the Library of Congress for a bare id too", async () => {
      await loaded(layout({ doc_id: "sn85055101_1917-04-03_ed-1_seq-3" }), "sn85055101_1917-04-03_ed-1_seq-3");
      const link = screen.getByRole("link", { name: "View page at the Library of Congress" });
      expect(link.getAttribute("href")).toBe("https://www.loc.gov/resource/sn85055101/1917-04-03/ed-1/?sp=3");
      expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    });

    it("uses the archive named by a ?viewer= link and ignores one on an unknown host", async () => {
      window.history.replaceState(
        null,
        "",
        `/page/x?viewer=${encodeURIComponent("https://panewsarchive.psu.edu/p/1")}`,
      );
      await loaded();
      expect(screen.getByRole("link", { name: "View page at Penn State" }).getAttribute("href")).toBe(
        "https://panewsarchive.psu.edu/p/1",
      );
      cleanup();

      window.history.replaceState(null, "", `/page/x?viewer=${encodeURIComponent("https://evil.example/p")}`);
      await loaded();
      expect(screen.getByRole("link", { name: "View page at the Library of Congress" })).toBeTruthy();
      expect(document.querySelector('a[href*="evil.example"]')).toBeNull();
    });

    it("drops the guessed Library of Congress link when the scan is another archive's", async () => {
      await loaded(
        layout({ image: { iiif_base: "https://iiif.example.org/i/1", full: "https://iiif.example.org/f" } }),
      );
      expect(screen.queryByRole("link", { name: /View page at/ })).toBeNull();
    });

    it("keeps the guessed link when the scan is at loc.gov", async () => {
      await loaded(layout({ image: { iiif_base: "https://tile.loc.gov/i/1", full: "https://tile.loc.gov/f" } }));
      expect(screen.getByRole("link", { name: /View page at the Library of Congress/ })).toBeTruthy();
    });

    it("offers the archive link when a page has no stored layout", async () => {
      mocks.pageLayout.mockRejectedValue(problem(404, "none"));
      show();
      const section = await screen.findByRole("region", { name: "No layout for this page yet" });
      expect(within(section).getByRole("link", { name: "the Library of Congress" })).toBeTruthy();
    });

    it("draws the Library of Congress's layout, says whose it is, and takes no marks (#1907)", async () => {
      window.localStorage.setItem(
        "usnm:word-marks:v1",
        JSON.stringify({ [LOC_ID]: { "null:0:0:0": "wrong", "s1:0:0:0": "right" } }),
      );
      await loaded(
        layout({ source: "loc", engine: null, stamp: null, node: null, pack: "a.pack", units: "alto_inch1200" }),
      );
      expect(words().map((w) => w.textContent)).toEqual(["Weather", "fair", "tonight"]);
      const hint = document.querySelector(".pv-hint")!.textContent!;
      expect(hint).toContain("3 words from the Library of Congress's OCR of the scan. Tab to the page");
      expect(hint).toContain("Only text from our own files can be marked");
      expect(hint).not.toContain("You have marked");
      fireEvent.click(words()[0]!);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.querySelector("[data-verdict]")).toBeNull();
      expect(mocks.submitWordFeedback).not.toHaveBeenCalled();
      expect(screen.queryByRole("radio", { name: "Scan" })).toBeNull();
      expect(screen.getByRole("link", { name: "View page at the Library of Congress" })).toBeTruthy();
    });

    it("says a merged page is the Library of Congress's with lines read again, and takes marks", async () => {
      await loaded(layout({ source: "merged" }));
      const hint = document.querySelector(".pv-hint")!.textContent!;
      expect(hint).toContain("OCR of the scan, with some lines read again by US News Map.");
      expect(hint).not.toContain("read by tesseract");
      fireEvent.click(words()[0]!);
      expect(screen.getByRole("dialog", { name: "Mark the word Weather" })).toBeTruthy();
    });

    it("points to the search when a missing page has no archive link", async () => {
      mocks.pageLayout.mockRejectedValue(problem(404, "none"));
      show("psu:abc");
      const section = await screen.findByRole("region", { name: "No layout for this page yet" });
      expect(within(section).getByRole("link", { name: "Search the newspapers" }).getAttribute("href")).toBe("/");
      expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Newspaper page");
      expect(screen.queryByText(/LCCN/)).toBeNull();
    });

    it("reports another failure with its message and retries on request", async () => {
      mocks.pageLayout.mockRejectedValueOnce(problem(500, "the store is down"));
      show();
      const alert = await screen.findByRole("alert");
      expect(alert.textContent).toContain("The page could not be loaded. the store is down");
      mocks.pageLayout.mockResolvedValue(layout());
      fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
      await screen.findByRole("group", { name: "Words on the page" });
      expect(mocks.pageLayout).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole("alert")).toBeNull();
    });
  });

  describe("view modes", () => {
    const scanned = () =>
      layout({ image: { iiif_base: "", full: "https://scan.example.org/full.jpg" } as PageLayout["image"] });

    it("offers only the text view when the page has no scan", async () => {
      await loaded();
      expect((screen.getByRole("radio", { name: "Text" }) as HTMLInputElement).checked).toBe(true);
      expect(screen.queryByRole("radio", { name: "Scan" })).toBeNull();
      expect(document.querySelector("img.pv-scan")).toBeNull();
    });

    it("starts with the text over the scan, keeps the scan decorative and can switch views", async () => {
      await loaded(scanned());
      expect((screen.getByRole("radio", { name: "Text over scan" }) as HTMLInputElement).checked).toBe(true);
      const img = document.querySelector("img.pv-scan")!;
      expect(img.getAttribute("alt")).toBe("");
      expect(img.getAttribute("src")).toBe("https://scan.example.org/full.jpg");

      fireEvent.click(screen.getByRole("radio", { name: "Scan" }));
      // The words stay readable to a screen reader as plain text.
      const transcript = document.querySelector(".visually-hidden:not(legend)")!;
      expect(transcript.textContent).toBe("Weather fair\ntonight");

      fireEvent.click(screen.getByRole("radio", { name: "Text" }));
      expect(document.querySelector("img.pv-scan")).toBeNull();
    });

    it("falls back to text alone when the scan image fails", async () => {
      await loaded(scanned());
      fireEvent.error(document.querySelector("img.pv-scan")!);
      expect((screen.getByRole("radio", { name: "Text" }) as HTMLInputElement).checked).toBe(true);
      expect(screen.queryByRole("radio", { name: "Scan" })).toBeNull();
      expect(document.querySelector("img.pv-scan")).toBeNull();
    });

    it("shows a legend only while colouring by confidence, and colours low-confidence words", async () => {
      await loaded();
      expect(screen.queryByText(/coloured from red/)).toBeNull();
      expect(words()[0]!.style.getPropertyValue("--pv-h")).toBe("24");
      expect(words()[1]!.style.getPropertyValue("--pv-h")).toBe("");
      fireEvent.click(screen.getByRole("checkbox", { name: "Colour by confidence" }));
      expect(screen.getByText(/coloured from red/)).toBeTruthy();
      expect(document.querySelector(".pv-sizer")!.classList.contains("pv--conf")).toBe(true);
    });
  });

  describe("zoom", () => {
    it("steps the zoom, enables Reset only when zoomed, and stops at the limits", async () => {
      await loaded();
      const out = screen.getByRole("button", { name: "Zoom out" });
      const inn = screen.getByRole("button", { name: "Zoom in" });
      const reset = screen.getByRole("button", { name: "Reset" });
      expect(screen.getByRole("group", { name: "Zoom" }).querySelector("output")!.textContent).toBe("100%");
      expect((out as HTMLButtonElement).disabled).toBe(true);
      expect((reset as HTMLButtonElement).disabled).toBe(true);

      fireEvent.click(inn);
      expect(screen.getByRole("group", { name: "Zoom" }).querySelector("output")!.textContent).toBe("150%");
      expect((out as HTMLButtonElement).disabled).toBe(false);
      expect((reset as HTMLButtonElement).disabled).toBe(false);
      expect(document.querySelector<HTMLElement>(".pv-layer")!.style.transform).toBe("scale(1.5)");

      for (let i = 0; i < 6; i++) fireEvent.click(inn);
      expect(screen.getByRole("group", { name: "Zoom" }).querySelector("output")!.textContent).toBe("400%");
      expect((inn as HTMLButtonElement).disabled).toBe(true);

      fireEvent.click(reset);
      expect(screen.getByRole("group", { name: "Zoom" }).querySelector("output")!.textContent).toBe("100%");
    });
  });

  describe("keyboard", () => {
    it("keeps one tab stop and moves it with the arrow keys, Home and End", async () => {
      await loaded();
      const [a, b, c] = words();
      expect([a!.tabIndex, b!.tabIndex, c!.tabIndex]).toEqual([0, -1, -1]);

      fireEvent.keyDown(a!, { key: "ArrowRight" });
      expect([a!.tabIndex, b!.tabIndex, c!.tabIndex]).toEqual([-1, 0, -1]);
      expect(document.activeElement).toBe(b);
      expect(scrolled).toHaveBeenCalledWith({ block: "nearest", inline: "nearest" });

      fireEvent.keyDown(b!, { key: "End" });
      expect(document.activeElement).toBe(c);
      fireEvent.keyDown(c!, { key: "ArrowRight" });
      expect(document.activeElement).toBe(c);
      fireEvent.keyDown(c!, { key: "Home" });
      expect(document.activeElement).toBe(a);
    });

    it("leaves keys with modifiers and other keys to the browser", async () => {
      await loaded();
      const [a, b] = words();
      const ctrl = fireEvent.keyDown(a!, { key: "ArrowRight", ctrlKey: true });
      const other = fireEvent.keyDown(a!, { key: "x" });
      expect(ctrl && other).toBe(true);
      expect(b!.tabIndex).toBe(-1);
    });

    it("follows focus: a word focused another way becomes the tab stop", async () => {
      await loaded();
      const [a, , c] = words();
      c!.focus();
      expect(c!.tabIndex).toBe(0);
      expect(a!.tabIndex).toBe(-1);
    });
  });

  describe("marking words", () => {
    it("opens a dialog for the word, sends the mark and remembers it", async () => {
      await loaded();
      const [weather] = words();
      fireEvent.click(weather!);
      const dialog = screen.getByRole("dialog", { name: "Mark the word Weather" });
      expect(within(dialog).getByRole("button", { name: "Right" }).getAttribute("aria-pressed")).toBe("false");
      // Focus moves into the dialog so a keyboard reader can answer at once.
      expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Right" }));

      fireEvent.click(within(dialog).getByRole("button", { name: "Wrong" }));
      expect(mocks.submitWordFeedback).toHaveBeenCalledWith(LOC_ID, "s1:0:0:0", "wrong", "a-key");
      expect(screen.queryByRole("dialog")).toBeNull();
      // Focus returns to the word that was marked.
      expect(document.activeElement).toBe(weather);
      expect(weather!.getAttribute("data-verdict")).toBe("wrong");
      expect(screen.getByText(/You have marked 1 on this page/)).toBeTruthy();
      expect(JSON.parse(window.localStorage.getItem("usnm:word-marks:v1")!)).toEqual({
        [LOC_ID]: { "s1:0:0:0": "wrong" },
      });

      // Opening it again shows the earlier answer.
      fireEvent.click(weather!);
      expect(screen.getByRole("button", { name: "Wrong" }).getAttribute("aria-pressed")).toBe("true");
      expect(screen.getByRole("button", { name: "Right" }).getAttribute("aria-pressed")).toBe("false");
    });

    it("uses the id the API returns for marks, not the one in the address", async () => {
      await loaded(layout({ doc_id: LOC_ID }), "sn85055101_1917-04-03_ed-1_seq-3");
      fireEvent.click(words()[1]!);
      fireEvent.click(screen.getByRole("button", { name: "Right" }));
      expect(mocks.submitWordFeedback).toHaveBeenCalledWith(LOC_ID, "s1:0:0:1", "right", "a-key");
    });

    it("shows marks saved earlier in this browser, only on the words they name", async () => {
      window.localStorage.setItem(
        "usnm:word-marks:v1",
        JSON.stringify({
          [LOC_ID]: { "s1:0:1:0": "right", "other:0:0:0": "wrong" },
          "loc:other": { "s1:0:0:0": "wrong" },
        }),
      );
      await loaded();
      expect(words().map((w) => w.getAttribute("data-verdict"))).toEqual([null, null, "right"]);
      expect(screen.getByText(/You have marked 2 on this page/)).toBeTruthy();
    });

    it("closes with Escape, the Close button or a press elsewhere, and sends nothing", async () => {
      await loaded();
      const [a, b] = words();
      fireEvent.click(a!);
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toBe(a);

      fireEvent.click(a!);
      fireEvent.click(screen.getByRole("button", { name: "Close" }));
      expect(screen.queryByRole("dialog")).toBeNull();

      fireEvent.click(a!);
      fireEvent.pointerDown(document.body);
      expect(screen.queryByRole("dialog")).toBeNull();

      // A press on another word is not "away": that word's click takes over.
      fireEvent.click(a!);
      fireEvent.pointerDown(b!);
      expect(screen.getByRole("dialog")).toBeTruthy();
      expect(mocks.submitWordFeedback).not.toHaveBeenCalled();
    });

    it("keeps the mark and says so when it could not be sent, until a later send succeeds", async () => {
      await loaded();
      mocks.submitWordFeedback.mockRejectedValueOnce(new Error("offline"));
      fireEvent.click(words()[0]!);
      fireEvent.click(screen.getByRole("button", { name: "Right" }));
      const notice = await screen.findByText(/could not be sent/);
      expect(notice.getAttribute("role")).toBe("status");
      expect(words()[0]!.getAttribute("data-verdict")).toBe("right");

      fireEvent.click(words()[1]!);
      fireEvent.click(screen.getByRole("button", { name: "Right" }));
      await waitFor(() => expect(screen.queryByText(/could not be sent/)).toBeNull());
    });

    it("lets only the latest send decide the notice when sends finish out of order", async () => {
      await loaded();
      let failFirst!: (e: Error) => void;
      mocks.submitWordFeedback.mockImplementationOnce(() => new Promise<void>((_, reject) => (failFirst = reject)));
      mocks.submitWordFeedback.mockResolvedValueOnce(undefined);
      fireEvent.click(words()[0]!);
      fireEvent.click(screen.getByRole("button", { name: "Right" }));
      fireEvent.click(words()[1]!);
      fireEvent.click(screen.getByRole("button", { name: "Right" }));
      await act(async () => failFirst(new Error("late failure")));
      expect(screen.queryByText(/could not be sent/)).toBeNull();
    });
  });

  describe("pages with line boxes only", () => {
    const lines = () => layout({ granularity: "line" });

    it("shows lines, says words can't be marked, and opens no dialog", async () => {
      await loaded(lines());
      expect(screen.getByText(/2 lines read by tesseract/)).toBeTruthy();
      expect(screen.getByText(/line-level boxes only/)).toBeTruthy();
      expect(words().map((w) => w.textContent)).toEqual(["Weather fair", "tonight"]);
      fireEvent.click(words()[0]!);
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("does not apply stored word marks", async () => {
      window.localStorage.setItem("usnm:word-marks:v1", JSON.stringify({ [LOC_ID]: { "s1:0:0": "right" } }));
      await loaded(lines());
      expect(words()[0]!.getAttribute("data-verdict")).toBeNull();
    });
  });

  it("counts words with thousands separators and leaves out an unknown engine", async () => {
    const many = Array.from({ length: 1234 }, (_, i) => ({
      i,
      t: "w",
      rect: [0, 0, 1, 1] as [number, number, number, number],
      c: null,
    }));
    await loaded(layout({ engine: null, lines: [{ b: 0, l: 0, rect: [0, 0, 10, 10], words: many }] }));
    expect(screen.getByText(/^1,234 words\. Tab to the page/)).toBeTruthy();
  });
});
