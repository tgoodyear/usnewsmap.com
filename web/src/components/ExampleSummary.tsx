import { useExampleSummary } from "../relatedSearches";

/**
 * What the open example's pages say, in full. While the example's page loads (relatedSearches.ts),
 * an empty block about as tall holds its place. Left out of share images, where the map needs the
 * room.
 */
export function ExampleSummary() {
  const summary = useExampleSummary();
  if (summary === "" || "__USNM_SHARE_CAPTURE__" in window) return null;
  return summary === null ? (
    <div className="example-summary example-summary--loading" />
  ) : (
    <p className="example-summary">{summary}</p>
  );
}
