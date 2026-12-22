import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { syncRelatedSearches } from "../relatedSearches";
import { ExampleSummary } from "./ExampleSummary";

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
  vi.restoreAllMocks();
  document.getElementById("search-about")?.remove();
  Reflect.deleteProperty(window, "__USNM_SHARE_CAPTURE__");
  window.history.replaceState(null, "", "/");
});

test("shows a summary that fits without a button", () => {
  const { container } = render(<ExampleSummary />);
  expect(container.textContent).toBe("Whig papers praised Clay.");
  expect(screen.queryByRole("button")).toBeNull();
});

test("opens and closes a summary that was cut short", () => {
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockReturnValue(100);
  render(<ExampleSummary />);
  const button = screen.getByRole("button", { name: "More" });
  expect(button.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(button);
  expect(screen.getByRole("button", { name: "Less" }).getAttribute("aria-expanded")).toBe("true");
});

test("leaves the summary out of share images", () => {
  Object.defineProperty(window, "__USNM_SHARE_CAPTURE__", { value: true, configurable: true });
  const { container } = render(<ExampleSummary />);
  expect(container.innerHTML).toBe("");
});
