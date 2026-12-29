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
-- The claim steps change who holds a page, and nothing that the ledger decides.
SET LOCAL ROLE boinc_claim;
UPDATE usnm_pages.pages SET state = 'assigned', message = 'm', request = repeat('b', 64),
  timeout_secs = 60, claimed_at = now(), changed_at = now() WHERE state = 'waiting';
UPDATE usnm_pages.pages SET state = 'waiting', plan = NULL, generation = NULL, job = NULL
  WHERE state = 'assigned';
UPDATE usnm_pages.pages SET state = 'failed', cause = 'permanent' WHERE state = 'waiting';
DO $$
DECLARE
  refused text;
BEGIN
  FOREACH refused IN ARRAY ARRAY[
    'UPDATE usnm_pages.pages SET outcome = ''imported'', outcome_at = now()',
    'UPDATE usnm_pages.pages SET queued_at = now()',
    'DELETE FROM usnm_pages.pages',
    'INSERT INTO usnm_pages.pages(page, state) VALUES (''q'', ''waiting'')',
    'SELECT 1 FROM usnm_pages.ledger_applied',
    'INSERT INTO usnm_pages.ledger_applied(file, rows) VALUES (''f'', 0)',
    'SELECT 1 FROM usnm_pages.checks'
  ] LOOP
    BEGIN
      EXECUTE refused;
      RAISE EXCEPTION 'the claim may: %', refused;
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
  END LOOP;
END $$;
ROLLBACK;
