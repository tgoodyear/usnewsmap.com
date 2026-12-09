-- Checks setup.sql's roles (#962): each may do what its row in README.md says and nothing
-- else. Run as postgres in usnm_quality (ci-fixture.sh does); fails on the first mismatch.
DO $$
DECLARE
  want record;
  got boolean;
BEGIN
  FOR want IN
    SELECT * FROM (VALUES
      -- role, table, privilege, expected
      ('quality_loader', 'quality.pages', 'INSERT', true),
      ('quality_loader', 'quality.pages', 'UPDATE', true),
      ('quality_loader', 'quality.damage', 'INSERT', true),
      ('quality_loader', 'quality.unit_pages', 'DELETE', true),
      ('quality_loader', 'quality.reader_scores', 'UPDATE', true),
      ('quality_loader', 'quality.staging', 'INSERT', true),
      ('quality_loader', 'quality.readers', 'INSERT', true),
      ('quality_loader', 'quality.readers', 'UPDATE', false),
      ('quality_loader', 'quality.text_compare', 'INSERT', false),
      ('quality_loader', 'quality.page_summary', 'SELECT', true),
      ('quality_loader', 'quality.loc_software', 'INSERT', true),
      ('quality_loader', 'quality.loc_software', 'UPDATE', true),
      ('quality_loader', 'quality.loc_software', 'DELETE', false),
      ('quality_text_writer', 'quality.loc_software', 'SELECT', true),
      ('quality_text_writer', 'quality.loc_software', 'INSERT', false),
      ('quality_reader', 'quality.loc_software', 'SELECT', true),
      ('quality_reader', 'quality.loc_software', 'INSERT', false),
      ('quality_text_writer', 'quality.qe_loc_scores', 'INSERT', true),
      ('quality_text_writer', 'quality.qe_loc_scores', 'UPDATE', false),
      ('quality_text_writer', 'quality.qe_loc_scores', 'DELETE', false),
      ('quality_reader', 'quality.qe_loc_scores', 'SELECT', true),
      ('quality_reader', 'quality.qe_loc_scores', 'INSERT', false),
      ('quality_loader', 'quality.vlm_page_cost', 'INSERT', true),
      ('quality_loader', 'quality.vlm_page_cost', 'UPDATE', false),
      ('quality_loader', 'quality.vlm_page_cost', 'DELETE', false),
      ('quality_loader', 'quality.word_feedback', 'INSERT', true),
      ('quality_loader', 'quality.word_feedback', 'DELETE', true),
      ('quality_loader', 'quality.word_feedback', 'UPDATE', false),
      ('quality_reader', 'quality.word_feedback', 'SELECT', true),
      ('quality_reader', 'quality.word_feedback_rates', 'SELECT', true),
      ('quality_reader', 'quality.word_feedback', 'INSERT', false),
      ('quality_text_writer', 'quality.word_feedback', 'INSERT', false),
      ('quality_loader', 'quality.word_feedback_keyed', 'INSERT', true),
      ('quality_loader', 'quality.word_feedback_keyed', 'UPDATE', false),
      ('quality_loader', 'quality.word_feedback_keyed', 'DELETE', false),
      ('quality_reader', 'quality.word_feedback_keyed', 'SELECT', true),
      ('quality_reader', 'quality.word_feedback_keyed', 'INSERT', false),
      ('quality_reader', 'quality.word_feedback_key_counts', 'SELECT', true),
      ('quality_text_writer', 'quality.word_feedback_keyed', 'INSERT', false),
      ('quality_reader', 'quality.vlm_page_cost', 'SELECT', true),
      ('quality_reader', 'quality.vlm_page_cost', 'INSERT', false),
      ('quality_text_writer', 'quality.text_compare', 'INSERT', true),
      ('quality_text_writer', 'quality.text_compare', 'UPDATE', true),
      ('quality_text_writer', 'quality.text_compare', 'DELETE', false),
      ('quality_text_writer', 'quality.campaigns', 'INSERT', true),
      ('quality_text_writer', 'quality.campaigns', 'UPDATE', false),
      ('quality_text_writer', 'quality.pages', 'SELECT', true),
      ('quality_text_writer', 'quality.pages', 'INSERT', false),
      ('quality_text_writer', 'quality.damage', 'UPDATE', false),
      ('quality_text_writer', 'quality.unit_pages', 'INSERT', false),
      ('quality_reader', 'quality.page_summary', 'SELECT', true),
      ('quality_reader', 'quality.pages', 'SELECT', true),
      ('quality_reader', 'quality.pages', 'INSERT', false),
      ('quality_reader', 'quality.text_compare', 'INSERT', false),
      ('quality_reader', 'quality.campaigns', 'INSERT', false),
      ('quality_reader', 'quality.reader_scores', 'UPDATE', false),
      ('quality_reader', 'quality.page_signals', 'SELECT', true),
      ('quality_reader', 'quality.boinc_page_provenance', 'SELECT', true),
      ('quality_reader', 'quality.boinc_page_provenance', 'INSERT', false),
      ('quality_reader', 'quality.boinc_page_holds', 'SELECT', true),
      ('quality_reader', 'quality.boinc_page_holds', 'INSERT', false),
      ('quality_reader', 'quality.boinc_page_holds', 'DELETE', false),
      ('quality_loader', 'quality.boinc_page_provenance', 'INSERT', true),
      ('quality_loader', 'quality.boinc_page_holds', 'INSERT', false),
      ('quality_reader', 'quality.excluded_qwen_readings', 'SELECT', true),
      ('quality_reader', 'quality.excluded_qwen_readings', 'INSERT', false),
      ('quality_reader', 'quality.excluded_qwen_readings', 'UPDATE', false),
      ('quality_reader', 'quality.excluded_qwen_readings', 'DELETE', false),
      ('quality_reader', 'quality.reader_scores_effective', 'SELECT', true),
      ('quality_reader', 'quality.reader_scores_effective', 'INSERT', false),
      ('quality_loader', 'quality.excluded_qwen_readings', 'SELECT', true),
      ('quality_loader', 'quality.excluded_qwen_readings', 'INSERT', false),
      ('quality_loader', 'quality.excluded_qwen_readings', 'UPDATE', false),
      ('quality_text_writer', 'quality.excluded_qwen_readings', 'INSERT', false)
    ) AS t(role, tbl, priv, expected)
  LOOP
    got := has_table_privilege(want.role, want.tbl, want.priv);
    IF got IS DISTINCT FROM want.expected THEN
      RAISE EXCEPTION '% % on %: % (expected %)', want.role, want.priv, want.tbl, got, want.expected;
    END IF;
  END LOOP;
  IF NOT has_function_privilege('quality_loader', 'quality.refresh_summary()', 'EXECUTE') THEN
    RAISE EXCEPTION 'quality_loader can''t refresh page_summary';
  END IF;
  IF has_function_privilege('quality_reader', 'quality.refresh_summary()', 'EXECUTE')
     OR has_function_privilege('quality_text_writer', 'quality.refresh_summary()', 'EXECUTE') THEN
    RAISE EXCEPTION 'only quality_loader may refresh page_summary';
  END IF;
  IF has_database_privilege('quality_reader', 'usnm_quality', 'TEMPORARY') THEN
    RAISE EXCEPTION 'quality_reader may create temporary tables';
  END IF;
  IF has_database_privilege('quality_loader', 'usnm_quality', 'CREATE') THEN
    RAISE EXCEPTION 'quality_loader may create schemas in usnm_quality';
  END IF;
  IF has_schema_privilege('quality_loader', 'quality', 'CREATE') THEN
    RAISE EXCEPTION 'quality_loader may create objects in schema quality';
  END IF;
END $$;

-- The loader's refresh runs, twice (the first fill, then a concurrent one), and the
-- reader reads the copy.
SET ROLE quality_loader;
SELECT quality.refresh_summary();
SELECT quality.refresh_summary();
RESET ROLE;
SET ROLE quality_reader;
SELECT count(*) >= 0 AS summary_readable FROM quality.page_summary;
RESET ROLE;
SELECT 'roles checked' AS result;
