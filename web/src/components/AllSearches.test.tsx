import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { AllSearches } from "./AllSearches";

describe("AllSearches", () => {
  afterEach(cleanup);

  it("groups the listed searches by era, oldest first, sorted by label within each", () => {
    render(
      <AllSearches
        links={[
          { href: "/examples/wounded-knee", label: "Wounded Knee, 1890" },
          { href: "/search/cobalt-jubilee", label: "cobalt jubilee" },
          { href: "/examples/aguinaldo", label: "Philippine-American War" },
          { href: "/examples/whigs", label: "Whig Party" },
          { href: "/examples/populists", label: "Populist Party" },
          { href: "/examples/abolitionists", label: "Abolitionists" },
        ]}
      />,
    );
    const nav = screen.getByRole("navigation", { name: "All 6 newspaper searches" });
    const groups = [...nav.querySelectorAll("section")].map((section) => [
      section.querySelector("h3")!.textContent,
      [...section.querySelectorAll("a")].map((a) => a.getAttribute("href")),
    ]);
    expect(groups).toEqual([
      ["1828–1860", ["/examples/abolitionists", "/examples/whigs"]],
      ["1877–1900", ["/examples/populists", "/examples/wounded-knee"]],
      ["1900–1929", ["/examples/aguinaldo"]],
      ["More searches", ["/search/cobalt-jubilee"]],
    ]);
    expect(screen.getByRole("region", { name: "1877–1900" })).toBeTruthy();
  });

  it("renders nothing for an empty list", () => {
    const { container } = render(<AllSearches links={[]} />);
    expect(container.innerHTML).toBe("");
  });
});
