/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import mdx from "@mdx-js/rollup";
import { parse } from "smol-toml";
import { blogFingerprints, pageFingerprint } from "./sitemap";
import { fileURLToPath } from "node:url";

// In development the API runs locally (`cargo run -p usnm-api`) and is
// proxied, so the app talks to a same-origin `/v1`. Production builds set
// VITE_API_BASE (e.g. https://api.usnewsmap.com).
const api = process.env.USNM_API_ORIGIN ?? "http://127.0.0.1:8080";

export default defineConfig({
  plugins: [
    // Blog posts (src/blog/posts/*.mdx): Markdown that can use the chart components.
    { enforce: "pre", ...mdx() },
    react(),
    {
      name: "toml-catalogs",
      transform(text, id) {
        if (!/\/(ocr\/engines\/engines|catalog\/sources)\.toml$/.test(id)) return;
        return { code: `export default ${JSON.stringify(parse(text))}`, map: null };
      },
    },
    {
      name: "search-sitemap",
      generateBundle() {
        const root = fileURLToPath(new URL(".", import.meta.url)).replace(/\/$/, "");
        // The API's list (`STATIC` in crates/usnm-api/src/site/sitemap.rs) must
        // name exactly these paths: the fixed pages, then the blog's.
        const blog = blogFingerprints(root);
        const pages = {
          ...Object.fromEntries(
            [
              ["/", "src/App.tsx"],
              ["/privacy", "src/privacy/PrivacyPage.tsx"],
              ["/credits", "src/credits/CreditsPage.tsx"],
              ["/datasets", "src/status/StatusPage.tsx"],
            ].map(([path, entry]) => [path!, pageFingerprint(root, entry!)]),
          ),
          ...blog,
        };
        this.emitFile({
          type: "asset",
          fileName: "sitemap-pages.json",
          source: JSON.stringify({ generated_at: new Date().toISOString(), pages }),
        });
        const paths = ["/", "/privacy", "/datasets", "/credits", ...Object.keys(blog)];
        const source =
          '<?xml version="1.0" encoding="UTF-8"?>\n' +
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' +
          paths.map((path) => `  <url><loc>https://usnewsmap.com${path}</loc></url>`).join("\n") +
          "\n</urlset>\n";
        this.emitFile({ type: "asset", fileName: "sitemap.xml", source });
      },
    },
  ],
  // MapLibre's worker is an ES module that imports a shared chunk.
  worker: { format: "es" },
  server: { proxy: { "/v1": api } },
  preview: { proxy: { "/v1": api } },
  build: {
    target: "es2022",
    sourcemap: true,
    // The map stack (MapLibre + deck.gl) is split out by the lazy import of
    // MapView, off the critical path (07 §7.7); that chunk is large by nature.
    chunkSizeWarningLimit: 2000,
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    // The status page writes times in the visitor's zone; tests pin one.
    env: { TZ: "America/New_York" },
    // Only used by `npm run coverage`; no thresholds, and CI does not run it.
    coverage: {
      provider: "v8",
      include: ["src/**/*.{ts,tsx}"],
      exclude: ["src/**/*.test.{ts,tsx}", "src/**/*.d.ts"],
      reporter: ["text-summary", "json-summary"],
      reportsDirectory: "coverage",
    },
  },
});
