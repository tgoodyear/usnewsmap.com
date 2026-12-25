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
    ('low_periods', 'UPDATE', true), ('low_periods', 'DELETE', false)) AS t(tab, priv, want)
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
ROLLBACK;
