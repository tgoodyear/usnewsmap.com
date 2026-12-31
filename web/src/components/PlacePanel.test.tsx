import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, api, type SearchParams } from "../api/client";
import type { HitItem, HitsResponse } from "../api/types";
import { Hit, PlacePanel } from "./PlacePanel";

const page: HitItem = {
  doc_id: "sn83025517_1945-01-01_ed-1_seq-4",
  date: "1945-01-01",
  lccn: "sn83025517",
  title: "Rocky Shimpo",
  place_id: "P00001",
  edition: 1,
  seq: 4,
  front_page: false,
  snippets: ["去年の<mark>大</mark>記事"],
  links: { viewer: "https://www.loc.gov/resource/sn83025517/1945-01-01/ed-1/?sp=4" },
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Hit", () => {
  it("marks a page whose text is our own OCR and links to LoC's page image", () => {
    render(
      <ul>
        <Hit h={{ ...page, ocr: { source: "usnm-ndlocr-lite", engine: "ndlocr-lite 636d1cf" } }} synthetic={false} />
      </ul>,
    );
    const badge = screen.getByText(/^Our OCR/);
    expect(badge.getAttribute("title")).toMatch(/Machine-read text/);
    // The explanation is in the text too, for screen readers and touch screens.
    expect(badge.textContent).toMatch(/^Our OCR\. Machine-read text/);
    expect(badge.getAttribute("href")).toBe("/credits#ndlocr-lite%20636d1cf");
    expect(screen.getByRole("link", { name: "View the page image at the Library of Congress" })).toBeTruthy();
  });

  it("shows a LoC page as before", () => {
    render(
      <ul>
        <Hit h={page} synthetic={false} />
      </ul>,
    );
    expect(screen.queryByText(/^Our OCR/)).toBeNull();
    expect(screen.queryByText(/^American Stories OCR/)).toBeNull();
    expect(screen.getByRole("link", { name: "View page at the Library of Congress" })).toBeTruthy();
    // No link to our own page view unless the API says a layout exists (#2026).
    expect(screen.queryByRole("link", { name: "View page" })).toBeNull();
  });

  it("links our own page view only for a page the API gives a layout link", () => {
    const withLayout: HitItem = {
      ...page,
      links: { ...page.links, layout: `/v1/pages/${page.doc_id}/layout` },
    };
    render(
      <ul>
        <Hit h={withLayout} synthetic={false} />
      </ul>,
    );
    expect(screen.getByRole("link", { name: "View page" }).getAttribute("href")).toBe(
      `/page/${page.doc_id}?viewer=${encodeURIComponent(page.links.viewer!)}`,
    );
  });

  it("marks a page that matched only in American Stories' text, with the note in its text too", () => {
    render(
      <ul>
        <Hit h={{ ...page, matched_in: ["american_stories"], snippet_source: "american_stories" }} synthetic={false} />
      </ul>,
    );
    const badge = screen.getByText(/^American Stories OCR/);
    expect(badge.closest(".hit__meta")).not.toBeNull();
    expect(badge.getAttribute("title")).toMatch(
      /^The Library of Congress text for this page doesn't contain the match\./,
    );
    expect(badge.getAttribute("title")).toMatch(/The snippet comes from that text\./);
    expect(badge.textContent).toBe(`American Stories OCR. ${badge.getAttribute("title")}`);
    expect(screen.getByRole("link", { name: "View page at the Library of Congress" })).toBeTruthy();
  });

  it("shows a Congress page with its title and its source's viewer, without the OCR badge (#229)", () => {
    const congress: HitItem = {
      doc_id: "GPO-CHRG-SERIALSET-123_p4",
      date: "1846-05-11",
      lccn: "",
      title: "Message from the President on the war with Mexico",
      place_id: "PC001",
      edition: 1,
      seq: 4,
      front_page: false,
      snippets: ["the <mark>gold</mark> of California"],
      congress: { series: "serialset", citation: "H. Exec. Doc. 29-60", congress: 29, session: "1" },
      links: { viewer: "https://www.govinfo.gov/app/details/SERIALSET-00485_00_00-002-0060-0000/4" },
    };
    const cases: [HitItem, string][] = [
      [congress, "View page at GovInfo"],
      [{ ...congress, congress: { series: "globe" } }, "View page at the UNT Digital Library"],
      [{ ...congress, congress: { series: "annals" } }, "View page at Congress.gov"],
      [{ ...congress, congress: { series: "register" } }, "View page at Congress.gov"],
    ];
    for (const [h, label] of cases) {
      render(
        <ul>
          <Hit h={h} synthetic={false} />
        </ul>,
      );
      expect(screen.getByRole("link").textContent).toBe(label);
      expect(document.querySelectorAll(".badge")).toHaveLength(0);
      cleanup();
    }
    // No title: its citation, never the empty LCCN.
    render(
      <ul>
        <Hit h={{ ...congress, title: null }} synthetic={false} />
      </ul>,
    );
    expect(document.querySelector(".hit__meta")?.textContent).toBe("May 11, 1846 · H. Exec. Doc. 29-60 · page 4");
    cleanup();
    // Even with an `ocr` field, the badge's note (about LoC's newspapers) isn't shown.
    render(
      <ul>
        <Hit h={{ ...congress, ocr: { source: "usnm", engine: null } }} synthetic />
      </ul>,
    );
    expect(screen.queryByText(/^Our OCR/)).toBeNull();
    expect(screen.getByText(/^Demo page/).textContent).toBe("Demo page: not a real Congress page.");
    cleanup();
    render(
      <ul>
        <Hit h={page} synthetic />
      </ul>,
    );
    expect(screen.getByText(/^Demo page/).textContent).toBe("Demo page: not a real Library of Congress page.");
  });

  it("marks a page that matched only in the Library of Congress text our OCR replaced, beside the OCR badge", () => {
    render(
      <ul>
        <Hit
          h={{
            ...page,
            ocr: { source: "usnm-tesseract", engine: "tesseract 5.5.1 deu" },
            matched_in: ["loc_original"],
            snippet_source: "loc_original",
          }}
          synthetic={false}
        />
      </ul>,
    );
    expect(screen.getByText(/^Our OCR/)).toBeTruthy();
    const badge = screen.getByText(/^Library of Congress OCR/);
    expect(badge.closest(".hit__meta")).not.toBeNull();
    expect(badge.getAttribute("title")).toMatch(/^Our OCR text for this page doesn't contain the match\./);
    expect(badge.getAttribute("title")).toMatch(/The snippet comes from that text\./);
    expect(badge.textContent).toBe(`Library of Congress OCR. ${badge.getAttribute("title")}`);
    expect(document.querySelectorAll(".badge")).toHaveLength(2);
    expect(screen.queryByText(/^American Stories OCR/)).toBeNull();
  });

  it("marks a page found by a word whose long s our OCR read as f, and shows the text as read", () => {
    render(
      <ul>
        <Hit h={{ ...page, matched_in: ["long_s"], snippets: ["Mr. <mark>Madifon</mark> of"] }} synthetic={false} />
      </ul>,
    );
    const badge = screen.getByText("Long s");
    expect(badge.closest(".hit__meta")).not.toBeNull();
    // A disclosure, not a hover title: it opens by keyboard and touch.
    expect(badge.tagName).toBe("SUMMARY");
    expect(badge.closest("details")?.querySelector("p")?.textContent).toMatch(/^Our OCR may have read a long s/);
    expect(screen.getByText("Madifon").tagName).toBe("MARK");
    expect(document.querySelectorAll(".badge")).toHaveLength(1);
  });

  it("adds no Library of Congress badge when our text matched, alone or with the original", () => {
    for (const matched_in of [["loc"], ["loc", "loc_original"], ["loc", "american_stories", "loc_original"]] as const) {
      render(
        <ul>
          <Hit h={{ ...page, matched_in: [...matched_in] }} synthetic={false} />
        </ul>,
      );
      expect(screen.queryByText(/^Library of Congress OCR/)).toBeNull();
      cleanup();
    }
  });

  it("adds nothing when the page matched in LoC's text, alone or with American Stories'", () => {
    for (const matched_in of [["loc"], ["loc", "american_stories"]] as const) {
      render(
        <ul>
          <Hit h={{ ...page, matched_in: [...matched_in] }} synthetic={false} />
        </ul>,
      );
      expect(screen.queryByText(/^American Stories OCR/)).toBeNull();
      expect(document.querySelectorAll(".badge")).toHaveLength(0);
      cleanup();
    }
  });
});

