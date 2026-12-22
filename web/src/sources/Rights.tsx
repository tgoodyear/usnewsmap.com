import { Ext } from "../status/parts";
import type { Source } from "./registry";

/** A source's licence, linked, or what its holder says about rights and where. */
export function Rights({ source }: { source: Source }) {
  if (!source.rights.endsWith(".")) return <Ext href={source.rights_url}>{source.rights}</Ext>;
  return (
    <>
      {source.rights} <Ext href={source.rights_url}>Rights statement</Ext>
    </>
  );
}
