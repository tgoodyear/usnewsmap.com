import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { AggregateResponse, Meta, PlacesResponse, TitlesResponse } from "./api/types";

// How an example's results are laid out around the map, which jsdom can't draw: an empty box stands in for it.
const { api } = vi.hoisted(() => ({
  api: { meta: vi.fn(), places: vi.fn(), titles: vi.fn(), aggregate: vi.fn(), coverage: vi.fn(), hits: vi.fn() },
}));
vi.mock("./api/client", async (importOriginal) => ({ ...(await importOriginal<object>()), api }));
vi.mock("./lib/webgl", () => ({ hasWebGL2: () => true }));
vi.mock("./components/MapView", () => ({
  MapView: () => <div data-testid="map" />,
  default: () => <div data-testid="map" />,
}));
vi.mock("./relatedSearches", () => ({
  useExampleSummary: () => "Whig papers praised Clay.",
  useFooterHost: () => null,
}));

const { App } = await import("./App");

const aggregate = {
  index_version: "v1",
  synthetic: false,
  query: { canonical: "whig", ast: "" },
  bucket: { unit: "year", from: "1850-01-01", to: "1850-12-31", count: 1 },
  coarsened: false,
  total: { hits: 5, places: 1, baseline_pages: 0, papers: 1, days: 4 },
  series: { hits: [5], baseline: null },
  places: { id: ["P00001"], hits: [5], first_day: [54787] },
  cube: { p: [0], b: [0], h: [5], calls: 1, baseline_ref: null },
  papers: { lccn: [], hits: [], title: [], place_id: [] },
  baseline: null,
} as unknown as AggregateResponse;

beforeEach(() => {
  api.meta.mockResolvedValue({
    index_version: "v1",
    bounds: { from: "1836-01-01", to: "1963-12-31" },
    synthetic: false,
    titles: 1,
    limits: { max_query_chars: 256, max_slop: 20 },
    ja: null,
  } as unknown as Meta);
  api.places.mockResolvedValue({
    type: "FeatureCollection",
    index_version: "v1",
    features: [
      {
        type: "Feature",
        id: "P00001",
        geometry: { type: "Point", coordinates: [-84.39, 33.75] },
        properties: { name: "Atlanta", state: "GA", precision: "city", titles: 1 },
      },
    ],
  } as PlacesResponse);
  api.titles.mockResolvedValue({ index_version: "v1", titles: [] } as unknown as TitlesResponse);
  api.aggregate.mockResolvedValue(aggregate);
  api.coverage.mockRejectedValue(new Error("no coverage"));
  api.hits.mockResolvedValue({ index_version: "v1", total: 0, items: [], next_cursor: null });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

/** Opens `path`, and answers with the line that counts the matching days. */
async function show(path: string, phone: boolean): Promise<HTMLElement> {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: phone && query === "(max-width: 640px)",
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  window.history.replaceState(null, "", path);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <App />
    </QueryClientProvider>,
  );
  return screen.findByText(/^Matching pages on 4 days/);
}
const optionsOpen = () => screen.getByRole("button", { name: /^Options/ }).getAttribute("aria-expanded");
const summary = () => screen.getByText("Whig papers praised Clay.");
const follows = (a: Element, b: Element) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

test("phones show an example's name, then the map, then its summary and the lines about its pages", async () => {
  const days = await show("/examples/whigs", true);
  const title = screen.getByRole("heading", { level: 1, name: "Whig Party" });
  const map = await screen.findByTestId("map");
  expect(follows(title, map)).toBe(true);
  expect(follows(map, summary())).toBe(true);
  expect(follows(summary(), days)).toBe(true);
  expect(optionsOpen()).toBe("false");
});

test("phones show a chosen place's pages before the summary", async () => {
  await show("/examples/whigs?place=P00001", true);
  expect(follows(await screen.findByRole("complementary", { name: /^Pages from Atlanta/ }), summary())).toBe(true);
});

test("phones show the summary above an example's tables", async () => {
  await show("/examples/whigs?tab=table", true);
  expect(follows(summary(), screen.getAllByRole("table")[0]!)).toBe(true);
});

test("wide screens show the summary once, in the side panel", async () => {
  const days = await show("/examples/whigs", false);
  expect(summary().closest("aside")).not.toBeNull();
  expect(follows(days, await screen.findByTestId("map"))).toBe(true);
});

test("a search whose filters differ from the example's keeps the ordinary layout", async () => {
  await show("/examples/whigs?to=1850-12-31", true);
  expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
  expect(optionsOpen()).toBe("true");
});

test("phones show an ordinary search's lines about its pages after the map, but above its tables", async () => {
  const days = await show("/search/whig", true);
  expect(follows(await screen.findByTestId("map"), days)).toBe(true);
  cleanup();
  const above = await show("/search/whig?tab=table", true);
  expect(follows(above, screen.getAllByRole("table")[0]!)).toBe(true);
});

test("wide screens keep an ordinary search's lines above the map", async () => {
  const days = await show("/search/whig", false);
  expect(follows(days, await screen.findByTestId("map"))).toBe(true);
});
