import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Bars, Columns } from "./charts";

const values = (root: HTMLElement, name: string) =>
  [...root.querySelectorAll(`.${name}__value`)].map((node) => node.textContent);

describe("blog charts", () => {
  afterEach(cleanup);

  it("write dollars in full below a million and rounded above it", () => {
    const { container } = render(
      <Bars
        title="Price"
        format="dollars"
        data={[
          { label: "Small", value: 134000 },
          { label: "Large", value: 2761000 },
        ]}
      />,
    );
    expect(values(container, "blog-bars")).toEqual(["$134,000", "$2.8 million"]);
  });

  it("write percentages with two decimals unless told otherwise", () => {
    const data = [{ label: "Reader", value: 10.21 }];
    const bars = render(<Bars title="Two" format="percent" data={data} />);
    expect(values(bars.container, "blog-bars")).toEqual(["10.21%"]);
    const columns = render(<Columns title="One" format="percent" digits={1} data={data} />);
    expect(values(columns.container, "blog-columns")).toEqual(["10.2%"]);
  });

  it("link each source in a new tab, after the chart's own note", () => {
    const sources = [
      { label: "report", href: "https://example.org/report" },
      { label: "data", href: "https://example.org/data" },
    ];
    const { container } = render(
      <Bars title="Linked" data={[{ label: "A", value: 1 }]} sources={sources}>
        A note.
      </Bars>,
    );
    expect(container.querySelector(".blog-chart__source")?.textContent).toBe("A note.Source: report, data");
    for (const { label, href } of sources) {
      const link = screen.getByRole("link", { name: label });
      expect(link.getAttribute("href")).toBe(href);
      expect(link.getAttribute("target")).toBe("_blank");
      expect(link.getAttribute("rel")).toBe("noreferrer");
    }
  });

  it("show no source line when there is nothing to say", () => {
    const { container } = render(<Bars title="Bare" data={[{ label: "A", value: 1 }]} />);
    expect(container.querySelector(".blog-chart__source")).toBeNull();
  });
});
