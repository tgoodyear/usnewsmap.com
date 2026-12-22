import rawRegistry from "../../../catalog/sources.toml";
import type { Sources } from "../api/types";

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
 * The sources the served version uses, from its `published.sources`
 * (`/v1/status`): a source of scans when the version has pages of its scans,
 * and American Stories when the version has its text. The entry's status
 * decides for the other sources, and where the server doesn't say.
 */
export function servedSources(served: Partial<Sources> | undefined): Source[] {
  const { scans, american_stories: stories } = served ?? {};
  return SOURCES.filter((s) => {
    if (scans && s.takes.includes("scans")) return scans.some((c) => c.id === s.id && c.pages > 0);
    if (stories !== undefined && s.id === "american-stories") return stories !== null;
    return s.status === "released";
  });
}
