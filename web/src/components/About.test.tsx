import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { About } from "./About";

function show() {
  const ref = createRef<HTMLDialogElement>();
  render(<About ref={ref} />);
  const dialog = ref.current!;
  dialog.close = vi.fn();
  // The dialog is closed, so it is not in the accessibility tree: find it directly.
  dialog.getBoundingClientRect = () => ({ left: 100, right: 500, top: 50, bottom: 350 }) as DOMRect;
  return dialog;
}

describe("About dialog", () => {
  afterEach(cleanup);

  it("is named by its heading, which can take focus without being a tab stop", () => {
    const dialog = show();
    const heading = screen.getByText("About US News Map", { selector: "h2", ignore: "" });
    expect(dialog.getAttribute("aria-labelledby")).toBe(heading.id);
    expect(heading.tabIndex).toBe(-1);
  });

  it("closes on a click outside its box, which is the backdrop", () => {
    const dialog = show();
    fireEvent.click(dialog, { clientX: 20, clientY: 200 });
    expect(dialog.close).toHaveBeenCalledTimes(1);
    fireEvent.click(dialog, { clientX: 300, clientY: 400 });
    expect(dialog.close).toHaveBeenCalledTimes(2);
  });

  it("stays open for a click on its border or scrollbar, which also targets the dialog", () => {
    const dialog = show();
    fireEvent.click(dialog, { clientX: 300, clientY: 200 });
    fireEvent.click(dialog, { clientX: 100, clientY: 50 });
    expect(dialog.close).not.toHaveBeenCalled();
  });

  it("stays open for a click on its content", () => {
    const dialog = show();
    fireEvent.click(screen.getByText(/US News Map searches/, { ignore: "" }), { clientX: 20, clientY: 20 });
    expect(dialog.close).not.toHaveBeenCalled();
  });

  it("has a Close button that closes it as a dialog form, and opens outside links safely", () => {
    const dialog = show();
    const button = screen.getByText("Close", { selector: "button", ignore: "" });
    expect(button.closest("form")!.getAttribute("method")).toBe("dialog");
    expect(button.getAttribute("type")).toBe("submit");
    const outside = Array.from(dialog.querySelectorAll("a")).filter(
      (a) => a.href.startsWith("http") && !a.href.includes("localhost"),
    );
    expect(outside.length).toBeGreaterThan(5);
    for (const a of outside) expect(a.rel).toBe("noopener noreferrer");
  });
});
