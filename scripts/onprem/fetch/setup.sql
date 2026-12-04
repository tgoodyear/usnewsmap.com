-- The fetch queue's state in PostgreSQL (#1413): jobs and per-file state, each host policy's
-- request budget and daily byte count, and each queue's progress. Run as the database owner
-- in the database the fetch service uses; safe to run again:
--
--   psql -v ON_ERROR_STOP=1 -d <database> -f setup.sql
--
-- Every role logs in only with a client certificate whose CN is the role, as the queue
-- database's roles do (../queue/setup.sql); none has a password.
--   fetch_service   the fetcher: claims and settles jobs, keeps budgets, byte counts and status.
--   fetch_producer  whoever asks for files: adds jobs, reads their state, and puts an
--                   exhausted job back in the queue with usnm_fetch.requeue.
--   dash_reader     dashboards and alert checks: reads everything, changes nothing.
\set ON_ERROR_STOP on

DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['fetch_service', 'fetch_producer', 'dash_reader'] LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I LOGIN', r);
    END IF;
    EXECUTE format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD NULL', r);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), r);
  END LOOP;
END $$;

CREATE SCHEMA IF NOT EXISTS usnm_fetch;
REVOKE ALL ON SCHEMA usnm_fetch FROM PUBLIC;

-- One row per wanted file. `queue` names the set of jobs one service instance works through;
-- a destination is asked for once per queue. `sources` is a JSON array of URLs in preference
-- order, all for the same bytes. `sha256` is null for a file no catalogue lists; `size` is
-- then the most it may be. `dest` is an absolute path with no `.`, `..`, doubled `/` or
-- closing `/` in it, so one file has one text; a fetcher writes only under the destination
-- roots it was started with, whatever a job asks for. A claim is its fetcher's until
-- `claim_expires`, which the fetcher moves on by its own lease each time it renews.
-- `claim_no` goes up by one at every claim: a pass renews and settles only the claim whose
-- number it was given, so a later claim of the job, under any name, is never taken for it.
CREATE TABLE IF NOT EXISTS usnm_fetch.jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    queue text NOT NULL,
    name text NOT NULL CHECK (name <> '' AND name !~ '[/\\]' AND name !~ '^\.'),
    size bigint NOT NULL CHECK (size >= 0),
    sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    dest text NOT NULL CHECK (dest ~ '^/' AND dest !~ '/\.\.?(/|$)' AND dest !~ '//' AND dest !~ '/$'),
    -- A list of URLs: an array with at least one element, every element a string.
    sources jsonb NOT NULL CHECK (
        jsonb_typeof(sources) = 'array'
        AND jsonb_array_length(sources) > 0
        AND NOT jsonb_path_exists(sources, 'strict $[*] ? (@.type() != "string")')
    ),
    priority integer NOT NULL DEFAULT 0,
    requested_by text NOT NULL CHECK (requested_by <> ''),
    batch text,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'claimed', 'done', 'exhausted')),
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    not_before timestamptz NOT NULL DEFAULT now(),
    claimed_by text,
    claimed_at timestamptz,
    claim_expires timestamptz,
    claim_no bigint NOT NULL DEFAULT 0,
    last_error text,
    -- What a finished job got: the URL it came from, bytes over the network, and the file's
    -- size and SHA-256.
    source text,
    bytes bigint,
    got_size bigint,
    got_sha256 text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'claimed') = (claim_expires IS NOT NULL)),
    UNIQUE (queue, dest),
    -- The name is also the name of the partial download.
    UNIQUE (queue, name)
);
CREATE INDEX IF NOT EXISTS jobs_open ON usnm_fetch.jobs (queue, priority DESC, id)
    WHERE state IN ('queued', 'claimed');
CREATE INDEX IF NOT EXISTS jobs_batch ON usnm_fetch.jobs (queue, batch) WHERE batch IS NOT NULL;

