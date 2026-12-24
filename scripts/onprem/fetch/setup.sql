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
--   fetch_publisher usnm-ocr-worker publish-fetched --scans-db: reads the scan inventory's
--                   scans table and nothing else (#2351).
\set ON_ERROR_STOP on
-- One transaction: no function is callable before its grants are set, and a run that stops
-- partway leaves nothing behind.
BEGIN;

DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['fetch_service', 'fetch_producer', 'dash_reader', 'fetch_publisher'] LOOP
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

-- Scans we hold and pages we have asked for (#2351). A page is asked of an outside source
-- once, and stored once; a second copy exists only while a BOINC job uses it. A doc id is
-- `<lccn>_<date>_ed-<n>_seq-<n>`. A path is a store's name and a path under that store, so
-- one file has one text whichever host mounts the store, and where.
CREATE TABLE IF NOT EXISTS usnm_fetch.scan_stores (
    name text PRIMARY KEY CHECK (name ~ '^[a-z0-9][a-z0-9-]*$'),
    note text NOT NULL
);

-- One row per page: where its one stored scan is and what it is. A page we know was fetched
-- and since lost (a `.done` marker with no scan) is `lost` and has no path.
CREATE TABLE IF NOT EXISTS usnm_fetch.scans (
    doc_id text PRIMARY KEY CHECK (doc_id ~ '^[a-z0-9]+_[0-9]{4}-[0-9]{2}-[0-9]{2}_ed-[0-9]+_seq-[0-9]+$'),
    batch text NOT NULL CHECK (batch ~ '^[A-Za-z0-9][A-Za-z0-9_]*$'),
    state text NOT NULL CHECK (state IN ('held', 'lost')),
    store text REFERENCES usnm_fetch.scan_stores (name),
    relpath text CHECK (relpath <> '' AND relpath !~ '^/' AND relpath !~ '(^|/)\.\.?(/|$)'
                        AND relpath !~ '//' AND relpath !~ '/$'),
    size bigint CHECK (size > 0),
    sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    format text CHECK (format IN ('jp2', 'tif', 'jpg', 'pdf')),
    -- The URL the bytes came from, and when, as the scan's sidecar says.
    source_url text,
    fetched_at timestamptz,
    recorded_by text NOT NULL CHECK (recorded_by <> ''),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'held') = (store IS NOT NULL AND relpath IS NOT NULL AND size IS NOT NULL)),
    CHECK (state = 'held' OR (store IS NULL AND relpath IS NULL))
);
CREATE INDEX IF NOT EXISTS scans_batch ON usnm_fetch.scans (batch);

-- Every other copy of a page. `boinc_job` copies are made for a job and named for it;
-- `duplicate` copies are ones found by an inventory, each to be compared byte for byte with
-- the page's scan and removed when identical. A removed copy keeps its row.
CREATE TABLE IF NOT EXISTS usnm_fetch.scan_copies (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doc_id text NOT NULL REFERENCES usnm_fetch.scans (doc_id),
    store text NOT NULL REFERENCES usnm_fetch.scan_stores (name),
    relpath text NOT NULL CHECK (relpath <> '' AND relpath !~ '^/' AND relpath !~ '(^|/)\.\.?(/|$)'
                                 AND relpath !~ '//' AND relpath !~ '/$'),
    size bigint NOT NULL CHECK (size > 0),
    sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    purpose text NOT NULL CHECK (purpose IN ('boinc_job', 'duplicate')),
    job text CHECK (job <> ''),
    -- What a byte comparison with the scan found: null until compared.
    compared text CHECK (compared IN ('identical', 'differs')),
    compared_at timestamptz,
    recorded_by text NOT NULL CHECK (recorded_by <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    removed_at timestamptz,
    CHECK ((purpose = 'boinc_job') = (job IS NOT NULL)),
    CHECK ((compared IS NULL) = (compared_at IS NULL))
);
CREATE INDEX IF NOT EXISTS scan_copies_doc ON usnm_fetch.scan_copies (doc_id) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS scan_copies_job ON usnm_fetch.scan_copies (job) WHERE removed_at IS NULL;

-- Every live file, scan or copy, once. The triggers below keep it, after each row is written
-- (so a row an ON CONFLICT skips claims nothing); its key is what stops one file being
-- recorded twice, as two scans, two copies or a scan and a copy, even by transactions
-- running at the same time.
CREATE TABLE IF NOT EXISTS usnm_fetch.scan_files (
    store text NOT NULL REFERENCES usnm_fetch.scan_stores (name),
    relpath text NOT NULL,
    doc_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('scan', 'copy')),
    PRIMARY KEY (store, relpath)
);

