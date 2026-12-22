import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { NotFound } from "./NotFound";
import { TITLES } from "../route";

describe("NotFound", () => {
  afterEach(cleanup);

  it("says there is no page, links home and sets the document title", () => {
    render(<NotFound />);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Page not found");
    expect(screen.getByRole("link", { name: "Search the newspapers" }).getAttribute("href")).toBe("/");
    expect(document.title).toBe(TITLES["not-found"]);
  });

  it("opens the credits' outside links safely and links the privacy page", () => {
    render(<NotFound />);
    for (const name of ["Chronicling America", "Library of Congress"]) {
      const link = screen.getByRole("link", { name });
      expect(link.getAttribute("target")).toBe("_blank");
      expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    }
    expect(screen.getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe("/privacy");
  });
});
