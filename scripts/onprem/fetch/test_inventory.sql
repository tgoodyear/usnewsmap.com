-- Checks the scan inventory's rules (#2351): a page is asked for once, a failed request is
-- retried as the same request, a page has one scan, and a file is a scan or a copy, never
-- both. Run as postgres in the fetch database after setup.sql (../queue/ci-fixture.sh does).
-- Everything it writes is rolled back.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE fetch_service;
DO $$
DECLARE got text;
  d constant text := 'sn00000001_1900-01-01_ed-1_seq-1';
  e constant text := 'sn00000001_1900-01-01_ed-1_seq-2';
  sha constant text := repeat('a', 64);
  ok boolean;
BEGIN
  -- The tables are read-only to the service; it writes through the functions.
  BEGIN
    INSERT INTO usnm_fetch.page_requests (doc_id, batch, source, requested_by, state, lease_until)
    VALUES (d, 'xx_test', 'loc-tile', 'a', 'requested', now() + interval '1 hour');
    RAISE EXCEPTION 'fetch_service wrote page_requests directly';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;

  got := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'a');
  IF got <> 'go' THEN RAISE EXCEPTION 'first ask: %', got; END IF;
  got := usnm_fetch.begin_request(d, 'xx_test', 's3-bucket', 'b');
  IF got <> 'in_flight' THEN RAISE EXCEPTION 'ask during a live lease: %', got; END IF;

  -- Only the asker settles its request; a failure is retried as the same row.
  IF usnm_fetch.finish_request(d, 'b', false, 'x') THEN RAISE EXCEPTION 'b settled a''s request'; END IF;
  IF NOT usnm_fetch.finish_request(d, 'a', false, '503') THEN RAISE EXCEPTION 'a could not settle'; END IF;
  got := usnm_fetch.begin_request(d, 'xx_test', 's3-bucket', 'b');
  IF got <> 'go' THEN RAISE EXCEPTION 'retry after a failure: %', got; END IF;
  IF (SELECT attempts FROM usnm_fetch.page_requests WHERE doc_id = d) <> 2 THEN
    RAISE EXCEPTION 'a retry is not counted on the same request';
  END IF;

  -- Settling fetched needs the scan recorded first.
  BEGIN
    PERFORM usnm_fetch.finish_request(d, 'b', true);
    RAISE EXCEPTION 'settled fetched with no scan';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%no scan recorded%' THEN RAISE; END IF;
  END;
  PERFORM usnm_fetch.record_scan(d, 'xx_test', 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2',
      100, sha, 'jp2', 'https://example.org/1.jp2', now(), 'b');
  IF NOT usnm_fetch.finish_request(d, 'b', true) THEN RAISE EXCEPTION 'b could not settle'; END IF;
  got := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'c');
  IF got <> 'held' THEN RAISE EXCEPTION 'ask for a held page: %', got; END IF;

  -- A page has one scan.
  PERFORM usnm_fetch.record_scan(d, 'xx_test', 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2',
      100, sha, 'jp2', NULL, NULL, 'b');
  BEGIN
    PERFORM usnm_fetch.record_scan(d, 'xx_test', 'handoff-scans', 'keep/xx_test/1.jp2',
        100, sha, 'jp2', NULL, NULL, 'b');
    RAISE EXCEPTION 'a second scan was recorded';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%already held%' THEN RAISE; END IF;
  END;

  -- A failed page is given up after max_attempts.
  PERFORM usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  PERFORM usnm_fetch.finish_request(e, 'a', false, '503');
  PERFORM usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  PERFORM usnm_fetch.finish_request(e, 'a', false, '503');
  got := usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  IF got <> 'exhausted' THEN RAISE EXCEPTION 'ask after max attempts: %', got; END IF;
END $$;

-- An operator's view: a lost scan is not fetched again without leave, and a file is a scan or
-- a copy, not both.
RESET ROLE;
DO $$
DECLARE got text;
  d constant text := 'sn00000001_1900-01-01_ed-1_seq-1';
  l constant text := 'sn00000001_1900-01-01_ed-1_seq-3';
BEGIN
  INSERT INTO usnm_fetch.scans (doc_id, batch, state, recorded_by) VALUES (l, 'xx_test', 'lost', 'test');
  got := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF got <> 'lost' THEN RAISE EXCEPTION 'ask for a lost page: %', got; END IF;
  IF NOT usnm_fetch.allow_refetch(l, 'operator', 'scan deleted before 8 Nov') THEN
    RAISE EXCEPTION 'allow_refetch did not open a lost page';
  END IF;
  got := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF got <> 'go' THEN RAISE EXCEPTION 'ask for a lost page after leave: %', got; END IF;
  -- The leave is spent by the request it allowed.
  IF (SELECT refetch_allowed_by FROM usnm_fetch.page_requests WHERE doc_id = l) IS NOT NULL THEN
    RAISE EXCEPTION 'refetch leave was not spent';
  END IF;

  BEGIN
    INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
    VALUES (d, 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 100, 'duplicate', 'test');
    RAISE EXCEPTION 'a scan''s own file was recorded as its copy';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%already recorded as a scan%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
    VALUES (d, 'handoff-scans', 'keep/xx_test/1.jp2', 100, 'boinc_job', 'test');
    RAISE EXCEPTION 'a BOINC copy was recorded with no job';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, job, recorded_by)
  VALUES (d, 'handoff-scans', 'keep/xx_test/1.jp2', 100, 'boinc_job', 'wu_1', 'test');
END $$;
ROLLBACK;
