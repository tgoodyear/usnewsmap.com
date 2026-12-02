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
      ('fetch_producer', 'usnm_fetch.jobs', 'INSERT', true),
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
      ('dash_reader', 'usnm_fetch.runs', 'SELECT', true)
    ) AS t(role, tbl, priv, expected)
  LOOP
    got := has_table_privilege(want.role, want.tbl, want.priv);
    IF got IS DISTINCT FROM want.expected THEN
      RAISE EXCEPTION '% % on %: % (expected %)', want.role, want.tbl, want.priv, got, want.expected;
    END IF;
  END LOOP;
  -- A producer may put a job back in the queue, but not rewrite what it asks for or what it got.
  IF NOT has_column_privilege('fetch_producer', 'usnm_fetch.jobs', 'state', 'UPDATE') THEN
    RAISE EXCEPTION 'fetch_producer can''t requeue a job';
  END IF;
  IF has_column_privilege('fetch_producer', 'usnm_fetch.jobs', 'sources', 'UPDATE')
     OR has_column_privilege('fetch_producer', 'usnm_fetch.jobs', 'got_sha256', 'UPDATE') THEN
    RAISE EXCEPTION 'fetch_producer may rewrite a job''s sources or result';
  END IF;
  IF has_database_privilege('fetch_service', current_database(), 'CREATE')
     OR has_schema_privilege('fetch_producer', 'usnm_fetch', 'CREATE') THEN
    RAISE EXCEPTION 'a fetch role may create objects';
  END IF;
END $$;
