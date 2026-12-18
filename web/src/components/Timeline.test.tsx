import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { Timeline } from "./Timeline";

const bars = () => Array.from(document.querySelectorAll("rect"));

function draw(props: Partial<React.ComponentProps<typeof Timeline>> = {}) {
  const onSeek = vi.fn();
  render(
    <Timeline unit="year" from="1900-01-01" hits={[0, 5, 10, 2]} t={2} window={null} onSeek={onSeek} {...props} />,
  );
  const svg = screen.getByRole("img");
  svg.getBoundingClientRect = () => ({ left: 100, width: 400 }) as DOMRect;
  return { onSeek, svg };
}

describe("Timeline", () => {
  afterEach(cleanup);

  it("is labelled by its bucket unit and gives every bar a title with its page count", () => {
    draw({ unit: "month", from: "1900-01-01", hits: [2, 3] });
    expect(screen.getByRole("img", { name: "Timeline of pages with hits by month" })).toBeTruthy();
    expect(bars().map((b) => b.querySelector("title")!.textContent)).toEqual([
      "Jan 1900: 2 pages",
      "Feb 1900: 3 pages",
    ]);
  });

  it("scales bar heights to the largest and gives a bucket with no hits no bar", () => {
    draw();
    const heights = bars().map((b) => Number(b.getAttribute("height")));
    expect(heights[0]).toBe(0);
    expect(heights[2]).toBe(56);
    expect(heights[1]).toBeCloseTo(28);
  });

  it("keeps a bucket with very few hits visible", () => {
    draw({ hits: [1, 100000] });
    expect(Number(bars()[0]!.getAttribute("height"))).toBe(1.5);
  });

  it("highlights everything up to the current bucket, or only the playback window", () => {
    draw();
    const active = () => bars().map((b) => b.classList.contains("timeline__bar--active"));
    expect(active()).toEqual([true, true, true, false]);
    cleanup();
    draw({ window: 2 });
    expect(active()).toEqual([false, true, true, false]);
    cleanup();
    draw({ window: 10 });
    expect(active()).toEqual([true, true, true, false]);
  });

  it("puts the cursor in the middle of the current bucket", () => {
    draw({ t: 1 });
    const x = Number(document.querySelector(".timeline__cursor")!.getAttribute("x1"));
    expect(x).toBe(375);
  });

  it("seeks to the bucket under a click, and never past the last", () => {
    const { onSeek, svg } = draw();
    fireEvent.click(svg, { clientX: 100 });
    expect(onSeek).toHaveBeenLastCalledWith(0);
    fireEvent.click(svg, { clientX: 260 });
    expect(onSeek).toHaveBeenLastCalledWith(1);
    fireEvent.click(svg, { clientX: 499 });
    expect(onSeek).toHaveBeenLastCalledWith(3);
    fireEvent.click(svg, { clientX: 500 });
    expect(onSeek).toHaveBeenLastCalledWith(3);
  });

  it("draws without bars for no data", () => {
    draw({ hits: [], t: 0 });
    expect(bars()).toHaveLength(0);
  });
});
