-- The maintainer's reading of a sample of settled words (README.md, "Reviewing settled words"). A new table only: no existing table is
-- altered, so the Worker from before this change keeps working on the migrated database. The Worker also runs this same CREATE TABLE
-- IF NOT EXISTS before it uses the table, so the order of migration and deploy does not matter.
-- Run once (`wrangler d1 execute usnm-check --remote --file migrations/0010-gold.sql` or the D1 query API).
CREATE TABLE IF NOT EXISTS gold (
  task_id TEXT PRIMARY KEY,
  choice TEXT CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext', 'badcrop')),  -- the correct answer; NULL when the reviewer couldn't tell (left out of the report)
  reviewer TEXT NOT NULL,         -- the name the reviewer typed
  at INTEGER NOT NULL             -- unix milliseconds
);