CREATE OR REPLACE FUNCTION usnm_fetch.one_role_per_file() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  role text := CASE TG_TABLE_NAME WHEN 'scans' THEN 'scan' ELSE 'copy' END;
  old_live boolean := false;
  new_live boolean;
BEGIN
  IF TG_TABLE_NAME = 'scans' THEN
    new_live := NEW.state = 'held';
    IF TG_OP = 'UPDATE' THEN old_live := OLD.state = 'held'; END IF;
  ELSE
    new_live := NEW.removed_at IS NULL;
    IF TG_OP = 'UPDATE' THEN old_live := OLD.removed_at IS NULL; END IF;
  END IF;
  IF old_live AND NOT (new_live AND NEW.store = OLD.store AND NEW.relpath = OLD.relpath) THEN
    DELETE FROM usnm_fetch.scan_files WHERE store = OLD.store AND relpath = OLD.relpath;
  END IF;
  IF new_live AND NOT (old_live AND NEW.store = OLD.store AND NEW.relpath = OLD.relpath) THEN
    BEGIN
      INSERT INTO usnm_fetch.scan_files (store, relpath, doc_id, role)
      VALUES (NEW.store, NEW.relpath, NEW.doc_id, role);
    EXCEPTION WHEN unique_violation THEN
      RAISE EXCEPTION '% of %: %/% is already recorded as a %', role, NEW.doc_id, NEW.store,
        NEW.relpath, (SELECT f.role || ' of ' || f.doc_id FROM usnm_fetch.scan_files f
                      WHERE f.store = NEW.store AND f.relpath = NEW.relpath)
        USING ERRCODE = 'unique_violation';
    END;
  END IF;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS scans_one_role ON usnm_fetch.scans;
CREATE TRIGGER scans_one_role AFTER INSERT OR UPDATE OF state, store, relpath ON usnm_fetch.scans
    FOR EACH ROW EXECUTE FUNCTION usnm_fetch.one_role_per_file();
DROP TRIGGER IF EXISTS scan_copies_one_role ON usnm_fetch.scan_copies;
CREATE TRIGGER scan_copies_one_role AFTER INSERT OR UPDATE OF store, relpath, removed_at
    ON usnm_fetch.scan_copies FOR EACH ROW EXECUTE FUNCTION usnm_fetch.one_role_per_file();

