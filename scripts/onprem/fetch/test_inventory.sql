-- Checks the scan inventory's rules (#2351): a page is asked for once, a failed request is
-- retried as the same request, only the latest attempt settles it, a page has one scan, a
-- lost page is asked for again only under an operator's grant, and a file is recorded once,
-- as a scan or a copy. Run as postgres in the fetch database after setup.sql
-- (../queue/ci-fixture.sh does). Everything it writes is rolled back.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE fetch_service;
DO $$
DECLARE r record; a1 uuid; a2 uuid;
  d constant text := 'sn00000001_1900-01-01_ed-1_seq-1';
  e constant text := 'sn00000001_1900-01-01_ed-1_seq-2';
  e9 constant text := 'sn00000001_1900-01-01_ed-1_seq-9';
  sha constant text := repeat('a', 64);
BEGIN
  -- The tables are read-only to the service; it writes through the functions.
  BEGIN
    INSERT INTO usnm_fetch.page_requests (doc_id, batch, source, requested_by, state, attempt, lease_until)
    VALUES (d, 'xx_test', 'loc-tile', 'a', 'requested', gen_random_uuid(), now() + interval '1 hour');
    RAISE EXCEPTION 'fetch_service wrote page_requests directly';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;

  r := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'go' OR r.attempt IS NULL THEN RAISE EXCEPTION 'first ask: %', r; END IF;
  a1 := r.attempt;
  r := usnm_fetch.begin_request(d, 'xx_test', 's3-bucket', 'b');
  IF r.status <> 'in_flight' OR r.attempt IS NOT NULL THEN RAISE EXCEPTION 'ask during a live lease: %', r; END IF;

  -- Only the attempt holding the request settles it; a failure is retried as the same row.
  IF usnm_fetch.finish_request(d, gen_random_uuid(), false, 'x') THEN
    RAISE EXCEPTION 'another attempt settled the request';
  END IF;
  IF NOT usnm_fetch.finish_request(d, a1, false, '503') THEN RAISE EXCEPTION 'a1 could not settle'; END IF;
  r := usnm_fetch.begin_request(d, 'xx_test', 's3-bucket', 'b');
  IF r.status <> 'go' THEN RAISE EXCEPTION 'retry after a failure: %', r; END IF;
  a2 := r.attempt;
  IF (SELECT attempts FROM usnm_fetch.page_requests WHERE doc_id = d) <> 2 THEN
    RAISE EXCEPTION 'a retry is not counted on the same request';
  END IF;
  IF usnm_fetch.finish_request(d, a1, false, 'late') THEN
    RAISE EXCEPTION 'an old attempt settled the retry';
  END IF;

  -- Settling fetched needs the scan recorded first.
  BEGIN
    PERFORM usnm_fetch.finish_request(d, a2, true);
    RAISE EXCEPTION 'settled fetched with no scan';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%no scan recorded%' THEN RAISE; END IF;
  END;
  PERFORM usnm_fetch.record_scan(d, 'xx_test', 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2',
      100, sha, 'jp2', 'https://example.org/1.jp2', now(), 'b');
  IF NOT usnm_fetch.finish_request(d, a2, true) THEN RAISE EXCEPTION 'a2 could not settle'; END IF;
  r := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'c');
  IF r.status <> 'held' THEN RAISE EXCEPTION 'ask for a held page: %', r; END IF;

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
  -- A promoted scan's path moves, from the path it was held at and for the same bytes only.
  IF usnm_fetch.move_scan(d, 'ocr-scans', 'buffer/xx_test/other.jp2', 'keep/xx_test/1.jp2', 100, sha, NULL, 'test')
     OR usnm_fetch.move_scan(d, 'handoff-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 'keep/xx_test/1.jp2', 100, sha, NULL, 'test')
     OR usnm_fetch.move_scan(d, 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 'keep/xx_test/1.jp2', 101, sha, NULL, 'test')
     OR usnm_fetch.move_scan(d, 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 'keep/xx_test/1.jp2', 100, repeat('b', 64), NULL, 'test')
     OR usnm_fetch.move_scan(e, 'ocr-scans', 'buffer/xx_test/2.jp2', 'keep/xx_test/2.jp2', 100, sha, NULL, 'test') THEN
    RAISE EXCEPTION 'a scan moved from a path, store or bytes it was not held with';
  END IF;
  FOR i IN 1..2 LOOP -- the second call finds it moved
    IF NOT usnm_fetch.move_scan(d, 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 'keep/xx_test/1.jp2', 100, sha, NULL, 'test') THEN
      RAISE EXCEPTION 'a promoted scan did not move (call %)', i;
    END IF;
  END LOOP;
  IF (SELECT array_agg(relpath) FROM usnm_fetch.scan_files WHERE doc_id = d) <> ARRAY['keep/xx_test/1.jp2'] THEN
    RAISE EXCEPTION 'a moved scan''s files are wrong';
  END IF;
  IF NOT usnm_fetch.move_scan(d, 'ocr-scans', 'keep/xx_test/1.jp2', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 100, sha, NULL, 'test') THEN
    RAISE EXCEPTION 'a scan did not move back';
  END IF;
  -- Where the promotion copied the bytes, the old file stays on record as a copy.
  PERFORM usnm_fetch.record_scan(e9, 'xx_test', 'ocr-scans', 'buffer/xx_test/9.jp2', 100, sha, 'jp2', NULL, NULL, 'b');
  IF NOT usnm_fetch.move_scan(e9, 'ocr-scans', 'buffer/xx_test/9.jp2', 'keep/xx_test/9.jp2', 100, sha, 100, 'test')
     OR NOT usnm_fetch.move_scan(e9, 'ocr-scans', 'buffer/xx_test/9.jp2', 'keep/xx_test/9.jp2', 100, sha, 100, 'test') THEN
    RAISE EXCEPTION 'a copied scan did not move';
  END IF;
  IF (SELECT array_agg(role || ' ' || relpath ORDER BY relpath) FROM usnm_fetch.scan_files WHERE doc_id = e9)
     IS DISTINCT FROM ARRAY['copy buffer/xx_test/9.jp2', 'scan keep/xx_test/9.jp2'] THEN
    RAISE EXCEPTION 'a copied scan''s files are wrong';
  END IF;
  -- A scan moves onto a file recorded as its duplicate, which is then a scan and no copy. The
  -- file left behind here has another size, so the scan can't move onto that one.
  IF NOT usnm_fetch.move_scan(e9, 'ocr-scans', 'keep/xx_test/9.jp2', 'buffer/xx_test/9.jp2', 100, sha, 99, 'test') THEN
    RAISE EXCEPTION 'a scan did not move onto its duplicate';
  END IF;
  IF (SELECT array_agg(role || ' ' || relpath ORDER BY relpath) FROM usnm_fetch.scan_files WHERE doc_id = e9)
     IS DISTINCT FROM ARRAY['scan buffer/xx_test/9.jp2', 'copy keep/xx_test/9.jp2'] THEN
    RAISE EXCEPTION 'the files of a scan moved onto its duplicate are wrong';
  END IF;
  BEGIN
    PERFORM usnm_fetch.move_scan(e9, 'ocr-scans', 'buffer/xx_test/9.jp2', 'keep/xx_test/9.jp2', 100, sha, NULL, 'test');
    RAISE EXCEPTION 'a scan moved onto a copy of another size';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  -- Nor can one file be the scan of two pages.
  BEGIN
    PERFORM usnm_fetch.record_scan(e, 'xx_test', 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2',
        100, sha, 'jp2', NULL, NULL, 'b');
    RAISE EXCEPTION 'one file was recorded as two pages'' scan';
  EXCEPTION WHEN unique_violation THEN
    IF SQLERRM NOT LIKE '%already recorded as a scan of%' THEN RAISE; END IF;
  END;

  -- A failed page is given up after max_attempts.
  r := usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  PERFORM usnm_fetch.finish_request(e, r.attempt, false, '503');
  r := usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  PERFORM usnm_fetch.finish_request(e, r.attempt, false, '503');
  r := usnm_fetch.begin_request(e, 'xx_test', 'loc-tile', 'a', '1 hour', 2);
  IF r.status <> 'exhausted' THEN RAISE EXCEPTION 'ask after max attempts: %', r; END IF;
END $$;

-- As the owner: leases that ran out, lost pages and the grants that reopen them, and copies.
RESET ROLE;
DO $$
DECLARE r record;
  d constant text := 'sn00000001_1900-01-01_ed-1_seq-1';
  l constant text := 'sn00000001_1900-01-01_ed-1_seq-3';
BEGIN
  -- A lost page is not asked for again without an operator's grant.
  INSERT INTO usnm_fetch.scans (doc_id, batch, state, recorded_by) VALUES (l, 'xx_test', 'lost', 'test');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'lost' THEN RAISE EXCEPTION 'ask for a lost page: %', r; END IF;
  BEGIN
    PERFORM usnm_fetch.allow_refetch(d, 'operator', 'not lost');
    RAISE EXCEPTION 'a grant was given for a held page';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%is held%' THEN RAISE; END IF;
  END;
END $$;

DO $$
DECLARE r record; a1 uuid; a2 uuid; g usnm_fetch.refetch_grants;
  l constant text := 'sn00000001_1900-01-01_ed-1_seq-3';
  c constant text := 'sn00000001_1900-01-01_ed-1_seq-4';
  d constant text := 'sn00000001_1900-01-01_ed-1_seq-1';
  sha constant text := repeat('a', 64);
BEGIN
  IF usnm_fetch.allow_refetch(c, 'operator', 'never recorded') THEN
    RAISE EXCEPTION 'a grant was given for a page not recorded as lost';
  END IF;
  IF NOT usnm_fetch.allow_refetch(l, 'operator', 'scan deleted before 8 Nov') THEN
    RAISE EXCEPTION 'allow_refetch did not open a lost page';
  END IF;
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'go' THEN RAISE EXCEPTION 'ask for a lost page under a grant: %', r; END IF;
  a1 := r.attempt;
  -- The grant is spent and kept, with who gave it and why.
  SELECT * INTO g FROM usnm_fetch.refetch_grants WHERE doc_id = l;
  IF g.used_at IS NULL OR g.granted_by <> 'operator' OR g.reason <> 'scan deleted before 8 Nov'
     OR (SELECT refetch_grant FROM usnm_fetch.page_requests WHERE doc_id = l) <> g.id THEN
    RAISE EXCEPTION 'the grant was not spent and kept: %', g;
  END IF;
  -- A refetch that fails is retried under the same grant; a new grant isn't needed.
  PERFORM usnm_fetch.finish_request(l, a1, false, '503');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'go' THEN RAISE EXCEPTION 'retry of an allowed refetch: %', r; END IF;
  -- Once fetched and lost again, it needs a new grant.
  PERFORM usnm_fetch.record_scan(l, 'xx_test', 'ocr-scans', 'keep/xx_test/3.jp2', 100, sha, 'jp2', NULL, NULL, 'a');
  IF (SELECT state FROM usnm_fetch.scans WHERE doc_id = l) <> 'held' THEN
    RAISE EXCEPTION 'a lost page''s new scan was not recorded';
  END IF;
  PERFORM usnm_fetch.finish_request(l, r.attempt, true);
  UPDATE usnm_fetch.scans SET state = 'lost', store = NULL, relpath = NULL, size = NULL WHERE doc_id = l;
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'lost' THEN RAISE EXCEPTION 'ask for a page lost twice: %', r; END IF;
  IF (SELECT count(*) FROM usnm_fetch.scan_files WHERE store = 'ocr-scans' AND relpath = 'keep/xx_test/3.jp2') <> 0 THEN
    RAISE EXCEPTION 'a lost scan''s file stayed recorded';
  END IF;

  -- A refetch that recorded its scan and died before settling: the scan closed the grant,
  -- so when the page is lost again its expired request can't try again under it.
  PERFORM usnm_fetch.allow_refetch(l, 'operator', 'lost again');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'go' THEN RAISE EXCEPTION 'ask under a second grant: %', r; END IF;
  -- A grant given while the refetch runs is retired by its scan, not left for a later loss.
  PERFORM usnm_fetch.allow_refetch(l, 'operator', 'given twice');
  PERFORM usnm_fetch.record_scan(l, 'xx_test', 'ocr-scans', 'keep/xx_test/3b.jp2', 100, sha, 'jp2', NULL, NULL, 'a');
  IF (SELECT closed_at FROM usnm_fetch.refetch_grants WHERE doc_id = l AND used_at IS NOT NULL
      ORDER BY id DESC LIMIT 1) IS NULL THEN
    RAISE EXCEPTION 'recording the scan did not close its grant';
  END IF;
  UPDATE usnm_fetch.page_requests SET lease_until = now() - interval '1 second' WHERE doc_id = l;
  UPDATE usnm_fetch.scans SET state = 'lost', store = NULL, relpath = NULL, size = NULL WHERE doc_id = l;
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'lost' THEN RAISE EXCEPTION 'a closed grant reopened a lost page: %', r; END IF;

  -- A refetch that used up its attempts is reopened by a new grant, with its attempts reset.
  PERFORM usnm_fetch.allow_refetch(l, 'operator', 'third try');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a', max_attempts => 2);
  PERFORM usnm_fetch.finish_request(l, r.attempt, false, '503');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a', max_attempts => 2);
  PERFORM usnm_fetch.finish_request(l, r.attempt, false, '503');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a', max_attempts => 2);
  IF r.status <> 'exhausted' THEN RAISE EXCEPTION 'a refetch past max_attempts: %', r; END IF;
  PERFORM usnm_fetch.allow_refetch(l, 'operator', 'fourth try');
  r := usnm_fetch.begin_request(l, 'xx_test', 'loc-tile', 'a', max_attempts => 2);
  IF r.status <> 'go' OR (SELECT attempts FROM usnm_fetch.page_requests WHERE doc_id = l) <> 1 THEN
    RAISE EXCEPTION 'a new grant did not reopen an exhausted refetch: %', r;
  END IF;

  -- A worker that recorded the scan and died before settling: the page is later lost, and
  -- its unsettled request is no leave to fetch it again.
  r := usnm_fetch.begin_request(c, 'xx_test', 'loc-tile', 'w');
  PERFORM usnm_fetch.record_scan(c, 'xx_test', 'ocr-scans', 'keep/xx_test/4.jp2', 100, sha, 'jp2', NULL, NULL, 'w');
  UPDATE usnm_fetch.page_requests SET lease_until = now() - interval '1 second' WHERE doc_id = c;
  UPDATE usnm_fetch.scans SET state = 'lost', store = NULL, relpath = NULL, size = NULL WHERE doc_id = c;
  r := usnm_fetch.begin_request(c, 'xx_test', 'loc-tile', 'x');
  IF r.status <> 'lost' THEN RAISE EXCEPTION 'an unsettled request reopened a lost page: %', r; END IF;

  -- A request whose lease ran out is taken by a new attempt; the old one can't settle it.
  DELETE FROM usnm_fetch.page_requests WHERE doc_id = d;
  DELETE FROM usnm_fetch.scan_files WHERE doc_id = d;
  DELETE FROM usnm_fetch.scans WHERE doc_id = d;
  r := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'a');
  a1 := r.attempt;
  UPDATE usnm_fetch.page_requests SET lease_until = now() - interval '1 second' WHERE doc_id = d;
  r := usnm_fetch.begin_request(d, 'xx_test', 'loc-tile', 'a');
  IF r.status <> 'go' OR r.attempt = a1 THEN RAISE EXCEPTION 'take an expired lease: %', r; END IF;
  a2 := r.attempt;
  IF usnm_fetch.finish_request(d, a1, false, 'late') THEN
    RAISE EXCEPTION 'the expired attempt settled the new one';
  END IF;
  IF (SELECT state FROM usnm_fetch.page_requests WHERE doc_id = d) <> 'requested' THEN
    RAISE EXCEPTION 'the new attempt lost its request';
  END IF;
  PERFORM usnm_fetch.record_scan(d, 'xx_test', 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2',
      100, sha, 'jp2', NULL, NULL, 'a');

  -- A file is recorded once: as a scan or as one copy.
  BEGIN
    INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
    VALUES (d, 'ocr-scans', 'buffer/xx_test/sn00000001/1900-01-01/1/1.jp2', 100, 'duplicate', 'test');
    RAISE EXCEPTION 'a scan''s own file was recorded as its copy';
  EXCEPTION WHEN unique_violation THEN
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
  BEGIN
    INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
    VALUES (d, 'handoff-scans', 'keep/xx_test/1.jp2', 100, 'duplicate', 'test');
    RAISE EXCEPTION 'one file was recorded as two copies';
  EXCEPTION WHEN unique_violation THEN
    IF SQLERRM NOT LIKE '%already recorded as a copy%' THEN RAISE; END IF;
  END;
  -- A removed copy frees its path.
  UPDATE usnm_fetch.scan_copies SET removed_at = now() WHERE store = 'handoff-scans' AND relpath = 'keep/xx_test/1.jp2';
  INSERT INTO usnm_fetch.scan_copies (doc_id, store, relpath, size, purpose, recorded_by)
  VALUES (d, 'handoff-scans', 'keep/xx_test/1.jp2', 100, 'duplicate', 'test');
END $$;
ROLLBACK;
