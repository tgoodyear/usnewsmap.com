-- Readers' marks on single words of our OCR, from the page view (#2026, #2044).
--
-- The API keeps a mark as a page id, a word id and a verdict, in one shuffled file per UTC
-- day; it keeps no time, address or session, so two marks on a word may be one reader's or
-- two readers'. word_feedback.py counts a day's marks per word and names the engine from the
-- stored ALTO file the word id's stamp points at. A rerun replaces the days it is given.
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

GRANT SELECT ON quality.word_feedback, quality.word_feedback_rates
  TO quality_loader, quality_text_writer, quality_reader;
GRANT INSERT, DELETE ON quality.word_feedback TO quality_loader;
