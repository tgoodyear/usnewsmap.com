-- pages.sql's grants and constraints. Leaves nothing behind.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE ingest_producer;
INSERT INTO usnm_pages.pages(page, state, message_at, batch, batch_version, language, reason, queued_at, queued_by, attempt)
  VALUES ('p', 'waiting', now(), 'b', 1, 'eng', 'bulk', now(), 'plan', 1);
DO $$
BEGIN
  BEGIN
    INSERT INTO usnm_pages.pages(page, work, state, message_at, batch, batch_version, language, reason, queued_at, queued_by, attempt)
      VALUES ('p', repeat('a', 64), 'submitted', now(), 'b', 1, 'eng', 'bulk', now(), 'plan', 1);
    RAISE EXCEPTION 'two open requests for one page';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_pages.pages SET message = '{}';
    RAISE EXCEPTION 'a message without its hash';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    DELETE FROM usnm_pages.pages;
    RAISE EXCEPTION 'the producer can delete pages';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
  BEGIN
    DELETE FROM usnm_pages.ledger_applied;
    RAISE EXCEPTION 'an applied file can be forgotten';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
-- A page read once can be asked for again as another piece of work.
UPDATE usnm_pages.pages SET state = 'done', outcome = 'imported', outcome_at = now();
INSERT INTO usnm_pages.pages(page, work, state, message_at, batch, batch_version, language, reason, queued_at, queued_by, attempt)
  VALUES ('p', repeat('a', 64), 'waiting', now(), 'b', 1, 'eng', 'bulk', now(), 'plan', 1);
SET LOCAL ROLE dash_reader;
SELECT count(*) FROM usnm_pages.pages;
DO $$
BEGIN
  BEGIN
    UPDATE usnm_pages.pages SET state = 'failed';
    RAISE EXCEPTION 'the dashboard can change pages';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
SET LOCAL ROLE boinc_claim;
DO $$
BEGIN
  BEGIN
    PERFORM 1 FROM usnm_pages.pages;
    RAISE EXCEPTION 'the claim can read the shadow table';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
ROLLBACK;
