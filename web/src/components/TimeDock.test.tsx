import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { TimeDock } from "./TimeDock";

beforeEach(() => vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] }));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function setup(props: Partial<React.ComponentProps<typeof TimeDock>> = {}) {
  const onSeek = vi.fn();
  const onWindow = vi.fn();
  const view = render(
    <TimeDock
      unit="year"
      from="1850-01-01"
      count={20}
      t={5}
      window={null}
      onSeek={onSeek}
      onWindow={onWindow}
      {...props}
    />,
  );
  return { onSeek, onWindow, rerender: view.rerender };
}

const key = (k: string, init: KeyboardEventInit = {}, target: Element = document.body) =>
  fireEvent.keyDown(target, { key: k, ...init });

describe("TimeDock", () => {
  it("labels the position by bucket and exposes it on the scrubber", () => {
    setup();
    const scrubber = screen.getByRole("slider", { name: "Time" }) as HTMLInputElement;
    expect(scrubber.max).toBe("19");
    expect(scrubber.value).toBe("5");
    expect(scrubber.getAttribute("aria-valuetext")).toBe(screen.getByRole("status").textContent);
    expect(screen.getByRole("status").textContent).toContain("1855");
  });

  it("steps back and forward by one bucket and never past either end", () => {
    const { onSeek } = setup({ t: 0 });
    fireEvent.click(screen.getByRole("button", { name: "Previous" }));
    expect(onSeek).toHaveBeenLastCalledWith(0);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(onSeek).toHaveBeenLastCalledWith(1);
    cleanup();
    const last = setup({ t: 19 });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(last.onSeek).toHaveBeenLastCalledWith(19);
  });

  it("seeks to the scrubber's value", () => {
    const { onSeek } = setup();
    fireEvent.change(screen.getByRole("slider", { name: "Time" }), { target: { value: "12" } });
    expect(onSeek).toHaveBeenCalledWith(12);
  });

  it("has a scrubber that is usable with a single bucket", () => {
    setup({ count: 1, t: 0 });
    expect((screen.getByRole("slider", { name: "Time" }) as HTMLInputElement).max).toBe("0");
  });

  it("offers the preset windows, and a permalink's odd window beside them in order", () => {
    setup({ window: 8 });
    const select = screen.getByRole("combobox", { name: "Window" }) as HTMLSelectElement;
    const names = Array.from(select.options).map((o) => o.textContent);
    expect(names).toEqual([
      "Cumulative",
      "Last 1 year",
      "Last 3 years",
      "Last 6 years",
      "Last 8 years",
      "Last 12 years",
      "Last 52 years",
    ]);
    expect(select.value).toBe("8");
  });

  it("reports a chosen window as a number, and cumulative as null", () => {
    const { onWindow } = setup({ window: 3 });
    const select = screen.getByRole("combobox", { name: "Window" });
    fireEvent.change(select, { target: { value: "12" } });
    expect(onWindow).toHaveBeenLastCalledWith(12);
    fireEvent.change(select, { target: { value: "cum" } });
    expect(onWindow).toHaveBeenLastCalledWith(null);
  });

  describe("keyboard", () => {
    it("moves by one, or ten with Shift, within the range", () => {
      const { onSeek } = setup();
      key("ArrowRight");
      expect(onSeek).toHaveBeenLastCalledWith(6);
      key("ArrowLeft");
      expect(onSeek).toHaveBeenLastCalledWith(4);
      key("ArrowRight", { shiftKey: true });
      expect(onSeek).toHaveBeenLastCalledWith(15);
      key("ArrowLeft", { shiftKey: true });
      expect(onSeek).toHaveBeenLastCalledWith(0);
    });

    it("jumps to either end", () => {
      const { onSeek } = setup();
      key("Home");
      expect(onSeek).toHaveBeenLastCalledWith(0);
      key("End");
      expect(onSeek).toHaveBeenLastCalledWith(19);
    });

    it("clamps a shifted jump at the last bucket", () => {
      const { onSeek } = setup({ t: 15 });
      key("ArrowRight", { shiftKey: true });
      expect(onSeek).toHaveBeenLastCalledWith(19);
    });

    it("toggles playback with Space and claims the key", () => {
      setup();
      const play = screen.getByRole("button", { name: /Play/ });
      expect(fireEvent.keyDown(document.body, { key: " " })).toBe(false); // preventDefault was called
      expect(play.getAttribute("aria-pressed")).toBe("true");
      expect(play.textContent).toContain("Pause");
      key(" ");
      expect(play.getAttribute("aria-pressed")).toBe("false");
    });

    it("leaves keys alone when a control has focus, or a modifier is held", () => {
      const { onSeek } = setup();
      const field = document.body.appendChild(document.createElement("input"));
      expect(fireEvent.keyDown(field, { key: "ArrowRight" })).toBe(true);
      key(" ", {}, screen.getByRole("button", { name: "Next" }));
      key("ArrowRight", { ctrlKey: true });
      key("ArrowRight", { metaKey: true });
      key("ArrowRight", { altKey: true });
      expect(onSeek).not.toHaveBeenCalled();
      field.remove();
    });

    it("ignores other keys, and stops listening when unmounted", () => {
      const { onSeek } = setup();
      expect(fireEvent.keyDown(document.body, { key: "a" })).toBe(true);
      cleanup();
      key("ArrowRight");
      expect(onSeek).not.toHaveBeenCalled();
    });
  });

  describe("playback", () => {
    it("advances about four buckets a second at normal speed", () => {
      const { onSeek } = setup({ t: 0 });
      fireEvent.click(screen.getByRole("button", { name: /Play/ }));
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      const positions = onSeek.mock.calls.map((c) => c[0] as number);
      expect(positions.length).toBeGreaterThan(0);
      // The parent owns t, so each step is relative to the unchanged t=0: floor(acc) per tick.
      expect(Math.max(...positions)).toBeGreaterThanOrEqual(1);
      expect(Math.max(...positions)).toBeLessThanOrEqual(4);
    });

    it("stops at the last bucket", () => {
      const { onSeek } = setup({ t: 18, count: 20 });
      fireEvent.click(screen.getByRole("button", { name: /Play/ }));
      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(onSeek).toHaveBeenLastCalledWith(19);
      expect(screen.getByRole("button", { name: /Play/ }).getAttribute("aria-pressed")).toBe("false");
    });

    it("starts over from the first bucket when played from the end", () => {
      const { onSeek } = setup({ t: 19 });
      fireEvent.click(screen.getByRole("button", { name: /Play/ }));
      expect(onSeek).toHaveBeenCalledWith(0);
      expect(screen.getByRole("button", { name: /Pause/ }).getAttribute("aria-pressed")).toBe("true");
    });

    it("pauses on a second click and stops moving", () => {
      const { onSeek } = setup({ t: 0 });
      fireEvent.click(screen.getByRole("button", { name: /Play/ }));
      fireEvent.click(screen.getByRole("button", { name: /Pause/ }));
      onSeek.mockClear();
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(onSeek).not.toHaveBeenCalled();
    });
  });
});
