import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import PrivacyPage from "./PrivacyPage";

describe("PrivacyPage", () => {
  afterEach(cleanup);

  it("has one plain heading, a date, the contact page and no email address", () => {
    const { container } = render(<PrivacyPage />);
    expect(screen.getAllByRole("heading", { level: 1 }).map((h) => h.textContent)).toEqual(["Privacy"]);
    expect(document.title).toBe("Privacy and data handling · US News Map");
    expect(container.textContent).toMatch(/Last updated \d{1,2} \w+ \d{4}\./);
    expect(screen.getByRole("link", { name: /goodyeartechnical\.com\/contact/ })).toHaveProperty(
      "href",
      "https://goodyeartechnical.com/contact/",
    );
    expect(container.textContent).not.toMatch(/\S+@\S+\.\w+/);
    expect(container.textContent).not.toContain("—");
  });

  it("describes anonymous search retention and curated-only sitemap publishing", () => {
    const { container } = render(<PrivacyPage />);
    const text = container.textContent ?? "";
    expect(text).toContain("keeps the words of every search indefinitely");
    expect(text).toContain("never stored with your IP address, browser details, location or any identifier");
    expect(text).toContain("Do Not Track or Global Privacy Control, your searches are not recorded");
    expect(text).toContain("at least five times");
    expect(text).toContain("curated example pages, not searches taken from visitor logs");
    expect(text).toContain("descriptive URL and predefined search terms and filters");
    expect(text).not.toContain("copied from the search engine's own log");
  });

  it("says a word mark sends the page id, the word id, the verdict and a random key (#2026, #2044)", () => {
    const { container } = render(<PrivacyPage />);
    const text = container.textContent ?? "";
    expect(screen.getByRole("heading", { name: "Word marks" })).toBeTruthy();
    expect(text).toContain("four things: the page's id, the word's id on that page, your verdict (right or wrong)");
    expect(text).toContain("a random key kept in this browser");
    expect(text).toContain("It sends no name, no search and no text");
    // The key no longer lets the page say a mark carries no identifier.
    expect(text).not.toContain("It sends no identity");
    expect(text).not.toContain("or any identifier");
    expect(text).not.toContain("it carries nothing about you");
    expect(text).toContain("never the time, and never with your IP address");
    expect(text).not.toContain("the site never sends them to its server");
  });

  it("says what the word-mark key is, what it is for, what it links and how to reset it (#2044)", () => {
    const { container } = render(<PrivacyPage />);
    const text = (container.textContent ?? "").replace(/\s+/g, " ");
    expect(text).toContain("The site does keep three things in your browser's local storage");
    expect(text).toContain("a random key that goes with your marks, made the first time you mark a word");
    expect(text).toContain("The key is 32 random characters");
    expect(text).toContain("It is not made from anything about you or your device");
    expect(text).toContain("it is not tied to a name or an account");
    // A count of browsers, never of people.
    expect(text).toContain("to count how many different browsers marked a word");
    expect(text).not.toMatch(/how many (different )?(people|readers|visitors) marked/);
    expect(text).toContain("the marks from one browser can be linked to each other through it");
    expect(text).toContain("To reset it, clear the site's data in your browser's settings");
    expect(text).toContain("Your next mark then gets a new key with no link to the old one");
    expect(text).toContain("If your browser sends Do Not Track or Global Privacy Control, or can't keep the key");
    expect(text).toContain("your mark is sent without a key");
    expect(text).toContain("The server stores each mark with its key, if it has one, and the day it arrived");
    expect(text).toContain("word marks described above, with their keys, are kept indefinitely");
    expect(text).toContain("the random key for word marks");
  });

  it("discloses primary/fallback serving, operational logs and Cloudflare caching", () => {
    const { container } = render(<PrivacyPage />);
    const text = container.textContent ?? "";
    expect(screen.getByRole("heading", { name: "Cloudflare" })).toBeTruthy();
    expect(text).toContain("before reaching our on-prem servers");
    expect(text).toContain("Microsoft Azure as the fallback");
    expect(text).toContain("Cloudflare Worker invocation logs");
    expect(text).toContain("including IP addresses, and geolocation");
    expect(text).toContain("URL query strings are redacted");
    expect(text).toContain("for up to 31 days");
    expect(text).toContain("the summary results of searches");
    expect(text).toContain("does not cache lists of matching pages");
    expect(text).toContain("Do Not Track and Global Privacy Control do not prevent this processing");
    expect(screen.getByRole("link", { name: "Cloudflare privacy policy" }).getAttribute("href")).toBe(
      "https://www.cloudflare.com/privacypolicy/",
    );
  });

  it("describes the check site's browser id, answers and CC0 export", () => {
    const { container } = render(<PrivacyPage />);
    const text = container.textContent ?? "";
    expect(screen.getByRole("heading", { name: "Check site" })).toBeTruthy();
    expect(text).toContain("Cloudflare Turnstile");
    expect(text).toContain("Opening a language page runs the check, even if you never answer");
    expect(text).toContain("a random id, valid for 30 days and kept in its local storage");
    expect(text).toContain("the time it arrived");
    expect(text).toContain("never stored with your IP address, browser details or location");
    expect(text).toContain("published under CC0");
    expect(text).toContain("without the random ids");
  });
});
