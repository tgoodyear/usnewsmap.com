import { renderHook, act, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { syncRelatedSearches, useExampleSummary, useFooterHost } from "./relatedSearches";

let stop = () => {};

afterEach(() => {
  stop();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
  document.body.innerHTML = "";
});

const navigate = (url: string) =>
  act(() => {
    window.history.pushState(null, "", url);
    window.dispatchEvent(new PopStateEvent("popstate"));
  });

const parts = (name: string) =>
  `<section id="search-about"><h2>About this search: ${name}</h2><p class="written-summary">${name} summary</p></section>` +
  `<nav id="related-searches"><a href="/examples/populists">${name} links</a></nav>`;
const about = () => document.getElementById("search-about");
const related = () => document.getElementById("related-searches");

test("keeps the loaded example's parts only while its path is current", () => {
  vi.stubGlobal("fetch", vi.fn());
  window.history.replaceState(null, "", "/examples/cross-of-gold");
  document.body.innerHTML = `<div id="root"></div>${parts("Gold")}`;
  stop = syncRelatedSearches();
  const { result } = renderHook(() => useExampleSummary());
  expect(result.current).toBe("Gold summary");
  navigate("/examples/cross-of-gold?place=P00001");
  expect(related()).not.toBeNull();
  navigate("/search/gold");
  expect(about()).toBeNull();
  expect(related()).toBeNull();
  expect(result.current).toBe("");
  navigate("/examples/cross-of-gold");
  expect(about()).not.toBeNull();
  expect(result.current).toBe("Gold summary");
  expect(fetch).not.toHaveBeenCalled();
});

test("fetches the parts of an example opened from the home page, once", async () => {
  const get = vi.fn(async () => new Response(`<html><body><div id="root"></div>${parts("Whigs")}</body></html>`));
  vi.stubGlobal("fetch", get);
  document.body.innerHTML = '<div id="root"></div>';
  stop = syncRelatedSearches();
  const { result } = renderHook(() => useExampleSummary());
  navigate("/examples/whigs");
  expect(result.current).toBeNull();
  await waitFor(() => expect(result.current).toBe("Whigs summary"));
  expect(about()?.textContent).toContain("About this search: Whigs");
  expect(related()?.textContent).toBe("Whigs links");
  navigate("/");
  expect(about()).toBeNull();
  navigate("/examples/whigs");
  expect(result.current).toBe("Whigs summary");
  expect(get).toHaveBeenCalledTimes(1);
});

test("the app's footer goes after an example's parts, and back into the app elsewhere", async () => {
  let answer: (response: Response) => void = () => {};
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))),
  );
  window.history.replaceState(null, "", "/examples/cross-of-gold");
  document.body.innerHTML = `<div id="root"></div>${parts("Gold")}`;
  stop = syncRelatedSearches();
  const { result } = renderHook(() => useFooterHost());
  expect(result.current).not.toBeNull();
  expect(related()?.nextElementSibling).toBe(result.current);
  navigate("/search/gold");
  expect(result.current).toBeNull();
  expect(document.getElementById("page-footer")).toBeNull();
  // Already out of the app while the parts load, so the map keeps its height when they arrive.
  navigate("/examples/whigs");
  expect(result.current).not.toBeNull();
  // A link in it keeps the keyboard focus when they do.
  const link = document.createElement("a");
  link.href = "/privacy";
  result.current!.append(link);
  link.focus();
  await act(async () => answer(new Response(parts("Whigs"))));
  await waitFor(() => expect(related()?.nextElementSibling).toBe(result.current));
  expect(document.activeElement).toBe(link);
  link.remove();
});

test("fetches the parts of an example first loaded at an address without them", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(parts("Whigs"))),
  );
  window.history.replaceState(null, "", "/examples/whigs?tab=table");
  document.body.innerHTML = '<div id="root"></div>';
  stop = syncRelatedSearches();
  await waitFor(() => expect(about()).not.toBeNull());
  navigate("/");
  expect(about()).toBeNull();
  navigate("/examples/whigs");
  expect(about()).not.toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("shows no parts while the address changes the example's filters", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(parts("Gold"))),
  );
  window.history.replaceState(null, "", "/examples/cross-of-gold?from=&to=");
  document.body.innerHTML = '<div id="root"></div>';
  stop = syncRelatedSearches();
  expect(fetch).not.toHaveBeenCalled();
  navigate("/examples/cross-of-gold");
  await waitFor(() => expect(about()).not.toBeNull());
  navigate("/examples/cross-of-gold?to=1900-12-31");
  expect(about()).toBeNull();
  navigate("/examples/cross-of-gold?tab=table");
  expect(about()).not.toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("ignores an example's parts that arrive after leaving it", async () => {
  let answer: (response: Response) => void = () => {};
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))),
  );
  stop = syncRelatedSearches();
  navigate("/examples/whigs");
  navigate("/search/gold");
  await act(async () => {
    answer(new Response(parts("Whigs")));
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  expect(about()).toBeNull();
});

test("shows nothing when the fetch fails, and tries again on the next visit", async () => {
  const get = vi
    .fn()
    .mockResolvedValueOnce(new Response("busy", { status: 503 }))
    .mockResolvedValueOnce(new Response(parts("Whigs")));
  vi.stubGlobal("fetch", get);
  stop = syncRelatedSearches();
  const { result } = renderHook(() => useExampleSummary());
  navigate("/examples/whigs");
  await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
  expect(about()).toBeNull();
  expect(result.current).toBe("");
  expect(document.getElementById("page-footer")).toBeNull();
  navigate("/");
  navigate("/examples/whigs");
  await waitFor(() => expect(about()).not.toBeNull());
});

test("fetches nothing for a search that is not an example", () => {
  vi.stubGlobal("fetch", vi.fn());
  stop = syncRelatedSearches();
  navigate("/search/gold");
  expect(fetch).not.toHaveBeenCalled();
  expect(related()).toBeNull();
});
