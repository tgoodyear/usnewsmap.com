import { useEffect, useRef, useState } from "react";
import { PHONE, useMediaQuery } from "../lib/useMediaQuery";

async function preparePreview(link: string, signal: AbortSignal) {
  // Read fresh server metadata: the SPA's initial tags may describe another view.
  const page = await fetch(link, { signal, cache: "no-store" });
  if (!page.ok) throw new Error("Could not load sharing metadata");
  const html = new DOMParser().parseFromString(await page.text(), "text/html");
  const image = html.querySelector('meta[property="og:image"]')?.getAttribute("content");
  if (!image) throw new Error("Sharing metadata has no preview");
  const advertised = new URL(image, link);
  const revisioned =
    /^\/search-preview\/[0-9a-f]{16}\/[a-z0-9]+(?:-[a-z0-9]+)*\.png$/.test(advertised.pathname) &&
    !/[?#]/.test(advertised.href);
  if (advertised.pathname !== "/share-image.png" && !revisioned) {
    throw new Error("Sharing metadata has no dynamic preview");
  }
  // Metadata has the production origin even on local/preview deployments.
  const url = new URL(advertised.pathname + advertised.search, link);
  for (;;) {
    signal.throwIfAborted();
    // A browser-cached PNG does not prove the server's screenshot cache is warm.
    const response = await fetch(url.href, { signal, cache: "no-store" });
    if (!response.ok || response.headers.get("content-type")?.split(";")[0] !== "image/png") {
      throw new Error("Could not prepare sharing preview");
    }
    await response.arrayBuffer();
    // The safe timeout image is not the completed screenshot.
    if (!response.headers.get("cache-control")?.includes("no-store")) return;
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }
}

export function ShareButton() {
  const narrow = useMediaQuery(PHONE);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const [preview, setPreview] = useState<"idle" | "preparing" | "ready" | "error">("idle");
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
      active.current = null;
    },
    [],
  );

  const share = () => {
    if (active.current) return;
    const link = window.location.href;
    setCopied(false);
    setCopyError(false);
    // Keep clipboard access inside the click's user activation.
    if (navigator.clipboard) {
      void navigator.clipboard.writeText(link).then(
        () => setCopied(true),
        () => setCopyError(true),
      );
    } else {
      setCopyError(true);
    }
    const controller = new AbortController();
    active.current = controller;
    setPreview("preparing");
    const timeout = setTimeout(() => controller.abort(), 45_000);
    void preparePreview(link, controller.signal)
      .then(
        () => setPreview("ready"),
        () => {
          if (active.current === controller) setPreview("error");
        },
      )
      .finally(() => {
        clearTimeout(timeout);
        if (active.current === controller) active.current = null;
      });
  };

  return (
    <div className="toolbar__share">
      <button
        type="button"
        className="button"
        aria-label={copied ? "Link copied" : undefined}
        disabled={preview === "preparing"}
        onClick={share}
      >
        {copied ? (narrow ? "Copied" : "Link copied") : "Share"}
      </button>
      <span className="share-status" role="status">
        {copyError && "Copy failed. Copy the address bar link."}
      </span>
    </div>
  );
}
