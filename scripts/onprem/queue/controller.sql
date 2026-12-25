-- The BOINC controller's job table (docs/boinc/server/controller-workers-design.md, stage 2),
-- in the queue database beside pgmq, so that a later stage can claim pages and reserve room in
-- one transaction. Run as the database's owner; safe to run again.
--
-- Role: controller_service, the Rust scheduler and its workers (crates/usnm-controller). It logs
-- in only with a client certificate whose CN is the role.
--
-- A row in `jobs` is a hint ("plan P may need a refill"), never an order: the journals stay the
-- record of truth, and the whole schema can be dropped and rebuilt by the scheduler.
\set ON_ERROR_STOP on
BEGIN;

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'controller_service') THEN
    CREATE ROLE controller_service LOGIN;
  END IF;
  ALTER ROLE controller_service LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD NULL;
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO controller_service', current_database());
END $$;

CREATE SCHEMA IF NOT EXISTS usnm_controller;
REVOKE ALL ON SCHEMA usnm_controller FROM PUBLIC;

CREATE TABLE IF NOT EXISTS usnm_controller.jobs (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind          text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9-]{0,39}$'),
  plan          text NOT NULL CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  priority      integer NOT NULL DEFAULT 0,
  state         text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'claimed', 'done', 'exhausted')),
  not_before    timestamptz NOT NULL DEFAULT now(),
  claimed_by    text,
  claim_expires timestamptz,
  -- Raised by every claim. A heartbeat or an ending names it, so a worker that stalled past its
  -- lease changes nothing.
  claim_no      bigint NOT NULL DEFAULT 0,
  failures      integer NOT NULL DEFAULT 0,
  last_error    text,
  -- The plan's low period that was open at the last claim: only that period's next job waits
  -- because this one ended.
  low_period    bigint,
  result        jsonb,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  CHECK ((state = 'claimed') = (claim_expires IS NOT NULL))
);
-- One open row per plan and kind: a second hint adds nothing.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_open ON usnm_controller.jobs (kind, plan)
  WHERE state IN ('queued', 'claimed');
CREATE INDEX IF NOT EXISTS jobs_ended ON usnm_controller.jobs (updated_at)
  WHERE state IN ('done', 'exhausted');

-- One row for each time a plan's app was at or below its low mark: when the scheduler saw it,
-- when a refill worker first decided to refill, and when the unsent count rose above the mark.
-- In shadow, decided_at is what the worker would have done and ended_at is what the tick did.
CREATE TABLE IF NOT EXISTS usnm_controller.low_periods (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  plan       text NOT NULL,
  app        text NOT NULL,
  low_mark   bigint NOT NULL,
  unsent     bigint NOT NULL,
  min_unsent bigint NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now(),
  decided_at timestamptz,
  ended_at   timestamptz,
  -- Ended because the plan left the configuration or changed there, not because it recovered.
  retired    boolean NOT NULL DEFAULT false,
  CHECK (NOT retired OR ended_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS low_periods_one_open ON usnm_controller.low_periods (plan)
  WHERE ended_at IS NULL;

REVOKE ALL ON ALL TABLES IN SCHEMA usnm_controller FROM PUBLIC;
GRANT USAGE ON SCHEMA usnm_controller TO controller_service;
-- DELETE on jobs only: the scheduler removes hints that ended two weeks ago.
GRANT SELECT, INSERT, UPDATE, DELETE ON usnm_controller.jobs TO controller_service;
GRANT SELECT, INSERT, UPDATE ON usnm_controller.low_periods TO controller_service;

COMMIT;
