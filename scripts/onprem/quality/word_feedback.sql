-- Readers' marks on single words of our OCR, from the page view (#2026, #2044).
--
-- The API keeps a mark as a page id, a word id and a verdict, in one shuffled file per UTC
-- day; it keeps no time, address or account. word_feedback.py counts a day's marks per word
-- and names the engine from the stored ALTO file the word id's stamp points at. A rerun
-- replaces the days it is given.
--
-- A mark may also carry a browser key (#2044): 32 hex digits a browser made at random and
-- keeps, so that marks from one browser can be counted once. Marks sent before the key
-- existed, or by a browser that sent none, carry no key. Two marks without a key may be one
-- browser's or two, so they are counted apart from the keys and never as one browser.
--
-- These are words readers chose to mark, not a sample: `wrong_rate` below is the share of
-- marks that said "wrong", which is not an engine's error rate.
--
-- Applied after setup.sql, as the owner; safe to run again.
CREATE TABLE IF NOT EXISTS quality.word_feedback (
  day    date NOT NULL,
  doc_id text NOT NULL,
  -- `{stamp}:{block}:{line}:{word}`, as the layout route numbers the words of one stored file.
  word_id text NOT NULL,
  -- The stored ALTO file the word is in: `ocr-local/alto/<doc_id>.<node>.<stamp>.xml`.
  stamp  text NOT NULL,
  -- That file's OCR software, name and version; null when the file wasn't found.
  engine text,
  marks_right integer NOT NULL CHECK (marks_right >= 0),
  marks_wrong integer NOT NULL CHECK (marks_wrong >= 0),
  loaded_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (day, doc_id, word_id),
  CHECK (marks_right + marks_wrong > 0)
);
CREATE INDEX IF NOT EXISTS word_feedback_doc ON quality.word_feedback (doc_id);

-- Marks per engine and page language (the language of quality.pages, null for a page the
-- damage audit hasn't listed).
CREATE OR REPLACE VIEW quality.word_feedback_rates AS
SELECT f.engine,
       p.lang,
       count(DISTINCT f.doc_id) AS pages,
       count(DISTINCT (f.doc_id, f.word_id)) AS words,
       sum(f.marks_right + f.marks_wrong) AS marks,
       sum(f.marks_wrong) AS marks_wrong,
       (sum(f.marks_wrong)::double precision / sum(f.marks_right + f.marks_wrong)) AS wrong_rate
FROM quality.word_feedback f
LEFT JOIN quality.pages p USING (doc_id)
GROUP BY f.engine, p.lang;

-- The marks of quality.word_feedback that carried a browser key, per day, word and key.
-- Deleting a day from quality.word_feedback removes its rows here, so a rerun replaces both.
CREATE TABLE IF NOT EXISTS quality.word_feedback_keyed (
  day    date NOT NULL,
  doc_id text NOT NULL,
  word_id text NOT NULL,
  -- As the browser sent it and the API stored it. It names a browser's local storage, not a
  -- person: one person may use several browsers, and clearing site data starts a new key.
  browser_key text NOT NULL CHECK (browser_key ~ '^[0-9a-f]{32}$'),
  marks_right integer NOT NULL CHECK (marks_right >= 0),
  marks_wrong integer NOT NULL CHECK (marks_wrong >= 0),
  PRIMARY KEY (day, doc_id, word_id, browser_key),
  FOREIGN KEY (day, doc_id, word_id) REFERENCES quality.word_feedback ON DELETE CASCADE,
  CHECK (marks_right + marks_wrong > 0)
);

-- Distinct browser keys per word and verdict, over every loaded day. `keys_right` and
-- `keys_wrong` count the keys with at least one mark of that verdict on the word, so a key
-- that marked the word both ways is in both and in `keys_both`. `unkeyed_right` and
-- `unkeyed_wrong` are the marks that carried no key: how many browsers made them is unknown.
-- These are counts of browser keys, not of people, and no key is in the view.
CREATE OR REPLACE VIEW quality.word_feedback_key_counts AS
WITH marks AS (
  SELECT doc_id, word_id, sum(marks_right) AS marks_right, sum(marks_wrong) AS marks_wrong
  FROM quality.word_feedback
  GROUP BY doc_id, word_id
), per_key AS (
  SELECT doc_id, word_id, browser_key, sum(marks_right) AS marks_right, sum(marks_wrong) AS marks_wrong
  FROM quality.word_feedback_keyed
  GROUP BY doc_id, word_id, browser_key
), keyed AS (
  SELECT doc_id, word_id,
         count(*) FILTER (WHERE marks_right > 0) AS keys_right,
         count(*) FILTER (WHERE marks_wrong > 0) AS keys_wrong,
         count(*) FILTER (WHERE marks_right > 0 AND marks_wrong > 0) AS keys_both,
         sum(marks_right) AS marks_right,
         sum(marks_wrong) AS marks_wrong
  FROM per_key
  GROUP BY doc_id, word_id
)
SELECT m.doc_id,
       m.word_id,
       coalesce(k.keys_right, 0) AS keys_right,
       coalesce(k.keys_wrong, 0) AS keys_wrong,
       coalesce(k.keys_both, 0) AS keys_both,
       m.marks_right - coalesce(k.marks_right, 0) AS unkeyed_right,
       m.marks_wrong - coalesce(k.marks_wrong, 0) AS unkeyed_wrong
FROM marks m
LEFT JOIN keyed k USING (doc_id, word_id);

GRANT SELECT ON quality.word_feedback, quality.word_feedback_rates, quality.word_feedback_keyed,
  quality.word_feedback_key_counts
  TO quality_loader, quality_text_writer, quality_reader;
GRANT INSERT, DELETE ON quality.word_feedback TO quality_loader;
GRANT INSERT ON quality.word_feedback_keyed TO quality_loader;
