-- The boxes a volunteer drew for a word box task (README.md, "Word boxes"). A new table only: no existing table is altered, so the
-- Worker from before this change keeps working on the migrated database. The Worker also runs this same CREATE TABLE IF NOT EXISTS
-- before it uses the table, so the order of migration and deploy does not matter.
-- Run once (`wrangler d1 execute usnm-check --remote --file migrations/0009-box-answers.sql` or the D1 query API).
CREATE TABLE IF NOT EXISTS box_answers (
  task_id TEXT NOT NULL,
  contributor TEXT NOT NULL,      -- the same session id as answers.contributor; the answer itself is choice 'a' there
  boxes TEXT NOT NULL,            -- JSON: [[x0, y0, x1, y1], ...], fractions of the picture, rounded to 5 decimals, in reading order
  at INTEGER NOT NULL,            -- unix milliseconds, equal to answers.at
  PRIMARY KEY (task_id, contributor)
);
