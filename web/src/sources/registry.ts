import rawRegistry from "../../../catalog/sources.toml";
import type { ScanSource } from "../api/types";

/**
 * Where our pages, texts and data come from: `catalog/sources.toml`, built
 * into the app (04 §4.13). The dataset details and credits pages take each
 * source's name, holder, rights and links from here.
 */
export interface Source {
  /** Its id in the release manifest and in `published.sources.scans`. */
  id: string;
  name: string;
  holder: string;
  takes: ("scans" | "text" | "metadata")[];
  rights: string;
  rights_url: string;
  home: string;
  design: string;
  dates?: string;
  status: "planned" | "fetching" | "released";
  /** For a source of scans: the first words of its batches' names. */
  batch_prefixes?: string[];
}

export const SOURCES = (rawRegistry as { source: Source[] }).source;

export function sourceById(id: string): Source {
  const source = SOURCES.find((s) => s.id === id);
  if (!source) throw new Error(`No entry for ${id} in catalog/sources.toml`);
  return source;
}

/**
 * The sources the served version uses. A source of scans is in it when the
 * version has pages of its scans (`scans`, from `/v1/status`). Without those
 * counts, and for the other sources, the entry's status decides.
 */
export function servedSources(scans: ScanSource[] | undefined): Source[] {
  return SOURCES.filter((s) =>
    scans && s.takes.includes("scans") ? scans.some((c) => c.id === s.id && c.pages > 0) : s.status === "released",
  );
}