describe("PlacePanel", () => {
  const params: SearchParams = { q: "railroad", mode: "phrase", bucket: "auto" };
  const response = (over: Partial<HitsResponse> = {}): HitsResponse => ({
    index_version: "v1",
    place: { id: "P1", name: "Macon", state: "GA" },
    title: null,
    total: 1234,
    days: 1,
    items: [page],
    next_cursor: null,
    ...over,
  });

  function open(props: Partial<React.ComponentProps<typeof PlacePanel>> = {}) {
    const onSort = vi.fn();
    const onClose = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <PlacePanel
          params={params}
          version="v1"
          placeId="P1"
          placeName="Macon"
          sort="oldest"
          onSort={onSort}
          windowHits={1234}
          synthetic={false}
          onClose={onClose}
          {...props}
        />
      </QueryClientProvider>,
    );
    return { onSort, onClose };
  }

  it("names the place from the answer and counts pages and days, with commas and a singular day", async () => {
    vi.spyOn(api, "hits").mockResolvedValue(response());
    open({ placeName: "P1" });
    expect(screen.getByText("Loading…")).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "Macon, GA" })).toBeTruthy();
    expect(screen.getByText("1,234 pages in this search on 1 day")).toBeTruthy();
    expect(screen.getByRole("complementary", { name: "Pages from P1" })).toBeTruthy();
  });

  it("says how many pages fall up to the current date when that differs from the total", async () => {
    vi.spyOn(api, "hits").mockResolvedValue(response({ days: 40 }));
    open({ windowHits: 900 });
    expect(await screen.findByText("1,234 pages in this search on 40 days · 900 up to the current date")).toBeTruthy();
  });

  it("marks the current order, reports a change, and closes", async () => {
    vi.spyOn(api, "hits").mockResolvedValue(response());
    const { onSort, onClose } = open({ sort: "newest" });
    await screen.findByText(/pages in this search/);
    const order = screen.getByRole("group", { name: "Order of pages" });
    expect(within(order).getByRole("button", { name: "Newest first" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(order).getByRole("button", { name: "Oldest first" }).getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(within(order).getByRole("button", { name: "Most mentions" }));
    expect(onSort).toHaveBeenCalledWith("relevant");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("loads the next page of the list with the cursor, and stops offering more at the end", async () => {
    const hits = vi
      .spyOn(api, "hits")
      .mockResolvedValueOnce(response({ next_cursor: "c2" }))
      .mockResolvedValueOnce(
        response({ items: [{ ...page, doc_id: "sn83025517_1945-01-02_ed-1_seq-1" }], next_cursor: null }),
      );
    open();
    await screen.findByText(/pages in this search/);
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
    expect(hits.mock.calls[1]![4]).toBe("c2");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("shows the API's hint for a failure, else its message, else a plain sentence", async () => {
    const problem = (hint?: string) =>
      new ApiError({ type: "x", title: "t", status: 503, detail: "the index is busy", hint });
    vi.spyOn(api, "hits").mockRejectedValueOnce(problem("Try again in a minute."));
    open();
    expect((await screen.findByRole("alert")).textContent).toBe("Try again in a minute.");
    cleanup();

    vi.spyOn(api, "hits").mockRejectedValueOnce(problem());
    open();
    expect((await screen.findByRole("alert")).textContent).toBe("the index is busy");
    cleanup();

    vi.spyOn(api, "hits").mockRejectedValueOnce(new TypeError("network"));
    open();
    expect((await screen.findByRole("alert")).textContent).toBe("Could not load pages.");
  });
});
