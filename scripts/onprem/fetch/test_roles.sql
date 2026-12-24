-- Checks setup.sql's roles (#1413): each may do what setup.sql's header says and nothing else
-- on the fetch tables. Run as postgres in the fetch database (../queue/ci-fixture.sh does);
-- fails on the first mismatch.
DO $$
DECLARE
  want record;
  got boolean;
BEGIN
  FOR want IN
    SELECT * FROM (VALUES
      -- role, table, privilege, expected
      ('fetch_service', 'usnm_fetch.jobs', 'SELECT', true),
      ('fetch_service', 'usnm_fetch.jobs', 'UPDATE', true),
      ('fetch_service', 'usnm_fetch.jobs', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.jobs', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.budgets', 'INSERT', true),
      ('fetch_service', 'usnm_fetch.budgets', 'UPDATE', true),
      ('fetch_service', 'usnm_fetch.budgets', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.budget_stamps', 'UPDATE', true),
      ('fetch_service', 'usnm_fetch.daily_bytes', 'UPDATE', true),
      ('fetch_service', 'usnm_fetch.daily_bytes', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.checksum_failures', 'INSERT', true),
      ('fetch_service', 'usnm_fetch.checksum_failures', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.held_back', 'DELETE', true),
      ('fetch_service', 'usnm_fetch.runs', 'UPDATE', true),
      ('fetch_producer', 'usnm_fetch.jobs', 'SELECT', true),
      ('fetch_producer', 'usnm_fetch.jobs', 'INSERT', false),
      ('fetch_producer', 'usnm_fetch.jobs', 'UPDATE', false),
      ('fetch_producer', 'usnm_fetch.jobs', 'DELETE', false),
      ('fetch_producer', 'usnm_fetch.budgets', 'UPDATE', false),
      ('fetch_producer', 'usnm_fetch.daily_bytes', 'INSERT', false),
      ('fetch_producer', 'usnm_fetch.daily_bytes', 'UPDATE', false),
      ('fetch_producer', 'usnm_fetch.checksum_failures', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.jobs', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.jobs', 'INSERT', false),
      ('dash_reader', 'usnm_fetch.jobs', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.budgets', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.budgets', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.daily_bytes', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.daily_bytes', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.runs', 'SELECT', true),
      -- The scan inventory (#2351) is written only through its functions.
      ('fetch_service', 'usnm_fetch.scans', 'SELECT', true),
      ('fetch_service', 'usnm_fetch.scans', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.scans', 'UPDATE', false),
      ('fetch_service', 'usnm_fetch.scans', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.scan_copies', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.scan_copies', 'UPDATE', false),
      ('fetch_service', 'usnm_fetch.page_requests', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.page_requests', 'UPDATE', false),
      ('fetch_service', 'usnm_fetch.page_requests', 'DELETE', false),
      ('fetch_producer', 'usnm_fetch.page_requests', 'INSERT', false),
      ('fetch_producer', 'usnm_fetch.scans', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.scans', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.scan_copies', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.page_requests', 'SELECT', true),
      ('fetch_service', 'usnm_fetch.scan_files', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.scan_files', 'DELETE', false),
      ('fetch_service', 'usnm_fetch.refetch_grants', 'INSERT', false),
      ('fetch_service', 'usnm_fetch.refetch_grants', 'UPDATE', false),
      ('dash_reader', 'usnm_fetch.refetch_grants', 'SELECT', true),
      ('dash_reader', 'usnm_fetch.page_requests', 'UPDATE', false),
      -- The publisher reads the scans table and nothing else.
      ('fetch_publisher', 'usnm_fetch.scans', 'SELECT', true),
      ('fetch_publisher', 'usnm_fetch.scans', 'INSERT', false),
      ('fetch_publisher', 'usnm_fetch.scans', 'UPDATE', false),
      ('fetch_publisher', 'usnm_fetch.scans', 'DELETE', false),
      ('fetch_publisher', 'usnm_fetch.scan_copies', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.scan_files', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.page_requests', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.refetch_grants', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.scan_stores', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.jobs', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.budgets', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.daily_bytes', 'SELECT', false),
      ('fetch_publisher', 'usnm_fetch.runs', 'SELECT', false)
    ) AS t(role, tbl, priv, expected)
  LOOP
    got := has_table_privilege(want.role, want.tbl, want.priv);
    IF got IS DISTINCT FROM want.expected THEN
      RAISE EXCEPTION '% % on %: % (expected %)', want.role, want.tbl, want.priv, got, want.expected;
    END IF;
  END LOOP;
  -- A producer adds a job by what it asks for only; state, claims and results aren't its to write.
  FOR want IN
    SELECT * FROM (VALUES
      ('queue', 'INSERT', true), ('name', 'INSERT', true), ('size', 'INSERT', true),
      ('sha256', 'INSERT', true), ('dest', 'INSERT', true), ('sources', 'INSERT', true),
      ('priority', 'INSERT', true), ('requested_by', 'INSERT', true), ('batch', 'INSERT', true),
      ('max_attempts', 'INSERT', true),
      ('state', 'INSERT', false), ('attempts', 'INSERT', false), ('not_before', 'INSERT', false),
      ('claimed_by', 'INSERT', false), ('claimed_at', 'INSERT', false),
      ('claim_expires', 'INSERT', false), ('claim_no', 'INSERT', false),
      ('last_error', 'INSERT', false),
      ('source', 'INSERT', false), ('got_sha256', 'INSERT', false),
      ('state', 'UPDATE', false), ('attempts', 'UPDATE', false), ('not_before', 'UPDATE', false),
      ('claimed_by', 'UPDATE', false), ('claim_expires', 'UPDATE', false),
      ('priority', 'UPDATE', false), ('sources', 'UPDATE', false), ('dest', 'UPDATE', false),
      ('got_sha256', 'UPDATE', false)
    ) AS t(col, priv, expected)
  LOOP
    got := has_column_privilege('fetch_producer', 'usnm_fetch.jobs', want.col, want.priv);
    IF got IS DISTINCT FROM want.expected THEN
      RAISE EXCEPTION 'fetch_producer % on jobs.%: % (expected %)', want.priv, want.col, got, want.expected;
    END IF;
  END LOOP;
  -- Only the fetcher asks for pages and records scans; only an operator allows a refetch.
  FOR want IN
    SELECT * FROM (VALUES
      ('fetch_service', 'usnm_fetch.begin_request(text, text, text, text, interval, integer)', true),
      ('fetch_service', 'usnm_fetch.finish_request(text, uuid, boolean, text)', true),
      ('fetch_service', 'usnm_fetch.record_scan(text, text, text, text, bigint, text, text, text, timestamptz, text)', true),
      ('fetch_service', 'usnm_fetch.move_scan(text, text, text, text, bigint, text, boolean, text)', true),
      ('fetch_producer', 'usnm_fetch.move_scan(text, text, text, text, bigint, text, boolean, text)', false),
      ('dash_reader', 'usnm_fetch.move_scan(text, text, text, text, bigint, text, boolean, text)', false),
      ('fetch_publisher', 'usnm_fetch.move_scan(text, text, text, text, bigint, text, boolean, text)', false),
      ('fetch_service', 'usnm_fetch.allow_refetch(text, text, text)', false),
      ('fetch_producer', 'usnm_fetch.begin_request(text, text, text, text, interval, integer)', false),
      ('fetch_producer', 'usnm_fetch.allow_refetch(text, text, text)', false),
      ('dash_reader', 'usnm_fetch.record_scan(text, text, text, text, bigint, text, text, text, timestamptz, text)', false),
      ('dash_reader', 'usnm_fetch.allow_refetch(text, text, text)', false),
      ('fetch_publisher', 'usnm_fetch.record_scan(text, text, text, text, bigint, text, text, text, timestamptz, text)', false),
      ('fetch_publisher', 'usnm_fetch.begin_request(text, text, text, text, interval, integer)', false),
      ('fetch_publisher', 'usnm_fetch.allow_refetch(text, text, text)', false),
      ('fetch_publisher', 'usnm_fetch.requeue(text, text)', false)
    ) AS t(role, fn, expected)
  LOOP
    got := has_function_privilege(want.role, want.fn, 'EXECUTE');
    IF got IS DISTINCT FROM want.expected THEN
      RAISE EXCEPTION '% EXECUTE on %: % (expected %)', want.role, want.fn, got, want.expected;
    END IF;
  END LOOP;
  -- Putting an exhausted job back is the producer's alone, and only through the function.
  IF NOT has_function_privilege('fetch_producer', 'usnm_fetch.requeue(text, text)', 'EXECUTE') THEN
    RAISE EXCEPTION 'fetch_producer can''t requeue a job';
  END IF;
  IF has_function_privilege('fetch_service', 'usnm_fetch.requeue(text, text)', 'EXECUTE')
     OR has_function_privilege('dash_reader', 'usnm_fetch.requeue(text, text)', 'EXECUTE') THEN
    RAISE EXCEPTION 'a role other than fetch_producer may requeue a job';
  END IF;
  -- Nor any table added later: every privilege on every other table is checked.
  FOR want IN
    SELECT c.oid::regclass::text AS tbl, p.priv
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
        'TRIGGER']) AS p(priv)
    WHERE n.nspname = 'usnm_fetch' AND c.relkind IN ('r', 'p', 'v', 'm')
      AND (c.relname <> 'scans' OR p.priv <> 'SELECT')
  LOOP
    IF has_table_privilege('fetch_publisher', want.tbl, want.priv) THEN
      RAISE EXCEPTION 'fetch_publisher % on %: true (expected false)', want.priv, want.tbl;
    END IF;
  END LOOP;
  IF has_database_privilege('fetch_service', current_database(), 'CREATE')
     OR has_schema_privilege('fetch_producer', 'usnm_fetch', 'CREATE')
     OR has_schema_privilege('fetch_publisher', 'usnm_fetch', 'CREATE') THEN
    RAISE EXCEPTION 'a fetch role may create objects';
  END IF;
END $$;
