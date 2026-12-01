import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { AllSearches } from "./AllSearches";

describe("AllSearches", () => {
  afterEach(cleanup);

  it("links every listed search, sorted by label", () => {
    render(
      <AllSearches
        links={[
          { href: "/examples/wounded-knee", label: "Wounded Knee, 1890" },
          { href: "/examples/aguinaldo", label: "Philippine-American War" },
          { href: "/examples/abolitionists", label: "Abolitionists" },
        ]}
      />,
    );
    const nav = screen.getByRole("navigation", { name: "All 3 newspaper searches" });
    const links = [...nav.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("href")]);
    expect(links).toEqual([
      ["Abolitionists", "/examples/abolitionists"],
      ["Philippine-American War", "/examples/aguinaldo"],
      ["Wounded Knee, 1890", "/examples/wounded-knee"],
    ]);
  });

  it("renders nothing for an empty list", () => {
    const { container } = render(<AllSearches links={[]} />);
    expect(container.innerHTML).toBe("");
  });
});
