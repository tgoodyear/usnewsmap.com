-- The page table (docs/boinc/server/page-table.md): one row per page and piece of OCR work, in the
-- queue database. It is a shadow: `usnm-ingest page-table` fills it from the OCR ledger and
-- compares the two, the steps that change the ledger or a claim may write to it as well, and
-- nothing takes work from it. Run after setup.sql, as the database's
-- owner; safe to run again. To undo: DROP SCHEMA usnm_pages CASCADE.
\set ON_ERROR_STOP on
BEGIN;

CREATE SCHEMA IF NOT EXISTS usnm_pages;
REVOKE ALL ON SCHEMA usnm_pages FROM PUBLIC;

CREATE TABLE IF NOT EXISTS usnm_pages.pages (
  page          text NOT NULL,
  -- 'first', or the sha256 of the re-read list that asked for the page again.
  work          text NOT NULL DEFAULT 'first' CHECK (work ~ '^(first|[0-9a-f]{64})$'),
  state         text NOT NULL CHECK (state IN
                  ('waiting', 'assigned', 'submitted', 'done', 'failed', 'withdrawn', 'superseded')),
  -- Why no plan can take the page yet.
  blocked       text,
  -- The queue message as the queue holds it, byte for byte, and its sha256.
  message       text,
  request       text CHECK (request ~ '^[0-9a-f]{64}$'),
  -- The time in the message. It can differ from queued_at, the ledger's time.
  message_at    timestamptz NOT NULL,
  batch         text NOT NULL,
  batch_version integer NOT NULL,
  language      text NOT NULL,
  reason        text NOT NULL,
  queued_at     timestamptz NOT NULL,
  -- The plan that asked for the page. `plan` below is the one that took it.
  queued_by     text NOT NULL,
  attempt       integer NOT NULL,
  timeout_secs  integer CHECK (timeout_secs > 0),
  plan          text,
  generation    bigint,
  job           text,
  answered_at   timestamptz,
  outcome       text,
  cause         text,
  outcome_at    timestamptz,
  changed_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (page, work),
  CHECK ((message IS NULL) = (request IS NULL)),
  CHECK ((outcome IS NULL) = (outcome_at IS NULL))
);
-- When BOINC claimed the page, by the latest claim or release a step wrote here. The message of
-- a released page can be claimed again, so its sha256 does not name the claim.
ALTER TABLE usnm_pages.pages ADD COLUMN IF NOT EXISTS claimed_at timestamptz;

-- A page has one open request, whatever its work.
CREATE UNIQUE INDEX IF NOT EXISTS pages_one_open ON usnm_pages.pages (page)
  WHERE state IN ('waiting', 'assigned', 'submitted');

-- The ledger files whose rows are in `pages`, each recorded in the transaction that applied it.
CREATE TABLE IF NOT EXISTS usnm_pages.ledger_applied (
  file       text PRIMARY KEY,
  rows       integer NOT NULL CHECK (rows >= 0),
  applied_at timestamptz NOT NULL DEFAULT now()
);

-- One row a comparison with the ledger and the queues.
CREATE TABLE IF NOT EXISTS usnm_pages.checks (
  at     timestamptz PRIMARY KEY DEFAULT now(),
  report jsonb NOT NULL
);

REVOKE ALL ON ALL TABLES IN SCHEMA usnm_pages FROM PUBLIC;
GRANT USAGE ON SCHEMA usnm_pages TO ingest_producer, dash_reader;
GRANT SELECT, INSERT, UPDATE ON usnm_pages.pages TO ingest_producer;
GRANT SELECT, INSERT ON usnm_pages.ledger_applied, usnm_pages.checks TO ingest_producer;
GRANT SELECT ON ALL TABLES IN SCHEMA usnm_pages TO dash_reader;
-- The claim steps say who holds a page. They ask for none and settle none: the ledger does.
GRANT USAGE ON SCHEMA usnm_pages TO boinc_claim;
GRANT SELECT ON usnm_pages.pages TO boinc_claim;
GRANT UPDATE (state, message, request, timeout_secs, plan, generation, job, cause, claimed_at, changed_at)
  ON usnm_pages.pages TO boinc_claim;

COMMIT;
