import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { BrowseExamples } from "./BrowseExamples";

const LINKS = [
  { href: "/examples/wounded-knee", label: "Wounded Knee, 1890" },
  { href: "/search/cobalt-jubilee", label: "cobalt jubilee" },
  { href: "/examples/aguinaldo", label: "Philippine-American War" },
  { href: "/examples/whigs", label: "Whig Party" },
  { href: "/examples/populists", label: "Populist Party" },
  { href: "/examples/abolitionists", label: "Abolitionists" },
];

const hrefs = (list: HTMLElement) => [...list.querySelectorAll("a")].map((a) => a.getAttribute("href"));

describe("BrowseExamples", () => {
  afterEach(cleanup);

  it("is closed by default, and keeps every example's link in the page", () => {
    const { container } = render(<BrowseExamples links={LINKS} />);
    expect(container.querySelector("details")!.open).toBe(false);
    expect(container.querySelector("summary")!.textContent).toBe("Browse examples by era");
    expect(container.querySelectorAll("a")).toHaveLength(LINKS.length);
  });

  it("shows one era at a time, oldest first, sorted by label", () => {
    const { container } = render(<BrowseExamples links={LINKS} />);
    container.querySelector("details")!.open = true;
    const eras = screen.getAllByRole("button").map((b) => [b.textContent, b.getAttribute("aria-pressed")]);
    expect(eras).toEqual([
      ["1828–1860", "true"],
      ["1877–1900", "false"],
      ["1900–1929", "false"],
      ["Other", "false"],
    ]);
    const list = (name: string) => container.querySelector<HTMLElement>(`ul[aria-label="${name}"]`)!;
    expect(hrefs(list("Examples from 1828–1860"))).toEqual(["/examples/abolitionists", "/examples/whigs"]);
    expect(list("Examples from 1828–1860").hidden).toBe(false);
    expect(list("Examples from 1877–1900").hidden).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "1877–1900" }));
    expect(screen.getByRole("button", { name: "1877–1900" }).getAttribute("aria-pressed")).toBe("true");
    expect(list("Examples from 1828–1860").hidden).toBe(true);
    expect(list("Examples from 1877–1900").hidden).toBe(false);
    expect(hrefs(list("Examples from 1877–1900"))).toEqual(["/examples/populists", "/examples/wounded-knee"]);
    expect(hrefs(list("Examples from Other"))).toEqual(["/search/cobalt-jubilee"]);
  });

  it("renders nothing for an empty list", () => {
    const { container } = render(<BrowseExamples links={[]} />);
    expect(container.innerHTML).toBe("");
  });
});
