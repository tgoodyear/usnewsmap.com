import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { DAY_WITHOUT_MONTH, FORMAT_ERROR, rangeError, type DateBounds } from "../lib/dateEntry";
import { DateField } from "./DateField";

afterEach(() => {
  cleanup();
  delete (HTMLInputElement.prototype as { showPicker?: unknown }).showPicker;
});

const bounds: DateBounds = { from: "1736-01-01", to: "1963-12-31" };

function setup(props: Partial<React.ComponentProps<typeof DateField>> = {}) {
  const onText = vi.fn();
  const onError = vi.fn();
  render(
    <DateField
      id="s"
      label="To"
      edge="to"
      text=""
      onText={onText}
      error={null}
      errorId="s-err"
      onError={onError}
      bounds={bounds}
      {...props}
    />,
  );
  const box = screen.getByRole("textbox") as HTMLInputElement;
  const picker = box.parentElement!.querySelector<HTMLInputElement>("input[type=date]")!;
  return { box, picker, onText, onError };
}

describe("DateField", () => {
  it("passes what is typed up, as typed", () => {
    const { box, onText } = setup();
    fireEvent.change(box, { target: { value: "3/18" } });
    expect(onText).toHaveBeenCalledWith("3/18");
  });

  it("clears a shown error as soon as the box is edited", () => {
    const { box, onError } = setup({ text: "x", error: FORMAT_ERROR });
    fireEvent.change(box, { target: { value: "xx" } });
    expect(onError).toHaveBeenCalledWith(null);
  });

  it("does not touch the error while typing when there is none", () => {
    const { box, onError } = setup();
    fireEvent.change(box, { target: { value: "1" } });
    expect(onError).not.toHaveBeenCalled();
  });

  it("fills in the date a valid entry stands for when the box is left", () => {
    const { box, onText, onError } = setup({ text: "1860" });
    fireEvent.blur(box);
    expect(onText).toHaveBeenCalledWith("12/31/1860");
    expect(onError).toHaveBeenCalledWith(null);
  });

  it("leaves the text alone, but accepts it, before the index's bounds are known", () => {
    // A year overlapping the index is cut to it, which a filled-in 01/01 would no longer be.
    const { box, onText, onError } = setup({ text: "1736", edge: "from", bounds: undefined });
    fireEvent.blur(box);
    expect(onText).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledWith(null);
  });

  it.each([
    ["13/45/1860", FORMAT_ERROR],
    ["15/1860", DAY_WITHOUT_MONTH],
    ["/15/1860", DAY_WITHOUT_MONTH],
    ["1500", rangeError(bounds)],
    ["abc", FORMAT_ERROR],
  ])("reports %j as an error when the box is left", (text, message) => {
    const { box, onText, onError } = setup({ text });
    fireEvent.blur(box);
    expect(onError).toHaveBeenCalledWith(message);
    expect(onText).not.toHaveBeenCalled();
  });

  it("an empty box is not an error", () => {
    const { box, onError } = setup({ text: "" });
    fireEvent.blur(box);
    expect(onError).toHaveBeenCalledWith(null);
  });

  it("marks the box invalid and ties it to the error, only while there is one", () => {
    const { box } = setup({ text: "x", error: FORMAT_ERROR });
    expect(box.getAttribute("aria-invalid")).toBe("true");
    expect(box.getAttribute("aria-describedby")).toBe("s-date-hint s-err");
    cleanup();
    const { box: ok } = setup({ text: "1860" });
    expect(ok.hasAttribute("aria-invalid")).toBe(false);
    expect(ok.getAttribute("aria-describedby")).toBe("s-date-hint");
  });

  it("labels the box and gives it the format as a placeholder", () => {
    const { box } = setup({ id: "a", edge: "from", label: "From" });
    expect(box.id).toBe("a-from");
    expect(box.placeholder).toBe("mm/dd/yyyy");
  });

  it("has no calendar button where the browser cannot open one", () => {
    setup();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("opens the calendar from the button, and survives a browser that refuses", () => {
    const showPicker = vi.fn(() => {
      throw new DOMException("cross-origin frame", "NotAllowedError");
    });
    (HTMLInputElement.prototype as { showPicker?: unknown }).showPicker = showPicker;
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Choose the To date on a calendar" }));
    expect(showPicker).toHaveBeenCalledTimes(1);
  });

  it("starts the calendar on the date typed and within the index, and blank for an entry it cannot read", () => {
    const { picker } = setup({ text: "1860" });
    expect(picker.value).toBe("1860-12-31");
    expect([picker.min, picker.max]).toEqual(["1736-01-01", "1963-12-31"]);
    cleanup();
    expect(setup({ text: "garbage" }).picker.value).toBe("");
  });

  it("takes a date picked on the calendar as text, and clears any error", () => {
    const { picker, onText, onError } = setup({ error: FORMAT_ERROR, text: "x" });
    fireEvent.change(picker, { target: { value: "1860-11-06" } });
    expect(onText).toHaveBeenCalledWith("11/06/1860");
    expect(onError).toHaveBeenCalledWith(null);
  });
});
