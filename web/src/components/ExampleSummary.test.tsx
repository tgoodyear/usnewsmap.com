import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { syncRelatedSearches } from "../relatedSearches";
import { ExampleSummary } from "./ExampleSummary";
import { ListsPanel } from "./PlaceLists";

let stop = () => {};

beforeEach(() => {
  window.history.replaceState(null, "", "/examples/whigs");
  const about = document.createElement("section");
  about.id = "search-about";
  about.innerHTML = '<p class="written-summary">Whig papers praised Clay.</p>';
  document.body.append(about);
  stop = syncRelatedSearches();
});

afterEach(() => {
  stop();
  vi.unstubAllGlobals();
  document.getElementById("search-about")?.remove();
  Reflect.deleteProperty(window, "__USNM_SHARE_CAPTURE__");
  window.history.replaceState(null, "", "/");
});

test("shows the whole summary, with nothing to press", () => {
  const { container } = render(<ExampleSummary />);
  expect(container.textContent).toBe("Whig papers praised Clay.");
  expect(screen.queryByRole("button")).toBeNull();
});

test("holds the summary's place while the example's page loads, and gives it up without one", async () => {
  let answer: (response: Response) => void = () => {};
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))),
  );
  const { container } = render(<ExampleSummary />);
  act(() => {
    window.history.pushState(null, "", "/examples/minnesota-territory-dakota");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(container.querySelector(".example-summary--loading")).not.toBeNull();
  await act(async () => answer(new Response('<section id="search-about"></section>')));
  await waitFor(() => expect(container.innerHTML).toBe(""));
});

test("opens the list panel with the summary on wide screens only", () => {
  const lists = <ListsPanel title="Most pages" label="Most pages" children={null} />;
  const { container, unmount } = render(lists);
  expect(container.querySelector(".panel")?.firstElementChild?.textContent).toBe("Whig papers praised Clay.");
  unmount();
  vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }));
  expect(render(lists).container.querySelector(".example-summary")).toBeNull();
});

test("leaves the summary out of share images", () => {
  Object.defineProperty(window, "__USNM_SHARE_CAPTURE__", { value: true, configurable: true });
  const { container } = render(<ExampleSummary />);
  expect(container.innerHTML).toBe("");
});