-- An operator's leave to ask again for a page fetched before whose scan is gone. Each is
-- spent by one request and kept, so who allowed a refetch, and why, stays on record.
CREATE TABLE IF NOT EXISTS usnm_fetch.refetch_grants (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doc_id text NOT NULL REFERENCES usnm_fetch.scans (doc_id),
    granted_by text NOT NULL CHECK (granted_by <> ''),
    reason text NOT NULL CHECK (reason <> ''),
    granted_at timestamptz NOT NULL DEFAULT now(),
    used_at timestamptz,
    used_by text,
    -- When a scan was recorded under the grant; a closed grant allows no more retries.
    closed_at timestamptz,
    CHECK ((used_at IS NULL) = (used_by IS NULL)),
    CHECK (closed_at IS NULL OR used_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS refetch_grants_open ON usnm_fetch.refetch_grants (doc_id)
    WHERE used_at IS NULL;

-- One row per page asked of any outside source, whatever the source. A retry of a failed
-- request is this row again. Nobody writes the table directly: usnm_fetch.begin_request and
-- finish_request do, so the once-only rule holds for every fetch path.
CREATE TABLE IF NOT EXISTS usnm_fetch.page_requests (
    doc_id text PRIMARY KEY CHECK (doc_id ~ '^[a-z0-9]+_[0-9]{4}-[0-9]{2}-[0-9]{2}_ed-[0-9]+_seq-[0-9]+$'),
    batch text NOT NULL CHECK (batch ~ '^[A-Za-z0-9][A-Za-z0-9_]*$'),
    -- The source of the latest attempt (loc-tile, loc-storage, s3-bucket, wayback, ...).
    source text NOT NULL CHECK (source ~ '^[a-z0-9][a-z0-9-]*$'),
    requested_by text NOT NULL CHECK (requested_by <> ''),
    state text NOT NULL CHECK (state IN ('requested', 'fetched', 'failed')),
    attempts integer NOT NULL DEFAULT 1 CHECK (attempts > 0),
    -- The latest attempt: only it may settle the request.
    attempt uuid NOT NULL,
    -- A `requested` row is its attempt's until then; after it, another asker may take it.
    lease_until timestamptz,
    last_error text,
    -- The grant this request runs under when it asks again for a page fetched before; its
    -- retries need no new grant.
    refetch_grant bigint REFERENCES usnm_fetch.refetch_grants (id),
    first_requested_at timestamptz NOT NULL DEFAULT now(),
    last_requested_at timestamptz NOT NULL DEFAULT now(),
    settled_at timestamptz,
    CHECK ((state = 'requested') = (lease_until IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS page_requests_open ON usnm_fetch.page_requests (lease_until)
    WHERE state = 'requested';

-- Ask before sending anything for a page. `status` is 'go' when the caller may send now,
-- having taken the page's request as `attempt` (pass it to finish_request); otherwise why
-- not: 'held' (we have the scan), 'in_flight' (another attempt's lease is live), 'fetched' or
-- 'lost' (fetched before; only an operator's allow_refetch reopens it) or 'exhausted' (it
-- failed max_attempts times). Calls for one page take turns.
DROP FUNCTION IF EXISTS usnm_fetch.begin_request(text, text, text, text, interval, integer);
CREATE FUNCTION usnm_fetch.begin_request(the_doc text, the_batch text, the_source text,
    asker text, lease interval DEFAULT '30 minutes', max_attempts integer DEFAULT 5,
    OUT status text, OUT attempt uuid)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  r usnm_fetch.page_requests;
  have_row boolean;
  lost boolean;
  grant_id bigint;
BEGIN
  IF lease IS NULL OR lease <= interval '0' THEN
    RAISE EXCEPTION 'lease must be positive';
  END IF;
  IF coalesce(asker, '') = '' THEN
    RAISE EXCEPTION 'begin_request needs an asker';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('usnm_fetch.page_requests:' || the_doc, 0));
  IF EXISTS (SELECT FROM usnm_fetch.scans WHERE doc_id = the_doc AND state = 'held') THEN
    status := 'held';
    RETURN;
  END IF;
  SELECT * INTO r FROM usnm_fetch.page_requests WHERE doc_id = the_doc FOR UPDATE;
  have_row := FOUND;
  IF have_row AND r.state = 'requested' AND r.lease_until > now() THEN
    status := 'in_flight';
    RETURN;
  END IF;
  -- A page known to be lost was fetched before, whether or not that request was recorded.
  lost := EXISTS (SELECT FROM usnm_fetch.scans WHERE doc_id = the_doc AND state = 'lost');
  attempt := gen_random_uuid();
  IF lost OR (have_row AND r.state = 'fetched') THEN
    -- Fetched before: an operator's unspent grant starts a new run of attempts.
    UPDATE usnm_fetch.refetch_grants SET used_at = now(), used_by = asker
    WHERE doc_id = the_doc AND used_at IS NULL
    RETURNING id INTO grant_id;
    IF grant_id IS NOT NULL THEN
      INSERT INTO usnm_fetch.page_requests (doc_id, batch, source, requested_by, state, attempt,
          lease_until, refetch_grant)
      VALUES (the_doc, the_batch, the_source, asker, 'requested', attempt, now() + lease, grant_id)
      ON CONFLICT (doc_id) DO UPDATE
      SET source = EXCLUDED.source, requested_by = EXCLUDED.requested_by, state = 'requested',
          attempt = EXCLUDED.attempt, lease_until = EXCLUDED.lease_until, attempts = 1,
          refetch_grant = EXCLUDED.refetch_grant, last_error = NULL, last_requested_at = now(),
          settled_at = NULL;
      status := 'go';
      RETURN;
    END IF;
    -- No new grant: only a request still running under an open grant may try again.
    IF NOT (have_row AND r.state <> 'fetched' AND EXISTS (
        SELECT FROM usnm_fetch.refetch_grants
        WHERE id = r.refetch_grant AND closed_at IS NULL)) THEN
      attempt := NULL;
      status := CASE WHEN lost THEN 'lost' ELSE 'fetched' END;
      RETURN;
    END IF;
  END IF;
  IF NOT have_row THEN
    INSERT INTO usnm_fetch.page_requests (doc_id, batch, source, requested_by, state, attempt,
        lease_until)
    VALUES (the_doc, the_batch, the_source, asker, 'requested', attempt, now() + lease);
  ELSE
    -- A retry of a request not yet fetched, or of a refetch under an open grant.
    IF r.attempts >= max_attempts THEN
      attempt := NULL;
      status := 'exhausted';
      RETURN;
    END IF;
    UPDATE usnm_fetch.page_requests
    SET source = the_source, requested_by = asker, state = 'requested', attempt = begin_request.attempt,
        lease_until = now() + lease, attempts = attempts + 1, last_requested_at = now(),
        settled_at = NULL
    WHERE doc_id = the_doc;
  END IF;
  status := 'go';
END $$;

-- Settle a request as the attempt begin_request gave. A fetched page is recorded with
-- record_scan first; settling it `fetched` without a held scan is refused, so no request is
-- lost track of. Returns false when the attempt no longer holds the request (its lease ran
-- out and another attempt took it), so a late answer can't settle a newer attempt.
DROP FUNCTION IF EXISTS usnm_fetch.finish_request(text, text, boolean, text);
CREATE OR REPLACE FUNCTION usnm_fetch.finish_request(the_doc text, the_attempt uuid, ok boolean,
    error text DEFAULT NULL) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF ok AND NOT EXISTS (SELECT FROM usnm_fetch.scans WHERE doc_id = the_doc AND state = 'held') THEN
    RAISE EXCEPTION 'request %: no scan recorded; call record_scan first', the_doc;
  END IF;
  UPDATE usnm_fetch.page_requests
  SET state = CASE WHEN ok THEN 'fetched' ELSE 'failed' END, lease_until = NULL,
      last_error = CASE WHEN ok THEN NULL ELSE error END, settled_at = now()
  WHERE doc_id = the_doc AND attempt = the_attempt AND state = 'requested';
  RETURN FOUND;
END $$;

-- Record a page's scan where it was written. A page has one scan: recording a second path
-- for a held page is refused, also when two calls race to record the page first.
CREATE OR REPLACE FUNCTION usnm_fetch.record_scan(the_doc text, the_batch text, the_store text,
    the_relpath text, the_size bigint, the_sha256 text, the_format text, the_source_url text,
    the_fetched_at timestamptz, who text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE r usnm_fetch.scans;
BEGIN
  -- begin_request's per-page lock, so a request can't swap its grant between the scan
  -- landing and the grant being closed below.
  PERFORM pg_advisory_xact_lock(hashtextextended('usnm_fetch.page_requests:' || the_doc, 0));
  INSERT INTO usnm_fetch.scans (doc_id, batch, state, store, relpath, size, sha256, format,
      source_url, fetched_at, recorded_by)
  VALUES (the_doc, the_batch, 'held', the_store, the_relpath, the_size, the_sha256, the_format,
      the_source_url, the_fetched_at, who)
  ON CONFLICT (doc_id) DO UPDATE
  SET state = 'held', store = EXCLUDED.store, relpath = EXCLUDED.relpath, size = EXCLUDED.size,
      sha256 = EXCLUDED.sha256, format = EXCLUDED.format, source_url = EXCLUDED.source_url,
      fetched_at = EXCLUDED.fetched_at, recorded_by = EXCLUDED.recorded_by, updated_at = now()
  WHERE scans.state = 'lost';
  IF FOUND THEN
    -- The refetch this scan came from is done, whether or not its request is settled, and a
    -- grant given meanwhile is retired unspent: a later loss needs its own grant.
    UPDATE usnm_fetch.refetch_grants g SET closed_at = now()
    FROM usnm_fetch.page_requests p
    WHERE p.doc_id = the_doc AND g.id = p.refetch_grant AND g.closed_at IS NULL;
    UPDATE usnm_fetch.refetch_grants SET used_at = now(), used_by = 'retired by record_scan: ' || who,
        closed_at = now()
    WHERE doc_id = the_doc AND used_at IS NULL;
    RETURN;
  END IF;
  -- The page is held already (the conflict locked its row, so this reads the winner).
  SELECT * INTO r FROM usnm_fetch.scans WHERE doc_id = the_doc;
  IF r.store = the_store AND r.relpath = the_relpath THEN
    RETURN;
  END IF;
  RAISE EXCEPTION 'scan %: already held at %/%', the_doc, r.store, r.relpath;
END $$;

-- Record that a page's scan is now at another path of its store: a scan promoted from the
-- buffer to the kept set is one file with two names, and the buffer's may be removed. Only a
-- scan held at the old path moves, and only to a file of its size and SHA-256, so a late call
-- can't undo a newer path or point the page at other bytes. Returns whether the page is held
-- at the new path. The old name of a hard link is no copy, but where the promotion had to copy
-- the bytes, the caller gives the size of the file still there (`old_copy_size`, else null)
-- and it is recorded as a `duplicate`, with no SHA-256: nobody has read it again.
CREATE OR REPLACE FUNCTION usnm_fetch.move_scan(the_doc text, the_store text, from_relpath text,
    to_relpath text, the_size bigint, the_sha256 text, old_copy_size bigint, who text) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  PERFORM FROM usnm_fetch.scans
  WHERE doc_id = the_doc AND state = 'held' AND store = the_store AND relpath = from_relpath
    AND size = the_size AND coalesce(sha256, the_sha256) = the_sha256
  FOR UPDATE;
  IF NOT FOUND THEN
    RETURN EXISTS (SELECT FROM usnm_fetch.scans
      WHERE doc_id = the_doc AND state = 'held' AND store = the_store AND relpath = to_relpath
        AND size = the_size AND sha256 = the_sha256);
  END IF;
  -- An inventory may have found the new file first and recorded it as a duplicate of the old
  -- one. It is the scan now, so that row is closed. Any other claim on the path refuses the move.
  UPDATE usnm_fetch.scan_copies SET removed_at = now()
  WHERE doc_id = the_doc AND store = the_store AND relpath = to_relpath AND removed_at IS NULL
    AND purpose = 'duplicate' AND size = the_size AND coalesce(sha256, the_sha256) = the_sha256;
  -- A scan recorded with no SHA-256 takes the one its file now has.
  UPDATE usnm_fetch.scans SET relpath = to_relpath, sha256 = the_sha256, updated_at = now()
  WHERE doc_id = the_doc;
  IF old_copy_size IS NOT NULL THEN
    INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
    VALUES (the_doc, the_store, from_relpath, old_copy_size, 'duplicate', who);
  END IF;
  RETURN true;
END $$;

-- Let a lost page be asked for again: its scan is gone. Only an operator does this; the
-- grant is kept with who gave it and why, and is spent by the next request for the page,
-- which starts a new run of attempts. A scan recorded under it closes it.
-- Returns false when the page isn't recorded as lost.
CREATE OR REPLACE FUNCTION usnm_fetch.allow_refetch(the_doc text, operator text, reason text)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE page_state text;
BEGIN
  IF coalesce(operator, '') = '' OR coalesce(reason, '') = '' THEN
    RAISE EXCEPTION 'allow_refetch needs an operator and a reason';
  END IF;
  -- Lock the page's row so a record_scan can't land between this check and the grant.
  SELECT state INTO page_state FROM usnm_fetch.scans WHERE doc_id = the_doc FOR UPDATE;
  IF page_state = 'held' THEN
    RAISE EXCEPTION 'scan % is held; nothing to fetch again', the_doc;
  END IF;
  IF page_state IS DISTINCT FROM 'lost' THEN
    RETURN false;
  END IF;
  INSERT INTO usnm_fetch.refetch_grants (doc_id, granted_by, reason)
  VALUES (the_doc, operator, reason)
  ON CONFLICT (doc_id) WHERE used_at IS NULL DO NOTHING;
  RETURN true;
END $$;

INSERT INTO usnm_fetch.scan_stores (name, note) VALUES
    ('ocr-scans', 'the scan pool: keep/ and buffer/ (cold/ocr-scans)'),
    ('handoff-scans', 'scans handed to BOINC jobs (tank/handoff-scans)'),
    ('boinc-bulk-handoff', 'bulk BOINC hand-off copies (tank/boinc-bulk/handoff-scans)')
ON CONFLICT (name) DO NOTHING;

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
REVOKE ALL ON ALL TABLES IN SCHEMA usnm_fetch
    FROM fetch_service, fetch_producer, dash_reader, fetch_publisher;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA usnm_fetch
    FROM fetch_service, fetch_producer, dash_reader, fetch_publisher;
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
-- fetch_publisher lists the held scans for the seeder; it reads that one table only.
GRANT USAGE ON SCHEMA usnm_fetch TO fetch_publisher;
GRANT SELECT ON usnm_fetch.scans TO fetch_publisher;
-- The scan inventory (#2351) is written only through its functions; the tables themselves
-- are read-only to every role.
REVOKE ALL ON FUNCTION usnm_fetch.begin_request(text, text, text, text, interval, integer),
    usnm_fetch.finish_request(text, uuid, boolean, text),
    usnm_fetch.record_scan(text, text, text, text, bigint, text, text, text, timestamptz, text),
    usnm_fetch.move_scan(text, text, text, text, bigint, text, bigint, text),
    usnm_fetch.allow_refetch(text, text, text), usnm_fetch.one_role_per_file() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION usnm_fetch.begin_request(text, text, text, text, interval, integer),
    usnm_fetch.finish_request(text, uuid, boolean, text),
    usnm_fetch.record_scan(text, text, text, text, bigint, text, text, text, timestamptz, text),
    usnm_fetch.move_scan(text, text, text, text, bigint, text, bigint, text)
    TO fetch_service;

COMMIT;