-- Downloads whose size or SHA-256 was wrong. A run can refuse to start while too many are
-- uncleared; clearing one is an operator's decision.
CREATE TABLE IF NOT EXISTS usnm_fetch.checksum_failures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    queue text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    name text NOT NULL,
    detail text NOT NULL,
    cleared_at timestamptz
);
CREATE INDEX IF NOT EXISTS checksum_failures_open ON usnm_fetch.checksum_failures (queue)
    WHERE cleared_at IS NULL;

-- Files a preferred source can't be used for (absent-from-mirror, sha256-differs).
CREATE TABLE IF NOT EXISTS usnm_fetch.held_back (
    queue text NOT NULL,
    name text NOT NULL,
    reason text NOT NULL,
    size bigint NOT NULL,
    sha256 text NOT NULL,
    page_count bigint NOT NULL,
    PRIMARY KEY (queue, name)
);

-- Each queue's latest run: the status the fetcher also writes to its status file.
CREATE TABLE IF NOT EXISTS usnm_fetch.runs (
    queue text PRIMARY KEY,
    owner text NOT NULL,
    status jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One request budget per egress address and host policy: the pacer's state (next slot, hold,
-- slow-down, generation) as the state file held it. `version` makes each change conditional
-- on the state it was computed from.
CREATE TABLE IF NOT EXISTS usnm_fetch.budgets (
    egress text NOT NULL,
    policy text NOT NULL,
    state jsonb NOT NULL,
    version bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (egress, policy)
);

-- When each user of a budget last sent, in ms since the epoch, so a restarted run keeps its gap.
CREATE TABLE IF NOT EXISTS usnm_fetch.budget_stamps (
    egress text NOT NULL,
    policy text NOT NULL,
    who text NOT NULL,
    sent_ms bigint NOT NULL,
    PRIMARY KEY (egress, policy, who)
);

-- Bytes taken under a host policy, by UTC day (YYYY-MM-DD), for its daily byte budget.
CREATE TABLE IF NOT EXISTS usnm_fetch.daily_bytes (
    egress text NOT NULL,
    policy text NOT NULL,
    day text NOT NULL CHECK (day ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
    bytes bigint NOT NULL CHECK (bytes >= 0),
    PRIMARY KEY (egress, policy, day)
);

-- Put an exhausted job back in the queue with its tries to spend again. Nothing else about
-- a job's state is a producer's to change: a claimed job stays its fetcher's.
CREATE OR REPLACE FUNCTION usnm_fetch.requeue(the_queue text, the_name text) RETURNS boolean
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  WITH put_back AS (
    UPDATE usnm_fetch.jobs SET state = 'queued', attempts = 0, not_before = now(), updated_at = now()
    WHERE queue = the_queue AND name = the_name AND state = 'exhausted'
    RETURNING id)
  SELECT EXISTS (SELECT FROM put_back)
$$;
REVOKE ALL ON FUNCTION usnm_fetch.requeue(text, text) FROM PUBLIC;

-- Grants start from nothing, so a role keeps no privilege an earlier version of this file gave it.
REVOKE ALL ON ALL TABLES IN SCHEMA usnm_fetch FROM fetch_service, fetch_producer, dash_reader;
GRANT USAGE ON SCHEMA usnm_fetch TO fetch_service, fetch_producer, dash_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA usnm_fetch TO fetch_service, fetch_producer, dash_reader;
-- fetch_service settles jobs but never adds or removes one.
GRANT UPDATE ON usnm_fetch.jobs TO fetch_service;
GRANT INSERT, UPDATE ON usnm_fetch.checksum_failures, usnm_fetch.runs, usnm_fetch.budgets,
    usnm_fetch.budget_stamps, usnm_fetch.daily_bytes TO fetch_service;
GRANT INSERT, UPDATE, DELETE ON usnm_fetch.held_back TO fetch_service;
-- fetch_producer adds jobs, giving only what a job asks for: state, claims and results are
-- never a producer's to write. It changes a job only through usnm_fetch.requeue.
GRANT INSERT (queue, name, size, sha256, dest, sources, priority, requested_by, batch, max_attempts)
    ON usnm_fetch.jobs TO fetch_producer;
GRANT EXECUTE ON FUNCTION usnm_fetch.requeue(text, text) TO fetch_producer;
