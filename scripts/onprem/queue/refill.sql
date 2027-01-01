-- The Refill worker's own state (docs/boinc/server/controller-workers-design.md, stage 4). Run
-- after controller.sql, as the database's owner; safe to run again.
--
-- The hand-off journals stay the record of what was exported and submitted. These tables say what
-- the worker was about to do, so that the one after it can look up how that ended.
\set ON_ERROR_STOP on
BEGIN;

-- One row a plan: its last entry's number, and a claim step whose result is not recorded yet.
CREATE TABLE IF NOT EXISTS usnm_controller.refill_plans (
  plan        text PRIMARY KEY CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  last_seq    bigint NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
  claim_nonce text CHECK (claim_nonce ~ '^[0-9a-f]{32}$')
);

-- What the tick has not taken into its state yet: pages claimed, and what became of their scans.
CREATE TABLE IF NOT EXISTS usnm_controller.refill_entries (
  plan  text NOT NULL REFERENCES usnm_controller.refill_plans,
  seq   bigint NOT NULL CHECK (seq > 0),
  entry jsonb NOT NULL,
  PRIMARY KEY (plan, seq)
);

-- One time the worker held the locks. The *_secs are how long it waited, or how long the first
-- reading took.
CREATE TABLE IF NOT EXISTS usnm_controller.refill_holds (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  plan           text NOT NULL CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  -- The low period the refill job was for.
  low_period     bigint,
  started_at     timestamptz NOT NULL DEFAULT now(),
  ended_at       timestamptz,
  outcome        text,
  tick_lock_secs float8,
  admission_secs float8,
  host_lock_secs float8,
  reading_secs   float8
);
-- Pages it set aside because the scan store did not have their scans, or had others than their jobs
-- were made from (#1698).
ALTER TABLE usnm_controller.refill_holds
  ADD COLUMN IF NOT EXISTS scans_missing integer NOT NULL DEFAULT 0 CHECK (scans_missing >= 0);
CREATE INDEX IF NOT EXISTS refill_holds_started ON usnm_controller.refill_holds (started_at);

-- Pages exported and submitted together. submit_started_at and jobs are written before the first
-- submit step. A slice whose end is not known has no reconciled_at: the next hold looks up in the
-- inventory and the journals which of its jobs BOINC has.
CREATE TABLE IF NOT EXISTS usnm_controller.refill_slices (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  hold              bigint NOT NULL REFERENCES usnm_controller.refill_holds ON DELETE CASCADE,
  -- None for jobs that an earlier slice or a tick exported: the journals count them already.
  reservation       bigint,
  pages             text[] NOT NULL,
  jobs              text[],
  created_at        timestamptz NOT NULL DEFAULT now(),
  submit_started_at timestamptz,
  submitted_at      timestamptz,
  submitted         integer CHECK (submitted >= 0),
  reconciled_at     timestamptz,
  CHECK ((submit_started_at IS NULL) = (jobs IS NULL)),
  CHECK (submitted_at IS NULL OR submit_started_at IS NOT NULL),
  CHECK (reconciled_at IS NULL OR submitted IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS refill_slices_hold ON usnm_controller.refill_slices (hold);
CREATE INDEX IF NOT EXISTS refill_slices_open ON usnm_controller.refill_slices (id)
  WHERE reconciled_at IS NULL;

-- Jobs of the plan that the BOINC host's checks refused for a reason that trying again can't
-- change. refused_at is the host's time of the last one written down, so reading it twice counts
-- once. tries has only those of a submit step that the worker saw through.
-- stamp is the host's reservation of the job: a page reserved again can get the same job id.
CREATE TABLE IF NOT EXISTS usnm_controller.refill_refusals (
  plan       text NOT NULL CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  job        text NOT NULL,
  reason     text NOT NULL,
  refused_at text NOT NULL,
  stamp      text NOT NULL,
  tries      integer NOT NULL DEFAULT 1 CHECK (tries >= 0),
  next_try   timestamptz NOT NULL,
  last_at    timestamptz NOT NULL DEFAULT now(),
  -- given_up: the host settled the job as failed, for the tick to dead-letter. kept: the host
  -- would not, and the job is an operator's. The worker submits neither again.
  ended      text CHECK (ended IN ('given_up', 'kept')),
  PRIMARY KEY (plan, job)
);

REVOKE ALL ON ALL TABLES IN SCHEMA usnm_controller FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON usnm_controller.refill_plans TO controller_service;
GRANT SELECT, INSERT, UPDATE, DELETE ON usnm_controller.refill_entries,
  usnm_controller.refill_holds, usnm_controller.refill_slices,
  usnm_controller.refill_refusals TO controller_service;

COMMIT;
