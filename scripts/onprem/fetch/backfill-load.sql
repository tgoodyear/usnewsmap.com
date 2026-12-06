-- Load scan_backfill.py's output into the scan inventory (#2351). Run as the database owner
-- after setup.sql; safe to run again, and it changes no row already there:
--
--   psql -v ON_ERROR_STOP=1 -v dir=<scan_backfill.py --out> -d <database> -f backfill-load.sql
--
-- A page that already has a scan keeps it; the backfill's file for it is then recorded as a
-- copy unless it is that scan. A copy whose file is already some page's scan or a live copy is
-- skipped. The counts of what was added and skipped are printed.
\set ON_ERROR_STOP on
-- \copy reads no psql variables, so the files are read from the output directory itself.
\cd :dir
BEGIN;
CREATE TEMP TABLE backfill_scans (
    doc_id text, batch text, store text, relpath text, size bigint, sha256 text, format text,
    source_url text, fetched_at timestamptz) ON COMMIT DROP;
CREATE TEMP TABLE backfill_copies (
    doc_id text, store text, relpath text, size bigint, sha256 text) ON COMMIT DROP;
\copy backfill_scans FROM 'scans.tsv'
\copy backfill_copies FROM 'copies.tsv'

WITH added AS (
  INSERT INTO usnm_fetch.scans (doc_id, batch, state, store, relpath, size, sha256, format,
      source_url, fetched_at, recorded_by)
  SELECT b.doc_id, b.batch, 'held', b.store, b.relpath, b.size, b.sha256, b.format,
      b.source_url, b.fetched_at, 'backfill'
  FROM backfill_scans b
  WHERE NOT EXISTS (SELECT FROM usnm_fetch.scans s WHERE s.doc_id = b.doc_id)
    AND NOT EXISTS (SELECT FROM usnm_fetch.scans s
                    WHERE s.store = b.store AND s.relpath = b.relpath AND s.state = 'held')
    AND NOT EXISTS (SELECT FROM usnm_fetch.scan_copies c
                    WHERE c.store = b.store AND c.relpath = b.relpath AND c.removed_at IS NULL)
  ON CONFLICT DO NOTHING
  RETURNING 1)
SELECT count(*) AS scans_added, (SELECT count(*) FROM backfill_scans) AS scans_listed FROM added;

-- Every listed file that isn't its page's scan is a copy: the planned copies, and planned
-- scans of pages that already had another one.
WITH wanted AS (
  SELECT doc_id, store, relpath, size, sha256 FROM backfill_copies
  UNION
  SELECT doc_id, store, relpath, size, sha256 FROM backfill_scans
), added AS (
  INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, sha256, purpose, recorded_by)
  SELECT w.doc_id, w.store, w.relpath, w.size, w.sha256, 'duplicate', 'backfill'
  FROM wanted w
  WHERE EXISTS (SELECT FROM usnm_fetch.scans s WHERE s.doc_id = w.doc_id AND s.state = 'held')
    AND NOT EXISTS (SELECT FROM usnm_fetch.scans s
                    WHERE s.store = w.store AND s.relpath = w.relpath AND s.state = 'held')
    AND NOT EXISTS (SELECT FROM usnm_fetch.scan_copies c
                    WHERE c.store = w.store AND c.relpath = w.relpath AND c.removed_at IS NULL)
  ON CONFLICT DO NOTHING
  RETURNING 1)
SELECT count(*) AS copies_added, (SELECT count(*) FROM backfill_copies) AS copies_listed FROM added;
COMMIT;
