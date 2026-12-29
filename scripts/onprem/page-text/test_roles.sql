-- Checks setup.sql's roles and constraints (#1907). Run as postgres in usnm_page_text
-- (../queue/ci-fixture.sh does); fails on the first mismatch and leaves nothing behind.
\set ON_ERROR_STOP on
BEGIN;
DO $$
DECLARE
  r text;
  t text;
  p text;
  want boolean;
BEGIN
  FOREACH r IN ARRAY ARRAY['page_text_loader', 'page_text_reader'] LOOP
    FOREACH t IN ARRAY ARRAY['loc_alto.packs', 'loc_alto.pages'] LOOP
      FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'] LOOP
        want := p = 'SELECT' OR (p = 'INSERT' AND r = 'page_text_loader');
        IF has_table_privilege(r, t, p) <> want THEN
          RAISE EXCEPTION '% on % for % should be %', p, t, r, want;
        END IF;
      END LOOP;
    END LOOP;
    IF has_schema_privilege(r, 'loc_alto', 'CREATE') THEN
      RAISE EXCEPTION '% can create in loc_alto', r;
    END IF;
    IF NOT has_function_privilege(r, 'loc_alto.doc_hash(text)', 'EXECUTE') THEN
      RAISE EXCEPTION '% can''t call doc_hash', r;
    END IF;
    IF has_database_privilege(r, current_database(), 'TEMPORARY') THEN
      RAISE EXCEPTION '% can make temporary tables', r;
    END IF;
  END LOOP;
  -- The value `usnm_store::pack::key_hash` gives: its first bit is set, so it is negative here.
  IF loc_alto.doc_hash('abc') <> -5010229573455851542 THEN
    RAISE EXCEPTION 'doc_hash(abc) is %', loc_alto.doc_hash('abc');
  END IF;
END $$;

SET LOCAL ROLE page_text_loader;
INSERT INTO loc_alto.packs (name, bytes, pages) VALUES ('b_ver01.pack', 100, 1);
INSERT INTO loc_alto.pages SELECT 1, 8, id, 10, 1 FROM loc_alto.packs WHERE name = 'b_ver01.pack';
DO $$
BEGIN
  BEGIN
    INSERT INTO loc_alto.packs (name, bytes, pages) VALUES ('b_ver01.pack', 100, 1);
    RAISE EXCEPTION 'one pack twice';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  BEGIN
    INSERT INTO loc_alto.packs (name, bytes, pages) VALUES ('../b.pack', 100, 1);
    RAISE EXCEPTION 'a path as a pack name';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    INSERT INTO loc_alto.pages SELECT 1, 9, id, 10, 1 FROM loc_alto.packs WHERE name = 'b_ver01.pack';
    RAISE EXCEPTION 'one page twice in a pack';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
END $$;
ROLLBACK;
