import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { PlaceTable } from "./PlaceTable";
import type { SkewInfo } from "../lib/skewText";

const skew = (estimate: number, over: Partial<SkewInfo> = {}): SkewInfo => ({
  estimate,
  lower: estimate / 2,
  upper: estimate * 2,
  observed: 12,
  expected: 6,
  pages: 3000,
  dir: 1,
  languages: null,
  languageCounts: null,
  ...over,
});

const row = (id: string, name: string, value: number, over: Record<string, unknown> = {}) => ({
  id,
  name,
  state: "GA",
  precision: "city",
  position: [0, 0] as [number, number],
  value,
  rel: value / 1000,
  firstDay: -1,
  lastDay: -1,
  ...over,
});

const rows = [
  row("a", "Atlanta", 50, { firstDay: 0, lastDay: 40 }),
  row("b", "Macon", 900, { state: "AL" }),
  row("c", "Savannah", 7),
];

/** The place names in table order. */
const order = () =>
  screen
    .getAllByRole("row")
    .slice(1)
    .map((r) => within(r).getAllByRole("button")[0]!.textContent);
const header = (name: string) => screen.getByRole("columnheader", { name });
const sortBy = (name: string) => fireEvent.click(within(header(name)).getByRole("button"));

describe("PlaceTable", () => {
  afterEach(cleanup);

  it("starts with the places with the most pages first, and says so for assistive technology", () => {
    render(<PlaceTable rows={rows} onSelect={() => undefined} selected="" />);
    expect(order()).toEqual(["Macon", "Atlanta", "Savannah"]);
    expect(header("Pages").getAttribute("aria-sort")).toBe("descending");
    expect(header("Place").getAttribute("aria-sort")).toBe("none");
    expect(screen.getByRole("table").querySelector("caption")!.textContent).toMatch(
      /matching pages up to the current date/,
    );
  });

  it("sorts a text column ascending on first use and flips on the second", () => {
    render(<PlaceTable rows={rows} onSelect={() => undefined} selected="" />);
    sortBy("Place");
    expect(order()).toEqual(["Atlanta", "Macon", "Savannah"]);
    expect(header("Place").getAttribute("aria-sort")).toBe("ascending");
    sortBy("Place");
    expect(order()).toEqual(["Savannah", "Macon", "Atlanta"]);
    expect(header("Place").getAttribute("aria-sort")).toBe("descending");
    sortBy("State");
    expect(order()[0]).toBe("Macon");
  });

  it("starts a number column with the largest and puts places with no value last either way", () => {
    render(<PlaceTable rows={rows} onSelect={() => undefined} selected="" />);
    // Only Atlanta has a last-seen day; the others have none (-1 is unknown).
    sortBy("Last seen");
    expect(order()[0]).toBe("Atlanta");
    sortBy("Last seen");
    expect(order()[0]).toBe("Atlanta");
    expect(order().slice(1).sort()).toEqual(["Macon", "Savannah"]);
  });

  it("shows dates only for places that have them", () => {
    render(<PlaceTable rows={rows} onSelect={() => undefined} selected="" />);
    const atlanta = screen.getByRole("button", { name: "Atlanta" }).closest("tr")!;
    const savannah = screen.getByRole("button", { name: "Savannah" }).closest("tr")!;
    const cells = (tr: HTMLElement) =>
      within(tr)
        .getAllByRole("cell")
        .map((c) => c.textContent);
    // State, pages, share, first appearance, last seen, median date, middle half.
    expect(cells(atlanta).slice(0, 3)).toEqual(["GA", "50", "5.0%"]);
    expect(cells(atlanta)[3]).not.toBe("");
    expect(cells(atlanta)[4]).not.toBe("");
    expect(cells(savannah).slice(3)).toEqual(["", "", "", ""]);
  });

  it("drops the share column when the search has no baselines", () => {
    render(<PlaceTable rows={rows} onSelect={() => undefined} selected="" share={false} />);
    expect(screen.queryByRole("columnheader", { name: "Share of pages published" })).toBeNull();
    expect(screen.getByRole("columnheader", { name: "Pages" })).toBeTruthy();
  });

  it("selects a place by its name and marks the selected row", () => {
    const onSelect = vi.fn();
    render(<PlaceTable rows={rows} onSelect={onSelect} selected="c" />);
    fireEvent.click(screen.getByRole("button", { name: "Macon" }));
    expect(onSelect).toHaveBeenCalledWith("b");
    expect(screen.getByRole("button", { name: "Savannah" }).closest("tr")!.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("button", { name: "Macon" }).closest("tr")!.getAttribute("aria-selected")).toBe("false");
  });

  describe("relative-rate view", () => {
    const skewed = [
      row("a", "Atlanta", 50, { skew: skew(3) }),
      row("b", "Macon", 900, { skew: skew(0.4, { dir: -1 }) }),
      row("c", "Savannah", 7, { skew: skew(1, { dir: 0 }) }),
      row("d", "Athens", 3),
    ];

    it("sorts by relative rate, largest first, with places that have no fit last", () => {
      render(<PlaceTable rows={skewed} onSelect={() => undefined} selected="" skew />);
      expect(order()).toEqual(["Atlanta", "Savannah", "Macon", "Athens"]);
      expect(header("Relative rate").getAttribute("aria-sort")).toBe("descending");
      expect(screen.getByRole("table").querySelector("caption")!.textContent).toMatch(/Relative rate of each place/);
      sortBy("Relative rate");
      expect(order()).toEqual(["Macon", "Savannah", "Atlanta", "Athens"]);
    });

    it("says when a range is too wide to tell and leaves a place with no fit blank", () => {
      render(<PlaceTable rows={skewed} onSelect={() => undefined} selected="" skew />);
      const cellsOf = (name: string) =>
        within(screen.getByRole("button", { name }).closest("tr")!)
          .getAllByRole("cell")
          .map((c) => c.textContent);
      expect(cellsOf("Savannah").join("|")).toContain("(not enough pages to tell)");
      expect(cellsOf("Atlanta").join("|")).not.toContain("not enough pages");
      expect(cellsOf("Athens").slice(1)).toEqual(["", "", "", "", "", ""]);
    });
  });
});
