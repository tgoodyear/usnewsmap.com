-- controller.sql's grants and constraints. Leaves nothing behind.
\set ON_ERROR_STOP on
BEGIN;
DO $$
DECLARE c record;
BEGIN
  FOR c IN SELECT * FROM (VALUES
    ('jobs', 'SELECT', true), ('jobs', 'INSERT', true), ('jobs', 'UPDATE', true),
    ('jobs', 'DELETE', true), ('jobs', 'TRUNCATE', false),
    ('low_periods', 'SELECT', true), ('low_periods', 'INSERT', true),
    ('low_periods', 'UPDATE', true), ('low_periods', 'DELETE', false),
    ('ledger', 'UPDATE', true), ('ledger', 'INSERT', false), ('ledger', 'DELETE', false),
    ('room_lock', 'UPDATE', true), ('room_lock', 'INSERT', false), ('room_lock', 'DELETE', false),
    ('plan_leases', 'INSERT', true), ('plan_leases', 'UPDATE', true),
    ('plan_leases', 'DELETE', false),
    ('lease_workers', 'DELETE', true), ('reservations', 'DELETE', true),
    ('room_charges', 'UPDATE', true), ('page_owners', 'DELETE', true),
    ('page_owners', 'TRUNCATE', false)) AS t(tab, priv, want)
  LOOP
    IF has_table_privilege('controller_service', 'usnm_controller.' || c.tab, c.priv) <> c.want THEN
      RAISE EXCEPTION 'controller_service % on % should be %', c.priv, c.tab, c.want;
    END IF;
  END LOOP;
  IF has_schema_privilege('controller_service', 'usnm_controller', 'CREATE') THEN
    RAISE EXCEPTION 'controller_service can create in usnm_controller';
  END IF;
  -- The controller's role reads no queue or document yet.
  IF has_schema_privilege('controller_service', 'pgmq', 'USAGE')
     OR has_schema_privilege('controller_service', 'usnm_state', 'USAGE') THEN
    RAISE EXCEPTION 'controller_service reaches another schema';
  END IF;
END $$;
SET LOCAL ROLE controller_service;
INSERT INTO usnm_controller.jobs(kind, plan) VALUES ('refill', 'p');
DO $$
BEGIN
  BEGIN
    INSERT INTO usnm_controller.jobs(kind, plan) VALUES ('refill', 'p');
    RAISE EXCEPTION 'two open rows for one plan and kind';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_controller.jobs SET state = 'claimed';
    RAISE EXCEPTION 'a claimed row without a lease';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;
UPDATE usnm_controller.jobs SET state = 'done';
INSERT INTO usnm_controller.jobs(kind, plan) VALUES ('refill', 'p');
-- What tells the ledger from a restored copy (`ledger::CLUSTER`), read as the service.
SELECT FROM pg_control_system(), pg_walfile_name(pg_current_wal_lsn());
INSERT INTO usnm_controller.page_owners(page, plan, generation) VALUES ('a', 'p', 1);
DO $$
BEGIN
  -- Nothing opens the ledger but the restore command: running controller.sql leaves it closed.
  IF (SELECT mode || restore_no FROM usnm_controller.ledger) IS DISTINCT FROM 'closed0'
     OR (SELECT count(*) FROM usnm_controller.room_lock) <> 1 THEN
    RAISE EXCEPTION 'the ledger does not start closed';
  END IF;
  BEGIN
    INSERT INTO usnm_controller.page_owners(page, plan, generation) VALUES ('a', 'q', 1);
    RAISE EXCEPTION 'two owners for one page';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_controller.ledger SET mode = 'live';
    RAISE EXCEPTION 'open without a cluster';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;
ROLLBACK;
