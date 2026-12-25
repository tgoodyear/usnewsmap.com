-- The BOINC controller's job table and reservation ledger
-- (docs/boinc/server/controller-workers-design.md, stages 2 and 3), in the queue database beside
-- pgmq, so that a later stage can claim pages and reserve room in one transaction. Run as the database's
-- owner; safe to run again.
--
-- Role: controller_service, the Rust scheduler and its workers (crates/usnm-controller). It logs
-- in only with a client certificate whose CN is the role.
--
-- A row in `jobs` is a hint ("plan P may need a refill"), never an order: the journals stay the
-- record of truth, and the scheduler rebuilds it. The ledger's tables, from `ledger` on, are
-- safety state: after the database was restored from a backup, or to fill them the first time,
-- run `usnm-controller restore`. Until then `ledger` is closed and no worker starts.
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

-- One row, which every ledger transaction locks first: what the ledger is used for.
CREATE TABLE IF NOT EXISTS usnm_controller.ledger (
  one_row boolean PRIMARY KEY DEFAULT true CHECK (one_row),
  -- shadow: reservations are recorded and hold no room. live: they do.
  mode       text NOT NULL DEFAULT 'closed' CHECK (mode IN ('closed', 'shadow', 'live')),
  -- Raised when the ledger is closed for a restore, never below the clock (microseconds since 1970).
  -- Lease generations go on from it, so none that a lost copy of this database gave out is given
  -- out again.
  restore_no bigint NOT NULL DEFAULT 0,
  -- What tells this table from a restored copy of it: the cluster, its timeline and the table's
  -- own number (`ledger::CLUSTER`). A database that was restored from its write-ahead log, loaded
  -- from a dump or failed over differs, and counts as closed.
  cluster    text,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (mode = 'closed' OR cluster IS NOT NULL)
);
INSERT INTO usnm_controller.ledger DEFAULT VALUES ON CONFLICT DO NOTHING;

-- One row, which every plan locks before it reads, checks or changes room. event_no counts
-- reservations, settlements, page owners taken and new lease generations.
CREATE TABLE IF NOT EXISTS usnm_controller.room_lock (
  one_row boolean PRIMARY KEY DEFAULT true CHECK (one_row),
  event_no bigint NOT NULL DEFAULT 0
);
INSERT INTO usnm_controller.room_lock DEFAULT VALUES ON CONFLICT DO NOTHING;

-- Who may work on a plan. The generation is raised before a new holder starts; every write
-- locks the row FOR SHARE and compares it.
CREATE TABLE IF NOT EXISTS usnm_controller.plan_leases (
  plan       text PRIMARY KEY CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  generation bigint NOT NULL CHECK (generation > 0),
  holder     text,
  expires_at timestamptz,
  taken_at   timestamptz NOT NULL DEFAULT now(),
  CHECK ((holder IS NULL) = (expires_at IS NULL))
);

-- The workers that work under a lease now. It is not released while one does.
CREATE TABLE IF NOT EXISTS usnm_controller.lease_workers (
  plan       text NOT NULL REFERENCES usnm_controller.plan_leases,
  worker     text NOT NULL CHECK (length(worker) BETWEEN 1 AND 100),
  generation bigint NOT NULL,
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (plan, worker)
);

CREATE TABLE IF NOT EXISTS usnm_controller.reservations (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  plan       text NOT NULL CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  -- 0 for one that a restore rebuilt.
  generation bigint NOT NULL,
  worker     text NOT NULL,
  note       text NOT NULL DEFAULT '',
  event_no   bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reservations_created ON usnm_controller.reservations (created_at);

-- What a reservation takes of each capped resource. `open` holds room. `counted` was seen by an
-- inventory, and still holds room against an inventory whose ticket is older than event_no.
-- `unused` was given back. `shadow` and `refused` are records of the shadow mode.
CREATE TABLE IF NOT EXISTS usnm_controller.room_charges (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  reservation bigint NOT NULL REFERENCES usnm_controller.reservations ON DELETE CASCADE,
  resource    text NOT NULL CHECK (resource ~ '^(workunits|journals|host:[0-9]{1,18})$'),
  units       bigint NOT NULL CHECK (units > 0),
  state       text NOT NULL CHECK (state IN ('open', 'counted', 'unused', 'shadow', 'refused')),
  event_no    bigint,
  ended_at    timestamptz,
  CHECK ((state = 'open') = (ended_at IS NULL)),
  CHECK (state <> 'counted' OR event_no IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS room_charges_one_open
  ON usnm_controller.room_charges (reservation, resource) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS room_charges_counted
  ON usnm_controller.room_charges (event_no) WHERE state = 'counted';
CREATE INDEX IF NOT EXISTS room_charges_reservation ON usnm_controller.room_charges (reservation);

-- The plan that may export a page: one row a page, whichever plan.
CREATE TABLE IF NOT EXISTS usnm_controller.page_owners (
  page       text PRIMARY KEY CHECK (length(page) BETWEEN 1 AND 300),
  plan       text NOT NULL CHECK (plan ~ '^[A-Za-z0-9_-]{1,80}$'),
  generation bigint NOT NULL,
  taken_at   timestamptz NOT NULL DEFAULT now()
);

REVOKE ALL ON ALL TABLES IN SCHEMA usnm_controller FROM PUBLIC;
GRANT USAGE ON SCHEMA usnm_controller TO controller_service;
-- DELETE on jobs only: the scheduler removes hints that ended two weeks ago.
GRANT SELECT, INSERT, UPDATE, DELETE ON usnm_controller.jobs TO controller_service;
GRANT SELECT, INSERT, UPDATE ON usnm_controller.low_periods TO controller_service;
-- The two one-row tables and the plans' generations are never deleted: that would forget them.
GRANT SELECT, UPDATE ON usnm_controller.ledger, usnm_controller.room_lock TO controller_service;
GRANT SELECT, INSERT, UPDATE ON usnm_controller.plan_leases TO controller_service;
GRANT SELECT, INSERT, UPDATE, DELETE ON usnm_controller.lease_workers, usnm_controller.reservations,
  usnm_controller.room_charges, usnm_controller.page_owners TO controller_service;

COMMIT;
