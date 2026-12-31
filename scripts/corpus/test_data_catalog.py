"""Offline catalog contract, replay, provenance, CLI and HTTP tests (stdlib only)."""

import contextlib
import copy
import io
import json
import os
import tempfile
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import uuid

from scripts.corpus import data_catalog as c


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/corpus/data_catalog.py"
T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-02T00:00:00Z"
PAGE = "loc:sn123_1900-01-01_ed-1_seq-1"
HASH = "ab" * 32


def run_record():
    # Every field is the real RunRecord v1; schema drift is checked against Rust below.
    record = {key: "metadata" for key in c.RUN_STR}
    record.update({key: None for key in c.RUN_OPT_STR | c.RUN_OPT_UINT | c.RUN_OPT_FLOAT})
    record.update({key: 0 for key in c.RUN_UINT})
    record.update({key: False for key in c.RUN_BOOL})
    record.update(schema=1, run_id="node.20260101T000000Z", doc_id=PAGE.split(":", 1)[1],
                  contract=1, engine_id="tesseract-5.5", engine_version="5.5.3",
                  family="tesseract", profile="eng", route_id="baseline", language="eng",
                  image_digest="sha256:" + HASH, models_digest="sha256:" + HASH,
                  image_sha256=HASH, text_sha256=HASH, models_json="{}",
                  options_json='{"psm":3}', engine_stats_json="{}", status="ok",
                  selected=True, scale=1.0, seconds_wall=2.5, node_finished_at=T0,
                  queued_at=None, image_ref="local")
    return record


def event(event_id="e1", kind="artifact", when=T0, **kwargs):
    payload = {"artifact_id": "scan", "sha256": HASH, "version": "v1",
               "location": "archive", "reference": "scans/issue/page.jp2", "state": "verified"}
    if kind == "run":
        payload = {"run_record": run_record()}
    elif kind == "page_state":
        payload = {"stage": "accepted", "state": "present", "run_id": None}
    elif kind == "stage":
        payload = {"stage_id": "boinc-ready", "label": "BOINC ready", "count": 19850,
                   "state": "observed", "detail": "Public tasks; underlying cache age unknown.",
                   "coverage": "BOINC task totals"}
    elif kind == "boinc_results":
        payload = {"app": "usnm_ocr", "status": "valid", "count": 1200, "window_hours": 336,
                   "reported_hours": 72}
    value = {"schema_version": 1, "batch_id": "b1", "event_id": event_id, "kind": kind,
             "source": "inventory", "observed_at": when,
             "page_id": None if kind in ("stage", "boinc_results") else PAGE, "payload": payload}
    value.update(kwargs)
    return value


class CatalogTests(unittest.TestCase):
    def setUp(self):
        # Explicit project-local scratch, never the OS temporary directory.
        self.work = Path(tempfile.mkdtemp(prefix="catalog-test-"))
        self.db = self.work / "catalog.sqlite"
        self.batch_counter = 0

    def tearDown(self):
        shutil.rmtree(self.work)

    def batch(self, events, batch_id=None):
        self.batch_counter += 1
        batch_id = batch_id or "batch-" + str(self.batch_counter)
        values = copy.deepcopy(events)
        for value in values:
            value["batch_id"] = batch_id
        path = self.work / (batch_id + ".jsonl")
        path.write_text("".join(c.canonical(value) + "\n" for value in values))
        return path

    def ingest(self, *events):
        return c.ingest(self.db, self.batch(events))

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, str(SCRIPT), "--db", str(self.db), *args],
                                cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout if code == 0 else result.stderr)

    def throughput(self, reported="2026-11-01T18:52:21Z", **series):
        """A dashboard history whose sources reported at `reported`; hours end at 18:00."""
        first = 1793556000 - 3 * 3600  # 15:00, so the last value is the 17:00 hour.
        history = {"schema": 1,
                   "sources": {name: {"received": reported, "observed_at": reported, "limits": {}}
                               for name in ("batch", "boinc", "controller", "ship")},
                   "series": {name: {"first": first, "values": values} for name, values in series.items()}}
        path = self.work / "throughput.json"
        path.write_text(json.dumps(history))
        return path

    def refresh(self, path, stamp="2026-11-01T18:55:00.000000Z"):
        evidence = self.work / "evidence"
        evidence.mkdir(exist_ok=True)
        out = self.work / "catalog.json"
        with mock.patch.object(c, "now", return_value=stamp):
            c.refresh_live(self.db, path, evidence, out)
        return json.loads(out.read_text())

    def test_refresh_turns_hourly_counts_into_dated_stage_evidence(self):
        catalog = self.refresh(self.throughput(ocr_import_pages=[10, None, 30],
                                               ocr_bulk_queue_pages=[700, 705, None],
                                               ocr_pending_pages=[220, 225, 190],
                                               ocr_collect_pages=[5, 6, 7]))
        stages = {stage["id"]: stage for stage in catalog["stages"]}
        self.assertEqual(stages["live_imported"]["count"], 40)
        self.assertIn("2 reported", stages["live_imported"]["detail"])
        self.assertEqual(stages["live_imported"]["observed_at"], "2026-11-01T18:00:00.000000000Z")
        # The hours since the last reading are unknown, so the reading keeps its own hour.
        self.assertEqual(stages["live_queued"]["count"], 705)
        self.assertEqual(stages["live_queued"]["observed_at"], "2026-11-01T17:00:00.000000000Z")
        self.assertEqual(stages["live_allocated"]["count"], 190)
        self.assertEqual(catalog["observed_at"], "2026-11-01T18:00:00.000000000Z")
        self.assertNotIn("missing_source", {issue["code"] for issue in catalog["issues"]
                                            if "allocated" in issue["detail"] or "queued" in issue["detail"]})
        self.assertIn("queued:aggregate", catalog["coverage"])

    def test_refresh_never_claims_a_stage_it_has_no_evidence_for(self):
        catalog = self.refresh(self.throughput(ocr_import_pages=[None, None, None],
                                               ocr_collect_pages=[0, 0, 0]))
        stages = {stage["id"]: stage for stage in catalog["stages"]}
        self.assertNotIn("live_imported", stages)
        self.assertEqual(stages["queued"]["state"], "unknown")
        self.assertIn("queued: no observations imported",
                      [issue["detail"] for issue in catalog["issues"]])

    def test_refresh_leaves_out_a_source_that_never_reported(self):
        path = self.throughput(ocr_units=[1, 2, 3], ocr_import_pages=[1, 2, 3])
        history = json.loads(path.read_text())
        del history["sources"]["boinc"]
        path.write_text(json.dumps(history))
        stages = {stage["id"] for stage in self.refresh(path)["stages"]}
        self.assertNotIn("live_validated", stages)
        self.assertIn("live_imported", stages)

    def test_a_stage_counts_only_hours_every_series_covers(self):
        catalog = self.refresh(self.throughput(quality_load_pages=[None, 5, None],
                                               qwen_load_pages=[1, 2, 3]))
        stage = next(item for item in catalog["stages"] if item["id"] == "live_quality_loaded")
        self.assertEqual(stage["count"], 7)
        self.assertIn("1 reported", stage["detail"])
        self.assertEqual(stage["observed_at"], "2026-11-01T17:00:00.000000000Z")

    def test_a_stage_with_one_silent_series_is_not_observed(self):
        catalog = self.refresh(self.throughput(quality_load_pages=[None, None, None],
                                               qwen_load_pages=[1, 2, 3],
                                               ocr_import_pages=[1, 2, 3]))
        self.assertNotIn("live_quality_loaded", {item["id"] for item in catalog["stages"]})

    def test_refresh_does_not_age_forward_when_the_source_stops(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        first = self.refresh(path)
        later = self.refresh(path, "2026-11-02T18:55:00.000000Z")
        self.assertEqual(later["observed_at"], first["observed_at"])
        self.assertNotEqual(later["generated_at"], first["generated_at"])

    def test_refresh_replays_and_retains_each_batch(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        self.refresh(path)
        self.refresh(path, "2026-11-01T19:55:00.000000Z")
        batches = sorted((self.work / "evidence").glob("live-*.jsonl"))
        self.assertEqual([item.name for item in batches],
                         ["live-20261101T185500Z.jsonl", "live-20261101T195500Z.jsonl"])
        rebuilt = self.work / "rebuilt.sqlite"
        self.assertEqual(c.ingest(rebuilt, batches[0])["replayed"], False)
        self.assertEqual(c.ingest(rebuilt, batches[1])["inserted"], 0)

    def test_a_correction_to_the_same_hour_wins_whatever_its_digest(self):
        for corrected in range(40, 48):  # Digests fall on both sides of the first one's.
            path = self.throughput(ocr_import_pages=[1, 2, corrected])
            minute = corrected - 40
            self.refresh(path, f"2026-11-01T19:{minute:02}:00.000000Z")
            stages = {stage["id"]: stage for stage in c.snapshot(self.db)["stages"]}
            self.assertEqual(stages["live_imported"]["count"], 3 + corrected)

    def test_an_unchanged_stage_adds_no_event(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        self.refresh(path)
        evidence = self.work / "evidence"
        with mock.patch.object(c, "now", return_value="2026-11-01T19:55:00.000000Z"):
            result = c.refresh_live(self.db, path, evidence, self.work / "catalog.json")
        self.assertEqual(result["inserted"], 0)

    def many_artifacts(self, n=200):
        """Enough rows for a statement long enough to reach SQLite's progress handler, so a deadline."""
        self.ingest(*(event("e" + str(i), page_id=f"loc:sn123_1900-01-01_ed-1_seq-{i}") for i in range(n)))

    def committed_batches(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return [row[0] for row in conn.execute("SELECT batch_id FROM batches ORDER BY batch_id")]

    def test_refresh_has_its_own_deadline_not_the_query_one(self):
        # The hourly run starts on a cold cache, where the snapshot outlasted QUERY_SECONDS (#1436).
        self.many_artifacts()
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        with mock.patch.object(c, "QUERY_SECONDS", -1):
            with self.assertRaisesRegex(c.CatalogError, "deadline exceeded"):
                c.snapshot(self.db)
            catalog = self.refresh(path)
            self.refresh(self.boinc_history(), "2026-11-01T18:56:00.000000Z")
        self.assertEqual(catalog["artifacts"]["locations"], 200)
        self.assertTrue(self.boinc_results())
        with mock.patch.object(c, "REFRESH_SECONDS", -1):
            with self.assertRaisesRegex(c.CatalogError, "deadline exceeded"):
                self.refresh(path, "2026-11-01T19:55:00.000000Z")

    def test_the_refresh_deadline_bounds_its_ingest_transaction(self):
        self.many_artifacts()
        before = self.committed_batches()
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            # Recording the batch becomes one long statement, as on a cold cache.
            conn.execute("""CREATE TRIGGER slow AFTER INSERT ON batches BEGIN SELECT count(*) FROM
                (SELECT 1 FROM events a, events b, events c, events d LIMIT 100000000); END""")
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        real_ingest = c.ingest

        def ingest_with_short_deadline(db, batch, deadline=None):
            # refresh_live reads and validates its inputs before it opens the catalog, and on a
            # busy machine that alone can outlast a short REFRESH_SECONDS. What is proved here is
            # that the deadline handed to ingest bounds the transaction, so ingest gets a deadline
            # of 0.5 s counted from the moment it is called.
            self.assertIsNotNone(deadline)
            return real_ingest(db, batch, time.monotonic() + 0.5)

        # The refresh's own deadline is long, so the steps before the ingest cannot run out of it.
        with mock.patch.object(c, "REFRESH_SECONDS", 300), \
                mock.patch.object(c, "ingest", ingest_with_short_deadline):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.refresh(path)
        self.assertEqual(c.failure_cause(caught.exception), "SQLITE_INTERRUPT")
        self.assertEqual(self.committed_batches(), before)

    def test_the_refresh_deadline_bounds_its_lock_waits_together(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        # A catalog's first refresh creates it, and one on a legacy catalog migrates it first.
        for case in ("current", "legacy", "new"):
            with self.subTest(case):
                self.db.unlink(missing_ok=True)
                shutil.rmtree(self.work / "evidence", ignore_errors=True)
                if case != "new":
                    self.refresh(path)
                if case == "legacy":
                    with contextlib.closing(sqlite3.connect(self.db)) as conn:
                        conn.execute("PRAGMA user_version=0")
                before = self.committed_batches() if case != "new" else []
                with contextlib.closing(sqlite3.connect(self.db)) as reader, \
                        contextlib.closing(sqlite3.connect(self.db, check_same_thread=False)) as writer:
                    # The commit waits for this reader, and BEGIN IMMEDIATE for this writer, for 2 s.
                    reader.execute("BEGIN")
                    reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    writer.execute("BEGIN IMMEDIATE")
                    release = threading.Timer(2, writer.rollback)
                    release.start()
                    started = time.monotonic()
                    try:
                        with mock.patch.object(c, "REFRESH_SECONDS", 3):
                            with self.assertRaises(sqlite3.OperationalError) as caught:
                                self.refresh(path, "2026-11-01T19:55:00.000000Z")
                        elapsed = time.monotonic() - started
                    finally:
                        release.join()
                # About 3 s in all, not 2 s for the writer and another 3 s for the reader; a second
                # either way of slack.
                self.assertLess(elapsed, 4)
                self.assertEqual(c.failure_cause(caught.exception), "SQLITE_BUSY")
                if case == "new":
                    with contextlib.closing(sqlite3.connect(self.db)) as conn:
                        self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master").fetchone())
                else:
                    self.assertEqual(self.committed_batches(), before)
                    with contextlib.closing(sqlite3.connect(self.db)) as conn:
                        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0],
                                         0 if case == "legacy" else c.INDEXED_KEY_SCOPE_VERSION)

    def test_the_refresh_deadline_bounds_its_stage_lookup_after_connect(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        self.refresh(path)
        locker = sqlite3.connect(self.db)
        self.addCleanup(locker.close)
        real = c.connect

        def slow_connect(*args, **kwargs):
            # Connecting took 2 s of the deadline, as a wait for a writer would, and then another
            # writer locks the catalog before the stage lookup.
            conn = real(*args, **kwargs)
            time.sleep(2)
            locker.execute("BEGIN EXCLUSIVE")
            return conn

        started = time.monotonic()
        with mock.patch.object(c, "REFRESH_SECONDS", 3), mock.patch.object(c, "connect", slow_connect):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.refresh(path, "2026-11-01T19:55:00.000000Z")
        # About 3 s in all, not 2 s and then another 3 s; a second either way of slack.
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(c.failure_cause(caught.exception), "SQLITE_BUSY")

    def test_a_failed_refresh_names_its_cause_but_no_path(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        self.refresh(path)
        args = ["--db", str(self.db), "refresh-live", "--throughput", str(path),
                "--evidence-dir", str(self.work / "evidence"), "--out", str(self.work / "catalog.json")]
        locker = sqlite3.connect(self.db)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        stderr = io.StringIO()
        with mock.patch.object(c, "REFRESH_SECONDS", 0.2), contextlib.redirect_stderr(stderr):
            self.assertEqual(c.main(args), 2)
        self.assertEqual(json.loads(stderr.getvalue()),
                         {"error": "local catalog I/O or query failure", "cause": "SQLITE_BUSY"})
        locker.rollback()
        args[args.index(str(path))] = str(self.work / "absent.json")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(c.main(args), 2)
        self.assertEqual(json.loads(stderr.getvalue())["cause"], "ENOENT")
        self.assertNotIn(str(self.work), stderr.getvalue())

    def test_refresh_rejects_bad_histories(self):
        good = self.throughput(ocr_import_pages=[1, 2, 3])
        for change in (lambda h: h.update(schema=2), lambda h: h.pop("sources"),
                       lambda h: h["sources"]["batch"].update(observed_at="2026-11-03T00:00:00Z"),
                       lambda h: h["series"]["ocr_import_pages"]["values"].__setitem__(0, -1),
                       lambda h: h["series"]["ocr_import_pages"]["values"].__setitem__(0, "1"),
                       lambda h: h["series"]["ocr_import_pages"].update(first="now")):
            history = json.loads(good.read_text())
            change(history)
            path = self.work / "bad.json"
            path.write_text(json.dumps(history))
            with self.assertRaises(c.CatalogError):
                self.refresh(path)
        (self.work / "bad.json").write_text("x" * (c.MAX_THROUGHPUT_FILE + 1))
        with self.assertRaises(c.CatalogError):
            self.refresh(self.work / "bad.json")

    def test_refresh_requires_some_known_hour(self):
        with self.assertRaises(c.CatalogError):
            self.refresh(self.throughput())

    def boinc_history(self):
        path = self.work / "throughput.json"
        shutil.copyfile(ROOT / "scripts/corpus/fixtures/data_catalog/throughput-boinc.json", path)
        return path

    def boinc_results(self):
        items = c.query(self.db, "boinc_results", {}, 100)["items"]
        return {(item["data"]["app"], item["data"]["status"]):
                (item["data"]["count"], item["data"]["reported_hours"], item["observed_at"])
                for item in items}

    def test_refresh_counts_boinc_results_by_app_and_status(self):
        catalog = self.refresh(self.boinc_history())
        end, before = "2026-11-01T18:00:00.000000000Z", "2026-11-01T17:00:00.000000000Z"
        # Only complete hours count, so ocr_valid's 18:00 hour doesn't. Neither does an app the
        # collector doesn't count, nor one with no known hour.
        self.assertEqual(self.boinc_results(), {
            ("usnm_ocr", "valid"): (316, 3, end), ("usnm_ocr", "inconclusive"): (4, 3, end),
            ("usnm_ocr", "invalid"): (1, 3, end), ("usnm_ocr", "waiting"): (16, 3, end),
            ("usnm_ocr", "error"): (3, 3, end), ("usnm_quality", "valid"): (16, 2, end),
            ("usnm_quality", "inconclusive"): (0, 2, end), ("usnm_quality", "invalid"): (1, 2, end),
            ("usnm_quality", "waiting"): (2, 1, before), ("usnm_quality", "error"): (0, 2, end)})
        item = c.query(self.db, "boinc_results", {"status": "waiting"})["items"][0]
        self.assertEqual((item["source"], item["data"]["window_hours"]), ("throughput-live", 336))
        # The dashboard's parser rejects unknown snapshot fields, so the counts stay out of it.
        self.assertEqual(set(catalog), {"schema_version", "observed_at", "generated_at", "producer",
                                        "coverage", "stages", "runs", "artifacts", "issues"})
        self.assertEqual(next(stage["count"] for stage in catalog["stages"]
                              if stage["id"] == "live_validated"), 158)

    def test_an_unchanged_boinc_count_adds_no_event_and_a_recount_wins(self):
        path = self.boinc_history()
        self.refresh(path)
        with mock.patch.object(c, "now", return_value="2026-11-01T19:05:00.000000Z"):
            result = c.refresh_live(self.db, path, self.work / "evidence", self.work / "catalog.json")
        self.assertEqual(result["inserted"], 0)
        # The collector recounts recent hours: waiting results validate later.
        history = json.loads(path.read_text())
        history["series"]["ocr_waiting"]["values"][2] = 0.0
        history["series"]["ocr_valid"]["values"][2] = 113.0
        path.write_text(json.dumps(history))
        self.refresh(path, "2026-11-01T19:15:00.000000Z")
        counts = self.boinc_results()
        self.assertEqual((counts[("usnm_ocr", "waiting")][0], counts[("usnm_ocr", "valid")][0]), (4, 328))
        self.assertEqual(counts[("usnm_quality", "valid")][0], 16)

    def test_boinc_result_counts_are_validated(self):
        good = event("r1", "boinc_results")
        c.validate_event(good)
        for change in ({"page_id": PAGE}, {"payload": dict(good["payload"], status="success")},
                       {"payload": dict(good["payload"], count=-1)},
                       {"payload": dict(good["payload"], count=1.5)},
                       {"payload": dict(good["payload"], app="usnm ocr")},
                       {"payload": dict(good["payload"], reported_hours=337)},
                       {"payload": dict(good["payload"], window_hours=0, reported_hours=0)},
                       {"payload": dict(good["payload"], pages=10)}):
            with self.assertRaises(c.CatalogError, msg=change):
                c.validate_event(dict(good, **change))

    def test_boinc_result_counts_are_capped(self):
        def count(index, number=1):
            return event(f"r{index}-{number}", "boinc_results",
                         payload={"app": f"app_{index}", "status": "valid", "count": number,
                                  "window_hours": 1, "reported_hours": 1})
        self.ingest(*(count(index) for index in range(c.MAX_BOINC_RESULTS)))
        with self.assertRaises(c.CatalogError):
            self.ingest(count(c.MAX_BOINC_RESULTS))
        self.ingest(count(0, 2))  # A recount of a known one still lands.
        self.assertEqual(len(c.query(self.db, "boinc_results", {}, 100)["items"]), c.MAX_BOINC_RESULTS)

    def test_query_command_lists_boinc_results(self):
        self.ingest(event("r1", "boinc_results"))
        result = self.cli("query", "boinc_results", "--status", "valid")
        self.assertEqual([item["data"]["count"] for item in result["items"]], [1200])

    def test_refresh_command(self):
        path = self.throughput(ocr_import_pages=[1, 2, 3])
        evidence = self.work / "evidence"
        evidence.mkdir()
        # The clock is real here, so the history must be older than it.
        result = self.cli("refresh-live", "--throughput", str(path), "--evidence-dir", str(evidence),
                          "--out", str(self.work / "catalog.json"))
        self.assertEqual(result["replayed"], False)

    def test_age_rule_excuses_only_declared_historical_sources(self):
        self.assertEqual(c.stage_age([]), (None, False))
        self.assertEqual(c.stage_age([("worker-node3-live", "2026-10-18T00:00:00Z"),
                                      ("issue780-committed-import", "2026-10-17T00:00:00Z")]),
                         ("2026-10-17T00:00:00Z", True))
        # A live source decides the age, and a stopped one that isn't declared stays old.
        self.assertEqual(c.stage_age([("worker-node3-live", "2026-10-18T00:00:00Z"),
                                      ("live", "2026-11-01T00:00:00Z")]),
                         ("2026-11-01T00:00:00Z", False))
        self.assertEqual(c.stage_age([("new-source", "2026-10-18T00:00:00Z")]),
                         ("2026-10-18T00:00:00Z", False))

    def test_a_stage_fed_only_by_historical_sources_says_so(self):
        self.ingest(event("old", kind="artifact", source="ct212-cached-stat"))
        stages = {stage["id"]: stage for stage in c.snapshot(self.db)["stages"]}
        self.assertIs(stages["artifacts"]["historical"], True)
        self.assertNotIn("historical", stages["runs"])

    def test_actual_rust_schema_not_replacement(self):
        rust = (ROOT / "crates/usnm-ocr-contract/src/runs.rs").read_text()
        struct = rust.split("pub struct RunRecord {", 1)[1].split("\n}", 1)[0]
        fields = set(re.findall(r"pub (\w+):", struct))
        self.assertEqual(set(run_record()) - {"schema"}, fields)
        projection = c.adapt_run(run_record(), PAGE)
        self.assertEqual(projection["status"], "ok")
        self.assertEqual(projection["config_sha256"], c.adapt_run(run_record(), PAGE)["config_sha256"])
        self.assertNotIn("text_sha256", projection)

    def test_existing_local_engine_digest_sentinels(self):
        record = run_record()
        record.update(image_digest="local", models_digest="local", models_json="{}")
        self.ingest(event("local-run", "run", payload={"run_record": record}))
        data = c.query(self.db, "run", {})["items"][0]["data"]
        self.assertEqual(data["image_digest"], "local")
        self.assertEqual(data["models_digest"], "local")
        self.assertEqual(data["image_sha256"], HASH)
        for key in ("image_digest", "models_digest", "routing_digest"):
            malformed = copy.deepcopy(record)
            malformed[key] = "unknown"
            with self.subTest(key=key), self.assertRaises(c.CatalogError):
                c.adapt_run(malformed, PAGE)
        malformed = copy.deepcopy(record)
        malformed["routing_digest"] = "local"
        with self.assertRaises(c.CatalogError):
            c.adapt_run(malformed, PAGE)

    def test_real_cached_scan_index_adapter_presence_not_verification(self):
        doc = "2017270200_1885-08-20_ed-1_seq-4"
        fetched = "2026-10-11T22:32:31.635966037Z"
        scan_root = self.work / "scans"
        scan = scan_root / "keep/nbu_irisvirginica/2017270200/1885-08-20/1/4.jpg"
        scan.parent.mkdir(parents=True)
        scan.write_bytes(b"test-image")
        index = self.work / "index-full.jsonl"
        row = {"doc_id": doc, "batch": "nbu_irisvirginica", "batch_version": 1,
               "loc_url": "https://tile.loc.gov/example.jpg", "resolution": "full",
               "fetched_at": fetched, "bytes": scan.stat().st_size,
               "sha256": HASH, "download_ms": 2050}
        index.write_text(c.canonical(row) + "\n")
        evidence = self.work / "cached-evidence.jsonl"
        self.cli("ingest-cached-scans", "--index", str(index), "--scan-root", str(scan_root), "--cache-set", "keep",
                 "--evidence-out", str(evidence), "--batch-id", "cached-1",
                 "--source", "storage-host-stat")
        item = c.query(self.db, "artifact", {})["items"][0]
        self.assertEqual(item["page_id"], "loc:" + doc)
        self.assertEqual(item["data"]["state"], "present")
        self.assertEqual(item["data"]["condition"], "size_match")
        self.assertEqual(item["data"]["fetched_at"], fetched)
        self.assertEqual(c.snapshot(self.db)["artifacts"]["verified"], 0)
        self.assertNotIn("https://", evidence.read_text())
        self.assertNotIn("loc_url", evidence.read_text())
        self.assertEqual(c.timestamp(fetched), fetched)
        scan.unlink()
        c.ingest_cached_scans(self.db, index, scan_root,
                              self.work / "cached-missing.jsonl", "cached-2", "storage-host-stat", "keep")
        self.assertEqual(c.query(self.db, "artifact", {})["items"][0]["data"]["state"], "missing")
        self.assertEqual(c.query(self.db, "artifact", {})["items"][0]["data"]["condition"], "absent")
        # Wrong-size files are not considered present either.
        scan.write_bytes(b"x")
        c.ingest_cached_scans(self.db, index, scan_root,
                              self.work / "cached-size.jsonl", "cached-3", "storage-host-stat", "keep")
        self.assertEqual(c.query(self.db, "artifact", {})["items"][0]["data"]["state"], "missing")
        self.assertEqual(c.query(self.db, "artifact", {})["items"][0]["data"]["condition"], "size_mismatch")
        self.assertIn("artifact_size_mismatch", {i["code"] for i in c.snapshot(self.db)["issues"]})
        with self.assertRaises(c.CatalogError):
            c.ingest_cached_scans(self.db, index, scan_root, evidence, "cached-4", "storage-host-stat", "keep")
        self.assertEqual(c.ingest(self.db, evidence)["inserted"], 0)
        # Untrusted cache coordinates cannot traverse outside the provided root.
        row["batch"] = "../escape"
        index.write_text(c.canonical(row) + "\n")
        with self.assertRaises(c.CatalogError):
            c.ingest_cached_scans(self.db, index, scan_root,
                                  self.work / "bad.jsonl", "bad", "storage-host-stat", "keep")
        self.assertFalse((self.work / "bad.jsonl").exists())

    def test_actual_worker_capture_success_failures_roundtrip(self):
        # Unmodified JSON emitted by Worker::process tests at worker commit 0e5b097.
        # Controlled FakeEngine/ColdInstanceEngine + fake scan transport, real ALTO parse,
        # measured capture times/hashes/publication. These are NOT live OCR measurements.
        fixtures = ROOT / "scripts/corpus/fixtures/data_catalog"
        for name in ("success", "upload-failure", "timeout", "fetch-failure"):
            source = fixtures / ("worker-" + name + ".json")
            result = self.cli("ingest-worker", "--input", str(source),
                              "--evidence-out", str(self.work / (name + ".jsonl")),
                              "--batch-id", "worker-" + name, "--source", "worker-test-capture")
            self.assertEqual(result["inserted"], 2 if name in ("success", "upload-failure") else 1)
        executions = c.query(self.db, "execution", {})["items"]
        self.assertEqual(len(executions), 4)
        self.assertEqual(len(c.query(self.db, "run", {})["items"]), 2)
        self.assertEqual(c.snapshot(self.db)["runs"], {"total": 4, "pages": 2})
        upload = next(i["data"] for i in executions if i["data"]["error_kind"] == "output")
        self.assertEqual(upload["status"], "failed")
        self.assertEqual(upload["observations"][0]["status"], "ok")
        self.assertTrue(upload["has_run_record"])
        engine = c.query(self.db, "run", {"run_id": upload["run_id"]})["items"][0]
        self.assertEqual(engine["data"]["status"], "ok")
        timeout = next(i["data"] for i in executions
                       if i["data"]["observations"] and i["data"]["observations"][0]["status"] == "timeout")
        self.assertEqual(timeout["observations"][0]["info_source"], "instance")
        self.assertFalse(timeout["has_run_record"])
        fetch = next(i["data"] for i in executions if i["data"]["error_kind"] == "fetch")
        self.assertEqual(fetch["observations"], [])
        self.assertFalse(fetch["has_run_record"])
        snapshot = c.snapshot(self.db)
        for stage in snapshot["stages"]:
            if stage["id"] in ("accepted", "imported", "indexed"):
                self.assertEqual(stage["state"], "unknown")
                self.assertIsNone(stage["count"])
        response = json.dumps(c.query(self.db, "execution", {}))
        self.assertNotIn("ocr_engine", response)
        self.assertNotIn("image_ref", response)
        evidence = self.work / "success.jsonl"
        self.assertTrue(c.ingest(self.db, evidence)["replayed"])
        self.assertEqual(c.ingest_worker(
            self.db, fixtures / "worker-success.json", self.work / "overlap.jsonl",
            "worker-overlap", "worker-test-capture")["inserted"], 0)
        with c.make_server(self.db) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = ("http://127.0.0.1:" + str(server.server_address[1]) +
                       "/executions?status=failed&engine=tesseract-5.5&limit=1")
                with urllib.request.urlopen(url, timeout=5) as response:
                    actual = json.load(response)["items"][0]["data"]
                self.assertEqual(actual["run_id"], timeout["run_id"])
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_producer_sidecars_format_and_explicit_cache_set(self):
        row = {"doc_id": "2017270200_1885-08-20_ed-1_seq-4", "batch": "nbu_irisvirginica",
               "batch_version": 1, "loc_url": "https://tile.loc.gov/scan",
               "iiif_base": "https://tile.loc.gov/image-service", "resolution": "full",
               "fetched_at": "2026-10-11T22:32:31.635966037Z", "bytes": 4,
               "sha256": HASH, "download_ms": 2050, "user_agent": "test-sidecar-agent",
               "format": "jp2", "md5": None}
        root = self.work / "scans"
        path = root / "buffer/nbu_irisvirginica/2017270200/1885-08-20/1/4.jp2"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"jp2!")
        index = self.work / "sidecar-index.jsonl"
        index.write_text(c.canonical(row) + "\n")
        evidence = self.work / "buffer-evidence.jsonl"
        self.cli("ingest-cached-scans", "--index", str(index), "--scan-root", str(root),
                 "--cache-set", "buffer", "--evidence-out", str(evidence),
                 "--batch-id", "buffer-jp2", "--source", "cache-stat")
        item = c.query(self.db, "artifact", {})["items"][0]["data"]
        self.assertEqual(item["state"], "present")
        self.assertEqual(item["reference"], str(path.relative_to(root)))
        self.assertEqual(item["location"], "cached-scans-buffer")
        self.assertNotIn("tile.loc.gov", evidence.read_text())
        self.assertNotIn("test-sidecar-agent", evidence.read_text())
        row["format"] = "jpeg"
        row["md5"] = "ff" * 16
        path = root / "keep/nbu_irisvirginica/2017270200/1885-08-20/1/4.jpg"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"jpg!")
        index.write_text(c.canonical(row) + "\n")
        c.ingest_cached_scans(self.db, index, root, self.work / "keep-evidence.jsonl",
                              "keep-jpeg", "cache-stat", "keep")
        self.assertEqual(len(c.query(self.db, "artifact", {})["items"]), 2)
        # Missing set coordinates fail at argparse rather than inventing absent evidence.
        process = subprocess.run([sys.executable, str(SCRIPT), "--db", str(self.db),
                                  "ingest-cached-scans", "--index", str(index), "--scan-root", str(root),
                                  "--evidence-out", str(self.work / "no-set.jsonl"),
                                  "--batch-id", "no-set", "--source", "cache-stat"],
                                 capture_output=True, text=True, timeout=5)
        self.assertEqual(process.returncode, 2)
        self.assertIn("--cache-set", process.stderr)
        self.assertFalse((self.work / "no-set.jsonl").exists())
        for invalid in (None, 123):
            row["batch"] = invalid
            index.write_text(c.canonical(row) + "\n")
            error = self.cli("ingest-cached-scans", "--index", str(index), "--scan-root", str(root),
                             "--cache-set", "keep", "--evidence-out", str(self.work / "bad-batch.jsonl"),
                             "--batch-id", "bad-batch", "--source", "cache-stat", code=2)
            self.assertIn("error", error)
            self.assertFalse((self.work / "bad-batch.jsonl").exists())

    def test_snapshot_counts_source_run_page_and_long_stage_identities(self):
        first = event("first", "run")
        second = event("second", "run", page_id="ghn:" + PAGE.split(":", 1)[1])
        self.ingest(first, second)
        self.assertEqual(c.snapshot(self.db)["runs"], {"total": 2, "pages": 2})
        events = []
        for stage_id in ("a" * 255 + "x", "a" * 255 + "y"):
            for source in ("source1", "source2"):
                value = event(source + stage_id[-1], "stage", source=source)
                value["payload"]["stage_id"] = stage_id
                events.append(value)
        self.ingest(*events)
        stages = c.snapshot(self.db)["stages"]
        self.assertEqual(len(stages), len({stage["id"] for stage in stages}))
        self.assertTrue(all(len(stage["id"]) <= 256 for stage in stages))

    def test_worker_adapter_rejects_malformed_unknown_and_oversized(self):
        fixture = json.loads((ROOT / "scripts/corpus/fixtures/data_catalog/worker-timeout.json").read_text())
        page_id = "loc:" + fixture["doc_id"]
        for key, value in (("metadata_schema", 2), ("status", "running"),
                           ("finished_at", None), ("observations", [fixture["observations"][0]] * 3),
                           ("seconds_wall", -1), ("dpi", True)):
            malformed = copy.deepcopy(fixture)
            malformed[key] = value
            with self.subTest(key=key), self.assertRaises(c.CatalogError):
                c.adapt_worker(malformed, page_id)
        fixture["ocr_text"] = "not metadata"
        with self.assertRaises(c.CatalogError):
            c.adapt_worker(fixture, page_id)
        oversized = self.work / "oversized-worker.json"
        oversized.write_text("x" * (c.MAX_LINE + 1))
        with self.assertRaises(c.CatalogError):
            c.ingest_worker(self.db, oversized, self.work / "out.jsonl", "b", "worker")
        self.assertFalse((self.work / "out.jsonl").exists())

    def test_worker_engine_index_updates_and_measurements_do_not_change_config(self):
        metadata = json.loads((ROOT / "scripts/corpus/fixtures/data_catalog/worker-timeout.json").read_text())
        page_id = "loc:" + metadata["doc_id"]
        original = c.adapt_worker(metadata, page_id)["observations"][0]["config_sha256"]
        measurements = copy.deepcopy(metadata)
        measurements["observations"][0]["info"].update(
            cold_start=False, model_load_seconds=9, engine_stats_json='{"seconds":12}')
        self.assertEqual(c.adapt_worker(measurements, page_id)["observations"][0]["config_sha256"],
                         original)
        measurements["observations"][0]["info"]["options_json"] = '{"psm":6}'
        self.assertNotEqual(c.adapt_worker(measurements, page_id)["observations"][0]["config_sha256"],
                            original)
        missing_info = copy.deepcopy(metadata)
        missing_info["observations"][0]["info"] = None
        older = event("execution-old", "execution", T0, page_id=page_id,
                      payload={"worker_metadata": missing_info})
        newer = event("execution-new", "execution", T1, page_id=page_id,
                      payload={"worker_metadata": metadata})
        self.ingest(older)
        self.assertEqual(c.query(self.db, "execution", {"engine": "tesseract-5.5"})["items"], [])
        self.ingest(newer)
        self.assertEqual(len(c.query(self.db, "execution", {"engine": "tesseract-5.5"})["items"]), 1)
        changed_engine = copy.deepcopy(metadata)
        changed_engine["observations"][0]["info"]["engine_id"] = "tesseract-corrected"
        self.ingest(event("execution-corrected", "execution", "2026-01-03T00:00:00Z",
                          page_id=page_id, payload={"worker_metadata": changed_engine}))
        self.assertEqual(c.query(self.db, "execution", {"engine": "tesseract-5.5"})["items"], [])
        self.assertEqual(len(c.query(self.db, "execution", {"engine": "tesseract-corrected"})["items"]), 1)

    def test_read_queries_do_not_create_or_modify_database_sidecars(self):
        self.ingest(event("run", "run"))
        before_files = {file.name: file.read_bytes() for file in self.work.iterdir() if file.is_file()}
        c.snapshot(self.db)
        c.page(self.db, PAGE)
        c.query(self.db, "run", {})
        with c.make_server(self.db) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with urllib.request.urlopen("http://127.0.0.1:" + str(server.server_address[1]) +
                                            "/health", timeout=5) as response:
                    self.assertEqual(json.load(response)["catalog"], "readable")
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(before_files, {file.name: file.read_bytes() for file in self.work.iterdir()
                                        if file.is_file()})
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertFalse(Path(str(self.db) + "-shm").exists())

    def test_both_evidence_exporters_reject_catalog_sidecar_outputs(self):
        self.ingest(event())
        before = self.db.read_bytes()
        worker = ROOT / "scripts/corpus/fixtures/data_catalog/worker-success.json"
        root = self.work / "scans"
        root.mkdir()
        index = self.work / "index.jsonl"
        index.write_text(c.canonical({
            "doc_id": "2017270200_1885-08-20_ed-1_seq-4", "batch": "nbu_irisvirginica",
            "batch_version": 1, "loc_url": "https://tile.loc.gov/scan", "resolution": "full",
            "fetched_at": T0, "bytes": 4, "sha256": HASH, "download_ms": 1}) + "\n")
        for suffix in ("", "-journal", "-wal", "-shm"):
            output = Path(str(self.db) + suffix)
            for exporter in ("worker", "cached"):
                with self.subTest(suffix=suffix, exporter=exporter), self.assertRaises(c.CatalogError):
                    if exporter == "worker":
                        c.ingest_worker(self.db, worker, output, "worker-batch", "worker")
                    else:
                        c.ingest_cached_scans(self.db, index, root, output,
                                              "cached-batch", "cache-stat", "keep")
                self.assertEqual(self.db.read_bytes(), before)
                if suffix:
                    self.assertFalse(output.exists())

    def test_cli_end_to_end_and_snapshot_freshness(self):
        batch = self.batch([event(), event("r1", "run"), event("a1", "page_state"),
                            event("s1", "stage", T1)])
        self.assertEqual(self.cli("ingest", "--batch", str(batch))["inserted"], 4)
        result = self.cli("query", "page", "--page-id", PAGE)
        self.assertEqual(len(result["items"]), 3)
        self.assertTrue(all(i["source"] == "inventory" for i in result["items"]))
        self.assertTrue(all(i["batch_id"] == "batch-1" for i in result["items"]))
        self.assertEqual({i["line_number"] for i in result["items"]}, {1, 2, 3})
        self.assertTrue(all(len(i["event_sha256"]) == 64 for i in result["items"]))
        runs = self.cli("query", "run", "--engine", "tesseract-5.5", "--status", "ok")
        self.assertEqual(len(runs["items"]), 1)
        snapshot = self.cli("snapshot")
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["producer"], "corpus-catalog")
        self.assertEqual(snapshot["observed_at"], c.timestamp(T1))
        self.assertNotEqual(snapshot["generated_at"], snapshot["observed_at"])
        self.assertEqual(snapshot["runs"], {"total": 1, "pages": 1})
        self.assertEqual(snapshot["artifacts"], {"locations": 1, "verified": 1, "missing": 0})
        stages = {x["id"]: x for x in snapshot["stages"]}
        self.assertEqual(stages["accepted"]["count"], 1)
        self.assertEqual(stages["accepted"]["observed_at"], c.timestamp(T0))
        self.assertIsNone(stages["indexed"]["count"])
        self.assertEqual(stages["indexed"]["state"], "unknown")
        self.assertEqual(stages["boinc-ready"]["count"], 19850)
        self.assertEqual(stages["boinc-ready"]["observed_at"], c.timestamp(T1))
        self.assertIn("source=inventory", stages["boinc-ready"]["detail"])
        self.assertLessEqual(len(json.dumps(snapshot).encode()), c.MAX_RESULT)
        out = self.work / "snapshot.json"
        # Atomic file mode emits nothing on stdout.
        result = subprocess.run([sys.executable, str(SCRIPT), "--db", str(self.db),
                                 "snapshot", "--out", str(out)], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(json.loads(out.read_text())["observed_at"], c.timestamp(T1))
        self.assertFalse(list(self.work.glob("*.pending")))

    def test_empty_catalog_unknown_not_success_shaped(self):
        self.cli("init")
        snapshot = self.cli("snapshot")
        self.assertIsNone(snapshot["observed_at"])
        self.assertTrue(snapshot["generated_at"])
        self.assertEqual(snapshot["coverage"],
                         [x + ":unknown" for x in ("runs", "artifacts") + c.STAGES])
        self.assertTrue(all(x["state"] == "unknown" and x["count"] is None for x in snapshot["stages"]))
        self.assertEqual(len(snapshot["issues"]), 8)
        self.assertFalse(any("ready" in x["id"] for x in snapshot["stages"]))
        self.cli("query", "run", "--limit", "101", code=2)

    def test_duplicate_and_byte_exact_batch_replay(self):
        batch = self.batch([event(), event()])
        self.assertEqual(c.ingest(self.db, batch)["inserted"], 1)
        self.assertTrue(c.ingest(self.db, batch)["replayed"])
        # Same observation may occur in overlapping export batches.
        self.assertEqual(self.ingest(event())["inserted"], 0)
        before = batch.read_bytes()
        batch.write_bytes(before + b"\n")
        with self.assertRaises(c.CatalogError):
            c.ingest(self.db, batch)
        self.assertEqual(len(c.query(self.db, "artifact", {})["items"]), 1)

    def test_event_replay_conflict_and_transaction_rollback(self):
        self.ingest(event())
        conflict = event()
        conflict["payload"]["state"] = "missing"
        new = event("new")
        new["payload"]["version"] = "v2"
        with self.assertRaisesRegex(c.CatalogError, "replay conflict"):
            self.ingest(new, conflict)
        self.assertEqual(len(c.query(self.db, "artifact", {})["items"]), 1)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM batches").fetchone()[0], 1)
        finally:
            conn.close()

    def test_malformed_later_line_rolls_back_without_db_creation(self):
        path = self.batch([event()])
        with path.open("a") as stream:
            stream.write('{"malformed":\n')
        with self.assertRaises(c.CatalogError):
            c.ingest(self.db, path)
        self.assertFalse(self.db.exists())
        self.ingest(event())
        path = self.batch([event("valid-new")])
        with path.open("a") as stream:
            stream.write("{}\n")
        with self.assertRaises(c.CatalogError):
            c.ingest(self.db, path)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        finally:
            conn.close()

    def test_newest_wins_and_deterministic_event_tie(self):
        newer = event("z", when=T1)
        newer["payload"]["state"] = "missing"
        self.ingest(newer)
        self.ingest(event("a", when=T0))
        self.ingest(event("y", when=T1))
        item = c.query(self.db, "artifact", {})["items"][0]
        self.assertEqual((item["event_id"], item["data"]["state"]), ("z", "missing"))
        self.assertEqual(c.snapshot(self.db)["observed_at"], c.timestamp(T1))
        newest = event("zz", when="2026-01-02T01:00:00+01:00")
        self.ingest(newest)
        self.assertEqual(c.query(self.db, "artifact", {})["items"][0]["event_id"], "zz")

    def test_nanosecond_event_order_and_explicit_verification(self):
        earlier = event("z", when="2026-01-01T00:00:00.000000001Z")
        earlier["payload"]["state"] = "missing"
        later = event("a", when="2026-01-01T00:00:00.000000002Z")
        later["payload"]["observed_sha256"] = HASH
        self.ingest(later)
        self.ingest(earlier)
        item = c.query(self.db, "artifact", {})["items"][0]
        self.assertEqual(item["event_id"], "a")
        self.assertEqual(item["observed_at"], later["observed_at"])
        self.assertEqual(item["data"]["observed_sha256"], item["data"]["sha256"])
        mismatch = event("mismatch")
        mismatch["payload"]["observed_sha256"] = "cd" * 32
        with self.assertRaises(c.CatalogError):
            self.ingest(mismatch)
        mismatch["payload"]["observed_sha256"] = HASH
        mismatch["payload"]["state"] = "present"
        with self.assertRaises(c.CatalogError):
            self.ingest(mismatch)

    def test_independent_sources_and_stages_never_inferred(self):
        self.ingest(event("r", "run"))
        snapshot = c.snapshot(self.db)
        stages = {x["id"]: x for x in snapshot["stages"]}
        self.assertEqual(stages["runs"]["count"], 1)
        for stage in c.STAGES:
            self.assertEqual(stages[stage]["state"], "unknown")
            self.assertIsNone(stages[stage]["count"])
        missing = event("m")
        missing["payload"]["state"] = "missing"
        other = event("m", source="other-archive")
        self.ingest(missing, other)
        artifacts = c.query(self.db, "artifact", {})["items"]
        self.assertEqual(len(artifacts), 2)
        self.assertEqual({i["data"]["state"] for i in artifacts}, {"missing", "verified"})
        self.assertEqual(len(c.plan_missing(self.db, PAGE)["items"]), 1)
        self.assertTrue(c.plan_missing(self.db, PAGE)["read_only"])
        self.assertEqual(len(c.query(self.db, "artifact", {})["items"]), 2)

    def test_artifact_and_run_identity_hash_conflicts(self):
        self.ingest(event(), event("r1", "run"))
        for field, value in (("sha256", "cd" * 32), ("reference", "other/page.jp2")):
            conflict = event("conflict-" + field, when=T1)
            conflict["payload"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(c.CatalogError, "identity conflict"):
                self.ingest(conflict)
        conflict = event("r2", "run", T1)
        conflict["payload"]["run_record"]["options_json"] = '{"psm":6}'
        with self.assertRaisesRegex(c.CatalogError, "identity conflict"):
            self.ingest(conflict)
        changed = event("v2", when=T1)
        changed["payload"].update(version="v2", sha256="cd" * 32)
        self.ingest(changed)
        self.assertEqual(len(c.query(self.db, "artifact", {})["items"]), 2)

    def test_no_text_or_free_form_secrets_persisted(self):
        record = run_record()
        # Real contract free-form fields may contain arbitrary metadata; only hashes survive.
        record.update(models_json='{"password":"never-store-model-secret"}',
                      options_json='{"text":"never-store-OCR-text"}',
                      engine_stats_json='{"text":"never-store-engine-text"}',
                      image_ref="https://registry.invalid/image?" + urllib.parse.urlencode({"sig": "never-store-SAS"}),
                      adapter="never-store-adapter", node="never-store-node",
                      ocr_engine="never-store-engine-tag")
        self.ingest(event("r", "run", payload={"run_record": record}))
        rendered = json.dumps(c.page(self.db, PAGE)) + json.dumps(c.snapshot(self.db))
        self.assertNotIn("never-store", rendered)
        for file in self.work.glob("catalog.sqlite*"):
            self.assertNotIn(b"never-store", file.read_bytes())
        self.assertFalse(set(record) & {"ocr_text", "text"})

    def test_page_sources_are_those_of_the_rust_page_id(self):
        rust = (ROOT / "crates/usnm-core/src/page_id.rs").read_text()
        body = rust.split("pub fn as_str(self)", 1)[1].split("\n    }\n", 1)[0]
        self.assertEqual(c.PAGE_SOURCES, tuple(re.findall(r'Source::\w+ => "([^"]+)"', body)))
        self.ingest(*(event(source, "run", page_id=source + ":" + PAGE.split(":", 1)[1])
                      for source in c.PAGE_SOURCES))
        self.assertEqual(c.snapshot(self.db)["runs"]["pages"], len(c.PAGE_SOURCES))

    def test_schema_types_hashes_and_uri_validation(self):
        cases = []
        for field, value in (("schema_version", 2), ("schema_version", True),
                             ("page_id", "unqualified"), ("page_id", "loc:"),
                             ("page_id", "other:page"), ("page_id", "LOC:page"), ("observed_at", "2026-01-01")):
            cases.append(event(**{field: value}))
        for field, value in (("sha256", "short"), ("state", "ready"),
                             ("reference", "https://blob/scan?" + urllib.parse.urlencode({"sig": "secret"})),
                             ("reference", "../private"), ("reference", "/absolute"),
                             ("artifact_id", "password")):
            value_event = event()
            value_event["payload"][field] = value
            cases.append(value_event)
        for field, value in (("schema", 2), ("schema", True), ("seconds_wall", -1),
                             ("selected", 1), ("image_sha256", "12"),
                             ("mean_conf", 1.1), ("contract", False), ("doc_id", "other"),
                             ("options_json", "[]"), ("engine_id", "bearer/abc"),
                             ("scale", 0), ("dpi", 4294967296)):
            value_event = event(kind="run")
            value_event["payload"]["run_record"][field] = value
            cases.append(value_event)
        extra = event()
        extra["payload"]["ocr_text"] = "must reject"
        cases.append(extra)
        extra = event(kind="run")
        extra["payload"]["run_record"]["ocr_text"] = "must reject"
        cases.append(extra)
        missing = event(kind="run")
        del missing["payload"]["run_record"]["node"]
        cases.append(missing)
        for case in cases:
            with self.subTest(case=case), self.assertRaises(c.CatalogError):
                self.ingest(case)
        self.assertFalse(self.db.exists())
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}', '{"a":1e999}'):
            with self.assertRaises(c.CatalogError):
                c.load_json(raw)

    def test_bounded_inputs_outputs_pagination_and_deadline(self):
        events = []
        for n in range(6):
            value = event("e" + str(n), kind="run")
            value["payload"]["run_record"]["run_id"] = "run-" + str(n)
            events.append(value)
        self.ingest(*events)
        seen, cursor = [], ""
        while True:
            result = c.query(self.db, "run", {}, 2, cursor)
            seen.extend(i["data"]["run_id"] for i in result["items"])
            if not result["next_cursor"]:
                break
            cursor = result["next_cursor"]
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(seen), 6)
        for limit in (0, 101, -1, True):
            with self.assertRaises(c.CatalogError):
                c.query(self.db, "run", {}, limit)
        with self.assertRaises(c.CatalogError):
            c.query(self.db, "run", {}, after="';DROP TABLE latest")
        with self.assertRaises(c.CatalogError):
            c.query(self.db, "run", {"sql": "SELECT 1"})
        with self.assertRaises(sqlite3.OperationalError):
            c.bounded_query(self.db, lambda conn: conn.execute("DELETE FROM latest"))
        original = c.QUERY_SECONDS
        try:
            c.QUERY_SECONDS = 0.5  # An expired deadline fails before the query starts.
            with self.assertRaises(sqlite3.OperationalError):
                c.bounded_query(self.db, lambda conn: conn.execute("""WITH RECURSIVE
                  n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<100000000)
                  SELECT sum(x) FROM n""").fetchone()[0])
        finally:
            c.QUERY_SECONDS = original
        overlong = event("long")
        overlong["source"] = "a" * 257
        with self.assertRaises(c.CatalogError):
            self.ingest(overlong)
        path = self.work / "oversize.jsonl"
        with path.open("wb") as stream:
            stream.truncate(c.MAX_BATCH + 1)
        with self.assertRaises(c.CatalogError):
            c.ingest(self.db, path)
        path.write_text(" " * (c.MAX_LINE + 1))
        with self.assertRaises(c.CatalogError):
            c.ingest(self.db, path)

    def test_aggregates_bounded_independent_not_inventory(self):
        self.ingest(event("s", "stage"))
        result = c.snapshot(self.db)
        self.assertEqual(result["runs"], {"total": 0, "pages": 0})
        self.assertEqual(result["artifacts"], {"locations": 0, "verified": 0, "missing": 0})
        self.assertEqual(c.page(self.db, PAGE)["items"], [])
        unknown = event("newer", "stage", T1)
        unknown["payload"].update(state="unknown", count=None)
        self.ingest(unknown)
        self.ingest(event("stale", "stage"))
        observed = next(s for s in c.snapshot(self.db)["stages"] if s["id"] == "boinc-ready")
        self.assertIsNone(observed["count"])
        self.assertEqual(observed["state"], "unknown")
        other = event("s", "stage", source="other-source")
        self.ingest(other)
        stages = [s for s in c.snapshot(self.db)["stages"] if s["id"].startswith("boinc-ready")]
        self.assertEqual(len(stages), 2)
        self.assertEqual(len({s["id"] for s in stages}), 2)
        for field, value in (("count", -1), ("count", True), ("count", 1000000000001),
                             ("label", "a" * 129), ("stage_id", "accepted"),
                             ("detail", "secret=value"), ("state", "ready")):
            bad = event("bad", "stage")
            bad["payload"][field] = value
            with self.subTest(field=field), self.assertRaises(c.CatalogError):
                self.ingest(bad)
        values = []
        for i in range(c.MAX_AGGREGATES):
            value = event("agg-" + str(i), "stage")
            value["payload"]["stage_id"] = "aggregate-" + str(i)
            values.append(value)
        with self.assertRaisesRegex(c.CatalogError, "stage limit"):
            self.ingest(*values)
        self.assertEqual(len(c.query(self.db, "stage", {})["items"]), 2)
        snap = c.snapshot(self.db)
        self.assertLessEqual(len(snap["coverage"]), 32)
        for stage in snap["stages"]:
            self.assertLessEqual(len(stage["id"]), 256)
            self.assertLessEqual(len(stage["detail"]), 512)

    def test_atomic_snapshot_safe_paths_and_existing_schema(self):
        self.ingest(event())
        before = c.snapshot(self.db)
        for out in (self.db, Path(str(self.db) + "-wal"), Path(str(self.db) + "-shm"),
                    Path(str(self.db) + "-journal")):
            with self.assertRaises(c.CatalogError):
                c.atomic_snapshot(out, before, self.db)
        target = self.work / "target"
        target.write_text("unchanged")
        link = self.work / "snapshot-link"
        link.symlink_to(target)
        with self.assertRaises(c.CatalogError):
            c.atomic_snapshot(link, before, self.db)
        self.assertEqual(target.read_text(), "unchanged")
        oversized = {"long": "x" * c.MAX_RESULT}
        with self.assertRaises(c.CatalogError):
            c.atomic_snapshot(target, oversized, self.db)
        self.assertEqual(target.read_text(), "unchanged")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE meta SET version=99")
        conn.commit()
        conn.close()
        with self.assertRaises(c.CatalogError):
            c.snapshot(self.db)

    def test_http_filtering_pagination_errors_and_read_only(self):
        records = []
        for n in range(3):
            value = event("r" + str(n), "run")
            value["payload"]["run_record"]["run_id"] = "run-" + str(n)
            if n == 2:
                value["payload"]["run_record"].update(status="bad_input", selected=False)
            records.append(value)
        self.ingest(*records)
        with c.make_server(self.db) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = "http://127.0.0.1:" + str(server.server_address[1])
            def get(path):
                with urllib.request.urlopen(base + path, timeout=5) as response:
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    return json.load(response)
            try:
                health = get("/health")
                self.assertEqual(health["catalog"], "readable")
                self.assertEqual(health["observed_at"], c.timestamp(T0))
                first = get("/runs?engine=tesseract-5.5&status=ok&limit=1")
                self.assertEqual(len(first["items"]), 1)
                second = get("/runs?engine=tesseract-5.5&status=ok&limit=1&after=" + first["next_cursor"])
                self.assertNotEqual(first["items"][0]["key"], second["items"][0]["key"])
                self.assertIsNone(second["next_cursor"])
                self.assertEqual(get("/runs?status=bad_input")["items"][0]["data"]["status"], "bad_input")
                detail = get("/page?" + urllib.parse.urlencode({"page_id": PAGE, "limit": 2}))
                self.assertEqual(len(detail["items"]), 2)
                self.assertIsNotNone(detail["next_cursor"])
                for path, code in (("/sql?query=delete", 404), ("/page", 400),
                                   ("/runs?limit=101", 400), ("/runs?limit=x", 400),
                                   ("/runs?status=ok&status=bad", 400), ("/runs?text=abc", 400),
                                   ("/runs?after=not-a-cursor", 400)):
                    with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as error:
                        get(path)
                    self.assertEqual(error.exception.code, code)
                    error.exception.close()
                request = urllib.request.Request(base + "/runs", data=b"{}", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request, timeout=5)
                self.assertEqual(error.exception.code, 501)
                error.exception.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(len(c.query(self.db, "run", {})["items"]), 3)
        with self.assertRaises(c.CatalogError):
            c.make_server(self.db, "0.0.0.0")

    def test_cli_serve_starts_and_responds(self):
        self.ingest(event("r", "run"))
        process = subprocess.Popen([sys.executable, str(SCRIPT), "--db", str(self.db),
                                    "serve", "--port", "0"], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, cwd=ROOT)
        try:
            # The child emits one flushed bound-address message before serving.
            import select
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], "server did not start")
            address = json.loads(process.stdout.readline())["listening"]
            with urllib.request.urlopen("http://127.0.0.1:" + str(address[1]) + "/runs",
                                        timeout=5) as response:
                self.assertEqual(len(json.load(response)["items"]), 1)
            self.assertIsNone(process.poll())
        finally:
            process.terminate()
            process.communicate(timeout=5)

    def test_help_describes_missing_adapters_and_production_bootstrap(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        for phrase in ("RunRecord", "NOT provided", "Parquet", "BOINC", "Bootstrap",
                       "page_id", "batch_id", "stage_id", "underlying cache age unknown"):
            self.assertIn(phrase, result.stdout)

    def test_mere_worker_success_or_imported_never_implies_accepted_or_published(self):
        sync_rs = (ROOT / "crates/usnm-ocr-local/src/sync.rs").read_text()
        import_struct = sync_rs.split("pub struct ImportRecord {", 1)[1].split("\n}", 1)[0]
        self.assertEqual(set(re.findall(r"pub (\w+):", import_struct)),
                         {"run", "at", "index_version", "sources", "pages", "outcomes"})
        consumed_struct = sync_rs.split("pub struct Consumed {", 1)[1].split("\n}", 1)[0]
        self.assertEqual(set(re.findall(r"pub (\w+):", consumed_struct)),
                         {"path", "etag", "outcome", "reason"})

        worker_file = ROOT / "scripts/corpus/fixtures/data_catalog/worker-success.json"
        worker_meta = json.loads(worker_file.read_text())
        doc_id = worker_meta["doc_id"]
        page_id = "loc:" + doc_id
        run_id = worker_meta["run_id"]
        self.cli("ingest-worker", "--input", str(worker_file),
                 "--evidence-out", str(self.work / "worker.jsonl"),
                 "--batch-id", "worker-ok", "--source", "worker-capture")
        after_worker = c.trace(self.db, page_id)
        self.assertEqual(after_worker["execution"]["state"], "observed")
        self.assertEqual(after_worker["imported"]["state"], "unknown")
        self.assertFalse(after_worker["imported"]["imported"])
        self.assertEqual(after_worker["release_decision"]["state"], "unknown")
        self.assertEqual(after_worker["release_decision"]["decision"], "unknown")
        self.assertFalse(after_worker["accepted"])
        self.assertEqual(after_worker["search_provenance"]["state"], "unknown")
        self.assertEqual(after_worker["search_provenance"]["decision"], "unknown")
        self.assertFalse(after_worker["published"])
        self.assertFalse(after_worker["publication_proof_complete"])

        import_fixture = ROOT / "scripts/corpus/fixtures/data_catalog/ocr-sync-import.json"
        import_record = json.loads(import_fixture.read_text())
        import_id = import_record["run"]
        committed_at = import_record["at"]
        import_evidence = self.work / "import-evidence.jsonl"
        res = self.cli("ingest-import", "--input", str(import_fixture),
                       "--evidence-out", str(import_evidence),
                       "--batch-id", "import-1", "--source", "ocr-sync")
        self.assertEqual(res["inserted"], 1)
        self.assertNotIn("0x8DD000000000001", import_evidence.read_text())
        self.assertNotIn(b"0x8DD000000000001", self.db.read_bytes())
        self.assertNotIn("20261016T201100000000Z", import_evidence.read_text())

        # Reject synthetic/non-producer import payloads and mismatched ImportRecord companions.
        for bad_import in (
            {"run": import_id, "committed_at": committed_at, "part": "ocr-local/pages/x.parquet",
             "rows": 1, "imported": [{"doc_id": doc_id, "run_id": run_id, "node": "node1"}]},
            dict(import_record, sources=[import_record["sources"][0]]),
            dict(import_record, pages=[]),
            dict(import_record, outcomes=None),
        ):
            bad_path = self.work / "bad-import.json"
            bad_path.write_text(c.canonical(bad_import) + "\n")
            with self.subTest(bad_import=bad_import), self.assertRaises(c.CatalogError):
                c.ingest_import(self.db, bad_path, self.work / ("bad-" + uuid.uuid4().hex + ".jsonl"),
                                "bad-imp", "ocr-sync")

        after_import = c.trace(self.db, page_id)
        self.assertEqual(after_import["run_id"], run_id)
        self.assertEqual(after_import["imported"]["state"], "present")
        self.assertTrue(after_import["imported"]["imported"])
        self.assertEqual(after_import["imported"]["import_id"], import_id)
        self.assertEqual(after_import["imported"]["committed_at"], committed_at)
        self.assertEqual(after_import["release_decision"]["state"], "unknown")
        self.assertEqual(after_import["release_decision"]["decision"], "unknown")
        self.assertFalse(after_import["release_decision"]["accepted"])
        self.assertFalse(after_import["accepted"])
        self.assertEqual(after_import["search_provenance"]["state"], "unknown")
        self.assertEqual(after_import["search_provenance"]["decision"], "unknown")
        self.assertFalse(after_import["search_provenance"]["published"])
        self.assertFalse(after_import["published"])
        self.assertFalse(after_import["publication_proof_complete"])

        stages = {s["id"]: s for s in c.snapshot(self.db)["stages"]}
        self.assertEqual(stages["imported"]["state"], "observed")
        self.assertEqual(stages["imported"]["count"], 1)
        self.assertEqual(stages["accepted"]["state"], "unknown")
        self.assertIsNone(stages["accepted"]["count"])
        self.assertEqual(stages["indexed"]["state"], "unknown")
        self.assertIsNone(stages["indexed"]["count"])

    def test_release_decisions_accepted_rejected_revoked_and_published_provenance_roundtrip(self):
        hits_rs = (ROOT / "crates/usnm-api/src/routes/hits.rs").read_text()
        hits_struct = hits_rs.split("struct HitsResponse {", 1)[1].split("\n}", 1)[0]
        self.assertEqual(set(re.findall(r"^\s*(\w+):", hits_struct, re.M)), c.HITS_RESPONSE_FIELDS)

        doc_a = "sn83045462_1890-05-03_ed-1_seq-7"
        page_a = "loc:" + doc_a
        run_a = "node1.20261016T201020618734Z"
        doc_b = "sn83045462_1890-05-03_ed-1_seq-8"
        page_b = "loc:" + doc_b
        run_b = "node1.20261016T201500000000Z"
        import_id = "20261017T181722229390Z-0ce09259-0000"
        committed_at = "2026-10-17T18:17:37.870842308Z"
        decided_at = "2026-10-18T01:00:00.000000000Z"
        published_at = "2026-10-18T02:00:00.000000000Z"
        verified_at = "2026-10-18T02:05:00.000000000Z"

        release_file = self.work / "release-v1.json"
        release_file.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-1",
            "decided_at": decided_at,
            "decisions": [
                {
                    "doc_id": doc_a,
                    "run_id": run_a,
                    "import_id": import_id,
                    "committed_at": committed_at,
                    "decision": "accepted",
                    "decision_reason": "rule_v1",
                    "selected_source": "usnm-tesseract",
                    "selected_engine": "tesseract/5.5.1 deu_latf+deu",
                },
                {
                    "doc_id": doc_b,
                    "run_id": run_b,
                    "import_id": import_id,
                    "committed_at": committed_at,
                    "decision": "rejected",
                    "decision_reason": "margin",
                    "selected_source": "loc",
                    "selected_engine": None,
                },
            ],
        }) + "\n")
        res = self.cli("ingest-release", "--input", str(release_file),
                       "--evidence-out", str(self.work / "release-v1.jsonl"),
                       "--batch-id", "release-v1", "--source", "release-builder")
        self.assertEqual(res["inserted"], 2)

        trace_a = c.trace(self.db, page_a)
        self.assertTrue(trace_a["accepted"])
        self.assertFalse(trace_a["published"])
        self.assertFalse(trace_a["publication_proof_complete"])
        self.assertEqual(trace_a["release_decision"]["decision"], "accepted")
        self.assertEqual(trace_a["release_decision"]["decision_reason"], "rule_v1")
        self.assertEqual(trace_a["release_decision"]["release_id"], "v20261018-1")
        self.assertEqual(trace_a["release_decision"]["run_id"], run_a)
        self.assertEqual(trace_a["release_decision"]["import_id"], import_id)
        self.assertEqual(trace_a["release_decision"]["selected_source"], "usnm-tesseract")
        self.assertEqual(trace_a["release_decision"]["selected_engine"], "tesseract/5.5.1 deu_latf+deu")
        self.assertEqual(trace_a["release_decision"]["decided_at"], decided_at)
        self.assertEqual(trace_a["release_decision"]["committed_at"], committed_at)

        trace_b = c.trace(self.db, page_b)
        self.assertFalse(trace_b["accepted"])
        self.assertFalse(trace_b["published"])
        self.assertFalse(trace_b["publication_proof_complete"])
        self.assertEqual(trace_b["release_decision"]["state"], "missing")
        self.assertEqual(trace_b["release_decision"]["decision"], "rejected")
        self.assertEqual(trace_b["release_decision"]["decision_reason"], "margin")
        self.assertEqual(trace_b["release_decision"]["selected_source"], "loc")
        self.assertIsNone(trace_b["release_decision"]["selected_engine"])

        stages = {s["id"]: s for s in c.snapshot(self.db)["stages"]}
        self.assertEqual(stages["accepted"]["state"], "observed")
        self.assertEqual(stages["accepted"]["count"], 1)
        self.assertEqual(len(c.query(self.db, "page_state", {"status": "accepted"})["items"]), 1)
        self.assertEqual(len(c.query(self.db, "page_state", {"status": "rejected"})["items"]), 1)

        # Filtered/paginated /v1/hits responses omitting the target page, using `hits`,
        # or marked `synthetic=true` fail closed without writing evidence or mutating indexed state.
        for bad_hits in (
            {"index_version": "pages-v20261018-1", "hits": [{"doc_id": doc_a}]},
            {"index_version": "pages-v20261018-1", "synthetic": False, "place": None,
             "title": None, "total": 0, "items": [], "next_cursor": None},
            {"index_version": "pages-v20261018-1", "synthetic": False, "place": None,
             "title": None, "total": 1, "items": [{"doc_id": doc_b}], "next_cursor": "eyJvIjoxfQ"},
            {"index_version": "pages-v20261018-1", "synthetic": True, "place": None,
             "title": None, "total": 1, "items": [{
                 "doc_id": doc_a,
                 "ocr": {"source": "usnm-tesseract", "engine": "tesseract/5.5.1 deu_latf+deu"},
             }], "next_cursor": None},
        ):
            bad_hits_file = self.work / "bad-hits.json"
            bad_hits_file.write_text(c.canonical(bad_hits) + "\n")
            bad_ev = self.work / ("bad-s-" + uuid.uuid4().hex + ".jsonl")
            with self.subTest(bad_hits=bad_hits), self.assertRaises(c.CatalogError):
                c.ingest_search_provenance(
                    self.db, bad_hits_file, bad_ev,
                    "bad-search", "public-hits-verifier", page_a, verified_at, run_id=run_a)
            self.assertFalse(bad_ev.exists())
        self.assertEqual(c.trace(self.db, page_a)["search_provenance"]["state"], "unknown")

        hits_file = self.work / "hits-v20261018-1.json"
        hits_raw = c.canonical({
            "index_version": "pages-v20261018-1",
            "synthetic": False,
            "place": None,
            "title": {"lccn": "sn83045462", "name": "never-persist-newspaper-title"},
            "total": 1,
            "days": 1,
            "items": [{
                "doc_id": doc_a,
                "date": "1890-05-03",
                "lccn": "sn83045462",
                "title": "never-persist-newspaper-title",
                "place_id": "us-ne-gage",
                "edition": 1,
                "seq": 7,
                "front_page": False,
                "snippets": ["never-persist-ocr-snippet-text"],
                "ocr": {
                    "source": "usnm-tesseract",
                    "engine": "tesseract/5.5.1 deu_latf+deu",
                },
                "links": {"viewer": None},
            }],
            "next_cursor": None,
        }) + "\n"
        hits_file.write_text(hits_raw)
        search_ev = self.work / "search-v1.jsonl"
        self.cli("ingest-search", "--input", str(hits_file),
                 "--evidence-out", str(search_ev),
                 "--batch-id", "search-v1", "--source", "public-hits-verifier",
                 "--page-id", page_a, "--verified-at", verified_at,
                 "--run-id", run_a, "--release-id", "v20261018-1",
                 "--import-id", import_id, "--published-at", published_at)
        self.assertNotIn("never-persist", search_ev.read_text())
        self.assertNotIn(b"never-persist", self.db.read_bytes())

        trace_a = c.trace(self.db, page_a)
        self.assertTrue(trace_a["accepted"])
        self.assertTrue(trace_a["published"])
        # Still false because artifact, worker execution/run, and import are not yet recorded for page_a.
        self.assertFalse(trace_a["publication_proof_complete"])
        sp = trace_a["search_provenance"]
        self.assertEqual(sp["state"], "present")
        self.assertEqual(sp["decision"], "accepted")
        self.assertEqual(sp["release_id"], "v20261018-1")
        self.assertEqual(sp["index_id"], "pages-v20261018-1")
        self.assertEqual(sp["run_id"], run_a)
        self.assertEqual(sp["import_id"], import_id)
        self.assertEqual(sp["selected_source"], "usnm-tesseract")
        self.assertEqual(sp["selected_engine"], "tesseract/5.5.1 deu_latf+deu")
        self.assertEqual(sp["published_at"], published_at)
        self.assertEqual(sp["verified_at"], verified_at)
        self.assertEqual(sp["search_receipt"], {
            "index_version": "pages-v20261018-1",
            "hit_present": True,
            "ocr_source": "usnm-tesseract",
            "ocr_engine": "tesseract/5.5.1 deu_latf+deu",
            "response_sha256": c.hashlib.sha256(hits_raw.encode()).hexdigest(),
            "verified_at": verified_at,
        })
        self.assertEqual({s["id"]: s for s in c.snapshot(self.db)["stages"]}["indexed"]["count"], 1)

        # A newer baseline verification without --run-id from the same source supersedes
        # the earlier run-scoped replacement row in `latest` (and snapshot) while keeping history in `events`.
        baseline_verified_at = "2026-10-18T02:30:00.000000000Z"
        baseline_hits_file = self.work / "hits-baseline-rollback.json"
        baseline_hits_raw = c.canonical({
            "index_version": "pages-v20261010-2",
            "synthetic": False,
            "place": None,
            "title": None,
            "total": 1,
            "items": [{
                "doc_id": doc_a,
                "date": "1890-05-03",
                "lccn": "sn83045462",
                "title": None,
                "place_id": "us-ne-gage",
                "edition": 1,
                "seq": 7,
                "front_page": False,
                "snippets": [],
                "links": {"viewer": None},
            }],
            "next_cursor": None,
        }) + "\n"
        baseline_hits_file.write_text(baseline_hits_raw)
        self.cli("ingest-search", "--input", str(baseline_hits_file),
                 "--evidence-out", str(self.work / "search-baseline.jsonl"),
                 "--batch-id", "search-baseline", "--source", "public-hits-verifier",
                 "--page-id", page_a, "--verified-at", baseline_verified_at)
        trace_after_baseline = c.trace(self.db, page_a)
        self.assertFalse(trace_after_baseline["published"])
        self.assertEqual(trace_after_baseline["search_provenance"]["decision"], "unchanged_baseline")
        self.assertIsNone(trace_after_baseline["search_provenance"]["run_id"])
        self.assertFalse(c.trace(self.db, page_a, run_id=run_a)["published"])
        stages = {s["id"]: s for s in c.snapshot(self.db)["stages"]}
        self.assertEqual(stages["indexed"]["state"], "observed")
        self.assertEqual(stages["indexed"]["count"], 0)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM events WHERE source='public-hits-verifier'").fetchone()[0], 2)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM latest WHERE kind='page_state' AND stage='indexed' AND page_id=?",
                (page_a,)).fetchone()[0], 1)
        finally:
            conn.close()

        # Upgrade regression: existing schema-v1 databases (user_version=0) with legacy run-scoped indexed keys
        # collapse and migrate on writable open (including batch replay), persist the migration marker,
        # skip enumeration on normal opens, and are superseded by newer baseline rows.
        conn = sqlite3.connect(self.db)
        try:
            cur_row = conn.execute(
                "SELECT * FROM latest WHERE kind='page_state' AND stage='indexed' AND page_id=?",
                (page_a,),
            ).fetchone()
            col_names = [d[0] for d in conn.execute("SELECT * FROM latest LIMIT 0").description]
            row_dict = dict(zip(col_names, cur_row))
            conn.execute("DELETE FROM latest WHERE key=?", (row_dict["key"],))
            legacy_key_1 = c.digest(["public-hits-verifier", "page_state", [page_a, "indexed", "old-run"]])
            legacy_key_2 = c.digest(["public-hits-verifier", "page_state", [page_a, "indexed", run_a]])
            older_data = json.loads(row_dict["data"])
            older_data.update(state="present", run_id="old-run", decision="accepted")
            newer_data = json.loads(row_dict["data"])
            newer_data.update(state="present", run_id=run_a, decision="accepted")
            conn.execute(
                "INSERT INTO latest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (legacy_key_1, "", "page_state", "public-hits-verifier", page_a,
                 "legacy-ev-1", "2026-10-18T02:01:00.000000000Z", c.canonical(older_data),
                 None, "accepted", "old-run", "indexed", "present"),
            )
            conn.execute(
                "INSERT INTO latest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (legacy_key_2, "", "page_state", "public-hits-verifier", page_a,
                 row_dict["event_id"], "2026-10-18T02:05:00.000000000Z", c.canonical(newer_data),
                 None, "accepted", run_a, "indexed", "present"),
            )
            conn.execute("PRAGMA user_version=0")
            conn.commit()
        finally:
            conn.close()
        # Read-only open refuses unmigrated legacy indexed keys rather than miscounting snapshot.
        with self.assertRaises(c.CatalogError):
            c.snapshot(self.db)
        # Replaying a known batch into the existing database triggers migration, collapses the keys,
        # and persists user_version=2 so subsequent opens skip scanning latest.
        self.assertTrue(c.ingest(self.db, search_ev)["replayed"])
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], c.INDEXED_KEY_SCOPE_VERSION)
        finally:
            conn.close()
        with mock.patch.object(c, "migrate_indexed_keys", side_effect=AssertionError("unexpected scan")):
            self.assertEqual({s["id"]: s for s in c.snapshot(self.db)["stages"]}["indexed"]["count"], 1)
        # Ingesting a newer baseline from the same source now replaces the migrated key in latest & snapshot.
        baseline_hits_2 = self.work / "hits-baseline-rollback-2.json"
        baseline_hits_2.write_text(baseline_hits_raw)
        self.cli("ingest-search", "--input", str(baseline_hits_2),
                 "--evidence-out", str(self.work / "search-baseline-2.jsonl"),
                 "--batch-id", "search-baseline-2", "--source", "public-hits-verifier",
                 "--page-id", page_a, "--verified-at", "2026-10-18T02:40:00.000000000Z")
        self.assertFalse(c.trace(self.db, page_a)["published"])
        self.assertEqual({s["id"]: s for s in c.snapshot(self.db)["stages"]}["indexed"]["count"], 0)

        # Revocation without run_id is rejected so it cannot leave run-scoped acceptance intact.
        bad_revoke_file = self.work / "release-revoke-null.json"
        bad_revoke_file.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-2",
            "decided_at": "2026-10-18T02:45:00.000000000Z",
            "decisions": [{
                "doc_id": doc_a,
                "run_id": None,
                "decision": "revoked",
                "decision_reason": "revoked",
                "selected_source": "loc",
                "selected_engine": None,
            }],
        }) + "\n")
        with self.assertRaises(c.CatalogError):
            c.ingest_release(self.db, bad_revoke_file, self.work / "bad-revoke.jsonl",
                             "bad-revoke", "release-builder")
        self.assertTrue(c.trace(self.db, page_a, run_id=run_a)["accepted"])

        # Explicit revocation with target run_id supersedes prior acceptance in latest while preserving event history.
        revoked_at = "2026-10-18T03:00:00.000000000Z"
        revoke_file = self.work / "release-revoke.json"
        revoke_file.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-2",
            "decided_at": revoked_at,
            "decisions": [{
                "doc_id": doc_a,
                "run_id": run_a,
                "import_id": import_id,
                "committed_at": committed_at,
                "decision": "revoked",
                "decision_reason": "revoked",
                "selected_source": "loc",
                "selected_engine": None,
            }],
        }) + "\n")
        self.cli("ingest-release", "--input", str(revoke_file),
                 "--evidence-out", str(self.work / "release-revoke.jsonl"),
                 "--batch-id", "release-revoke", "--source", "release-builder")
        trace_after_revoke = c.trace(self.db, page_a)
        self.assertFalse(trace_after_revoke["accepted"])
        self.assertEqual(trace_after_revoke["release_decision"]["state"], "blocked")
        self.assertEqual(trace_after_revoke["release_decision"]["decision"], "revoked")
        self.assertEqual(trace_after_revoke["release_decision"]["decision_reason"], "revoked")
        self.assertEqual(trace_after_revoke["release_decision"]["release_id"], "v20261018-2")
        self.assertEqual(trace_after_revoke["release_decision"]["selected_source"], "loc")
        self.assertIsNone(trace_after_revoke["release_decision"]["selected_engine"])
        self.assertEqual(trace_after_revoke["release_decision"]["decided_at"], revoked_at)
        stages = {s["id"]: s for s in c.snapshot(self.db)["stages"]}
        self.assertEqual(stages["accepted"]["state"], "blocked")
        self.assertEqual(stages["accepted"]["count"], 0)

        # Invalid decision/state combinations fail closed.
        for bad_payload in (
            {"stage": "accepted", "state": "missing", "run_id": run_a, "decision": "accepted"},
            {"stage": "accepted", "state": "present", "run_id": None, "decision": "accepted"},
            {"stage": "accepted", "state": "blocked", "run_id": None, "decision": "revoked"},
            {"stage": "accepted", "state": "present", "run_id": run_a, "decision": "rejected"},
            {"stage": "accepted", "state": "present", "run_id": run_a, "decision": "revoked"},
            {"stage": "accepted", "state": "present", "run_id": run_a, "decision": "unchanged_baseline"},
            {"stage": "imported", "state": "present", "run_id": run_a, "decision": "accepted"},
            {"stage": "indexed", "state": "missing", "run_id": None, "decision": "unchanged_baseline",
             "search_receipt": {"index_version": "pages-v1", "hit_present": False, "ocr_source": None,
                                "ocr_engine": None, "response_sha256": HASH, "verified_at": verified_at}},
        ):
            with self.subTest(payload=bad_payload), self.assertRaises(c.CatalogError):
                c.validate_event(event("bad-ps", "page_state", payload=bad_payload))

    def test_issue_780_page_trace_committed_import_and_baseline_search_provenance(self):
        doc_id = "sn83045582_1884-06-01_ed-1_seq-6"
        issue_id = "sn83045582_1884-06-01_ed-1"
        page_id = "loc:" + doc_id
        run_id = "usnm-ocr-node3-arcs-prod.20261017T171358276982Z"
        import_id = "20261017T181722229390Z-0ce09259-0000"
        committed_at = "2026-10-17T18:17:37.870842308Z"
        verified_at = "2026-10-18T12:00:00.000000000Z"

        # 1. Verified scan artifact
        self.ingest(event("scan-780", "artifact", when="2026-10-17T17:00:00Z",
                          page_id=page_id, source="scan-inventory",
                          payload={"artifact_id": "scan", "sha256": HASH, "version": "v1",
                                   "location": "cached-scans",
                                   "reference": "keep/nbu_1884/sn83045582/1884-06-01/1/6.jpg",
                                   "state": "verified", "observed_sha256": HASH}))

        # 2. Worker execution & RunRecord for sn83045582_1884-06-01_ed-1_seq-6
        worker_meta = json.loads((ROOT / "scripts/corpus/fixtures/data_catalog/worker-success.json").read_text())
        worker_meta.update(run_id=run_id, doc_id=doc_id, language="deu",
                           damage_before=0.268639,
                           started_at="2026-10-17T17:13:58.276982Z",
                           finished_at="2026-10-17T17:14:01.100000Z")
        worker_meta["run_record"].update(run_id=run_id, doc_id=doc_id, language="deu",
                                         damage_before=0.268639, damage_after=0.099350,
                                         words=970, node_finished_at="2026-10-17T17:14:01.050000Z")
        worker_path = self.work / "worker-780.json"
        worker_path.write_text(c.canonical(worker_meta) + "\n")
        self.cli("ingest-worker", "--input", str(worker_path),
                 "--evidence-out", str(self.work / "worker-780.jsonl"),
                 "--batch-id", "worker-780", "--source", "worker-capture")

        # 3. Committed structural import 20261017T181722229390Z-0ce09259-0000 (ImportRecord schema)
        import_path = self.work / "import-780.json"
        import_path.write_text(c.canonical({
            "run": import_id,
            "at": committed_at,
            "index_version": "pages-v20261010-2",
            "sources": [
                {
                    "path": f"pages/{issue_id}.{run_id}.parquet",
                    "etag": "\"0x8DD181722229390\"",
                    "outcome": "imported",
                },
                {
                    "path": f"alto/{doc_id}.{run_id}.xml",
                    "etag": "\"0x8DD181722229391\"",
                    "outcome": "imported",
                },
                {
                    "path": f"runs/{issue_id}.{run_id}.parquet",
                    "etag": "\"0x8DD181722229392\"",
                    "outcome": "imported",
                },
            ],
            "pages": [f"ocr-local/pages/sn83045582/{import_id}.parquet"],
            "outcomes": f"ocr-local/outcomes/2026-10-17/{import_id}.parquet",
        }) + "\n")
        self.cli("ingest-import", "--input", str(import_path),
                 "--evidence-out", str(self.work / "import-780.jsonl"),
                 "--batch-id", "import-780", "--source", "ocr-sync-import")

        # 4. Read-only public /v1/hits response in pages-v20261010-2 without replacement ocr field
        hits_path = self.work / "hits-780.json"
        hits_raw = c.canonical({
            "index_version": "pages-v20261010-2",
            "synthetic": False,
            "place": None,
            "title": {"lccn": "sn83045582", "name": "Freie Presse"},
            "total": 1,
            "items": [{
                "doc_id": doc_id,
                "date": "1884-06-01",
                "lccn": "sn83045582",
                "title": "Freie Presse",
                "place_id": "us-il-cook-chicago",
                "edition": 1,
                "seq": 6,
                "front_page": False,
                "snippets": [],
                "links": {"viewer": None},
            }],
            "next_cursor": None,
        }) + "\n"
        hits_path.write_text(hits_raw)
        self.cli("ingest-search", "--input", str(hits_path),
                 "--evidence-out", str(self.work / "search-780.jsonl"),
                 "--batch-id", "search-780", "--source", "public-hits-check",
                 "--page-id", page_id, "--verified-at", verified_at,
                 "--run-id", run_id, "--import-id", import_id)

        traced = self.cli("trace", "--page-id", page_id)
        self.assertEqual(traced, self.cli("query", "trace", "--page-id", page_id))
        with c.make_server(self.db) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = ("http://127.0.0.1:" + str(server.server_address[1]) +
                       "/trace?" + urllib.parse.urlencode({"page_id": page_id}))
                with urllib.request.urlopen(url, timeout=5) as response:
                    self.assertEqual(json.load(response), traced)
            finally:
                server.shutdown()
                thread.join(timeout=5)

        self.assertEqual(traced["page_id"], page_id)
        self.assertEqual(traced["run_id"], run_id)
        self.assertFalse(traced["accepted"])
        self.assertFalse(traced["published"])
        self.assertFalse(traced["publication_proof_complete"])
        self.assertEqual(traced["artifact"]["state"], "verified")
        self.assertEqual(traced["execution"]["state"], "observed")
        self.assertEqual(traced["execution"]["runs"][0]["data"]["damage_before"], 0.268639)
        self.assertEqual(traced["execution"]["runs"][0]["data"]["damage_after"], 0.099350)
        self.assertEqual(traced["imported"]["state"], "present")
        self.assertTrue(traced["imported"]["imported"])
        self.assertEqual(traced["imported"]["import_id"], import_id)
        self.assertEqual(traced["imported"]["run_id"], run_id)
        self.assertEqual(traced["imported"]["committed_at"], committed_at)
        self.assertEqual(traced["release_decision"]["state"], "unknown")
        self.assertEqual(traced["release_decision"]["decision"], "unknown")
        self.assertFalse(traced["release_decision"]["accepted"])
        self.assertEqual(traced["search_provenance"]["state"], "missing")
        self.assertEqual(traced["search_provenance"]["decision"], "unchanged_baseline")
        self.assertEqual(traced["search_provenance"]["decision_reason"], "unchanged_baseline")
        self.assertFalse(traced["search_provenance"]["published"])
        self.assertEqual(traced["search_provenance"]["index_id"], "pages-v20261010-2")
        self.assertEqual(traced["search_provenance"]["selected_source"], "loc")
        self.assertIsNone(traced["search_provenance"]["selected_engine"])
        self.assertEqual(traced["search_provenance"]["search_receipt"], {
            "index_version": "pages-v20261010-2",
            "hit_present": True,
            "ocr_source": None,
            "ocr_engine": None,
            "response_sha256": c.hashlib.sha256(hits_raw.encode()).hexdigest(),
            "verified_at": verified_at,
        })
        stages = {s["id"]: s for s in c.snapshot(self.db)["stages"]}
        self.assertEqual(stages["imported"]["count"], 1)
        self.assertIsNone(stages["accepted"]["count"])
        self.assertEqual(stages["indexed"]["state"], "observed")
        self.assertEqual(stages["indexed"]["count"], 0)

    def test_acceptance_report_keeps_missing_pages_in_denominator(self):
        self.cli("init")
        cohort = [{"page_id": PAGE, "run_id": "unobserved-run"},
                  {"page_id": "loc:sn124_1900-01-01_ed-1_seq-1", "run_id": "other-run"}]
        path = self.work / "cohort.json"
        path.write_text(json.dumps(cohort))
        result = self.cli("acceptance-report", "--cohort", str(path),
                          "--index-version", "pages-v1", "--as-of", T1,
                          "--max-receipt-age-seconds", "3600")
        self.assertEqual(result["pages_expected"], 2)
        self.assertEqual(result["delivery_incomplete"], 2)
        self.assertEqual(result["delivery_verified"], 0)
        self.assertEqual(result["cohort_sha256"], c.digest(cohort))
        for page in result["pages"]:
            self.assertEqual(page["quality"], "unknown")
            self.assertIn("incomplete_publication_chain", page["delivery_blockers"])
            self.assertIn("missing_search_verification", page["delivery_blockers"])

    def test_acceptance_report_rejects_invalid_cohorts_and_limits(self):
        member = {"page_id": PAGE, "run_id": "r1"}
        for cohort in ([], [member, member], [member] * 101,
                       [{"page_id": PAGE}], [{"page_id": PAGE, "run_id": None}]):
            with self.subTest(cohort=cohort), self.assertRaises(c.CatalogError):
                c.acceptance_report(self.db, cohort, "pages-v1", T1, 3600)
        for age in (0, -1, True):
            with self.subTest(age=age), self.assertRaises(c.CatalogError):
                c.acceptance_report(self.db, [member], "pages-v1", T1, age)
        path = self.work / "cohort.json"
        path.write_bytes(b" " * (c.MAX_LINE + 1))
        failure = self.cli("acceptance-report", "--cohort", str(path),
                           "--index-version", "pages-v1", "--as-of", T1,
                           "--max-receipt-age-seconds", "3600", code=2)
        self.assertIn("64 KiB", failure["error"])

    def test_two_runs_trace_resolution_and_publication_proof_completeness(self):
        doc_id = "sn83045462_1890-05-03_ed-1_seq-7"
        issue_id = "sn83045462_1890-05-03_ed-1"
        page_id = "loc:" + doc_id
        run_a = "node1.20261016T201020618734Z"
        run_b = "node2.20261017T201020618734Z"
        import_a = "20261016T210000000000Z-11111111-0000"
        import_b = "20261017T210000000000Z-22222222-0000"
        committed_a = "2026-10-16T21:00:05.123456789Z"
        committed_b = "2026-10-17T21:00:05.123456789Z"

        # Two-run regression: acceptance for run A followed by import and search observations for run B
        # must never mix run B's import/publication summaries into run A's trace.
        release_a = self.work / "release-a.json"
        release_a.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-1",
            "decided_at": "2026-10-18T01:00:00.000000000Z",
            "decisions": [{
                "doc_id": doc_id,
                "run_id": run_a,
                "import_id": import_a,
                "committed_at": committed_a,
                "decision": "accepted",
                "decision_reason": "rule_v1",
                "selected_source": "usnm-tesseract",
                "selected_engine": "tesseract/5.5.1 deu_latf+deu",
            }],
        }) + "\n")
        c.ingest_release(self.db, release_a, self.work / "rel-a.jsonl", "rel-a", "release-builder")

        import_b_file = self.work / "import-b.json"
        import_b_file.write_text(c.canonical({
            "run": import_b,
            "at": committed_b,
            "index_version": "pages-v20261018-2",
            "sources": [
                {"path": f"pages/{issue_id}.{run_b}.parquet", "etag": "\"e1\"", "outcome": "imported"},
                {"path": f"alto/{doc_id}.{run_b}.xml", "etag": "\"e2\"", "outcome": "imported"},
            ],
            "pages": [f"ocr-local/pages/sn83045462/{import_b}.parquet"],
            "outcomes": f"ocr-local/outcomes/2026-10-17/{import_b}.parquet",
        }) + "\n")
        c.ingest_import(self.db, import_b_file, self.work / "imp-b.jsonl", "imp-b", "ocr-sync")

        hits_b_file = self.work / "hits-b.json"
        hits_b_file.write_text(c.canonical({
            "index_version": "pages-v20261018-2",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-tesseract", "engine": "tesseract/5.5.1 deu_latf+deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_b_file, self.work / "search-b.jsonl", "search-b", "public-hits",
            page_id, "2026-10-18T02:00:00Z", run_id=run_b, release_id="v20261018-2", import_id=import_b)

        default_trace = c.trace(self.db, page_id)
        self.assertEqual(default_trace["run_id"], run_a)
        self.assertTrue(default_trace["accepted"])
        self.assertFalse(default_trace["imported"]["imported"])
        self.assertEqual(default_trace["imported"]["state"], "unknown")
        self.assertIsNone(default_trace["imported"]["run_id"])
        self.assertFalse(default_trace["published"])
        self.assertEqual(default_trace["search_provenance"]["state"], "unknown")
        self.assertFalse(default_trace["publication_proof_complete"])

        trace_b = c.trace(self.db, page_id, run_id=run_b)
        self.assertEqual(trace_b["run_id"], run_b)
        self.assertTrue(trace_b["imported"]["imported"])
        self.assertEqual(trace_b["imported"]["run_id"], run_b)
        self.assertFalse(trace_b["accepted"])
        self.assertTrue(trace_b["published"])
        self.assertEqual(trace_b["search_provenance"]["run_id"], run_b)
        self.assertFalse(trace_b["publication_proof_complete"])

        # Complete positive trace for run A requires artifact + worker execution/run + import + matching release & search.
        c.ingest_import(self.db, ROOT / "scripts/corpus/fixtures/data_catalog/ocr-sync-import.json",
                        self.work / "imp-a.jsonl", "imp-a", "ocr-sync")
        hits_a_file = self.work / "hits-a.json"
        hits_a_file.write_text(c.canonical({
            "index_version": "pages-v20261018-1",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-tesseract", "engine": "tesseract/5.5.1 deu_latf+deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_a_file, self.work / "search-a.jsonl", "search-a", "public-hits",
            page_id, "2026-10-18T03:00:00Z", run_id=run_a, release_id="v20261018-1", import_id=import_a)
        # Missing artifact and worker execution still keep publication_proof_complete false.
        self.assertTrue(c.trace(self.db, page_id)["accepted"])
        self.assertTrue(c.trace(self.db, page_id)["published"])
        self.assertFalse(c.trace(self.db, page_id)["publication_proof_complete"])

        worker_fixture = ROOT / "scripts/corpus/fixtures/data_catalog/worker-success.json"
        worker_sha = json.loads(worker_fixture.read_text())["run_record"]["image_sha256"]
        c.ingest_worker(self.db, worker_fixture,
                        self.work / "worker-a.jsonl", "worker-a", "worker-capture")
        # Still missing verified/present scan artifact.
        self.assertFalse(c.trace(self.db, page_id)["publication_proof_complete"])

        # Mismatched scan checksum (HASH != RunRecord.image_sha256) cannot satisfy publication_proof_complete.
        self.ingest(event("scan-mismatch", "artifact", when="2026-10-16T19:59:00Z",
                          page_id=page_id, source="scan-inventory",
                          payload={"artifact_id": "scan", "sha256": HASH, "version": "v-mismatch",
                                   "location": "cached-scans-buffer",
                                   "reference": "buffer/nbu_gage/sn83045462/1890-05-03/1/7.jpg",
                                   "state": "verified", "observed_sha256": HASH}))
        self.assertEqual(c.trace(self.db, page_id)["artifact"]["state"], "verified")
        self.assertFalse(c.trace(self.db, page_id)["publication_proof_complete"])

        # Verified scan artifact matching RunRecord.image_sha256 completes the proof chain.
        self.ingest(event("scan-a", "artifact", when="2026-10-16T20:00:00Z",
                          page_id=page_id, source="scan-inventory",
                          payload={"artifact_id": "scan", "sha256": worker_sha, "version": "v1",
                                   "location": "cached-scans",
                                   "reference": "keep/nbu_gage/sn83045462/1890-05-03/1/7.jpg",
                                   "state": "verified", "observed_sha256": worker_sha}))
        complete = c.trace(self.db, page_id)
        self.assertTrue(complete["accepted"])
        self.assertTrue(complete["published"])
        self.assertTrue(complete["publication_proof_complete"])

        cohort = [{"page_id": page_id, "run_id": run_a}]
        before_report = self.db.read_bytes()
        report = c.acceptance_report(self.db, cohort, "pages-v20261018-1",
                                     "2026-10-18T03:01:00Z", 60)
        self.assertEqual(report["delivery_verified"], 1)
        self.assertEqual(report["quality_unknown"], 1)
        self.assertEqual(report["verified_better_published_searchable"], 0)
        self.assertEqual(report["pages"][0]["search_verified_at"], "2026-10-18T03:00:00.000000000Z")
        self.assertEqual(before_report, self.db.read_bytes())
        for cutoff, fresh in [
            ("2026-10-18T03:00:59.999999999Z", True),
            ("2026-10-18T03:01:00.000000000Z", True),
            ("2026-10-18T03:01:00.000000001Z", False),
            ("2026-10-18T04:01:00.000000001+01:00", False),
        ]:
            with self.subTest(freshness_cutoff=cutoff):
                boundary = c.acceptance_report(self.db, cohort, "pages-v20261018-1", cutoff, 60)
                self.assertEqual(boundary["delivery_verified"], int(fresh))
                self.assertEqual("stale_search_verification" in
                                 boundary["pages"][0]["delivery_blockers"], not fresh)
        originals = {(item["source"], item["event_id"]): item
                     for path in self.work.glob("*.jsonl")
                     for line in path.read_text().splitlines()
                     if (item := json.loads(line)).get("schema_version") == 1}
        proof_items = [
            next(item for item in complete["artifact"]["items"]
                 if item["data"]["sha256"] == worker_sha),
            complete["execution"]["executions"][0],
            complete["execution"]["runs"][0],
            complete["imported"]["items"][-1],
            complete["release_decision"]["items"][-1],
            complete["search_provenance"]["items"][-1],
        ]
        domain_paths = [
            ("fetched_at",), ("worker_metadata", "finished_at"),
            ("run_record", "node_finished_at"), ("committed_at",),
            ("decided_at",), ("published_at",),
        ]
        for item, domain_path in zip(proof_items, domain_paths):
            for change in ("observed_at", "domain_timestamp"):
                with self.subTest(kind=item["kind"], stage=item["data"].get("stage"), change=change):
                    copied_db = self.work / "cutoff.sqlite"
                    copied_db.write_bytes(before_report)
                    updated = copy.deepcopy(originals[(item["source"], item["event_id"])])
                    updated["event_id"] = "zz-cutoff-" + item["event_id"]
                    future_time = "2026-10-18T03:01:00.000000001Z"
                    if change == "observed_at":
                        updated["observed_at"] = future_time
                    else:
                        target = updated["payload"]
                        for key in domain_path[:-1]:
                            target = target[key]
                        target[domain_path[-1]] = future_time
                    c.ingest(copied_db, self.batch([updated]))
                    self.assertTrue(c.trace(copied_db, page_id, run_a)["publication_proof_complete"])
                    bounded = c.acceptance_report(copied_db, cohort, "pages-v20261018-1",
                                                  "2026-10-18T03:01:00Z", 60)
                    self.assertEqual(bounded["delivery_verified"], 0)
                    self.assertFalse(bounded["pages"][0]["publication_proof_complete"])
                    self.assertIn("evidence_after_cutoff", bounded["pages"][0]["delivery_blockers"])
        wrong_index = c.acceptance_report(self.db, cohort, "pages-new",
                                          "2026-10-18T03:01:00Z", 60)
        self.assertEqual(wrong_index["delivery_verified"], 0)
        self.assertIn("different_or_unknown_index", wrong_index["pages"][0]["delivery_blockers"])
        stale = c.acceptance_report(self.db, cohort, "pages-v20261018-1",
                                   "2026-10-18T03:01:01Z", 60)
        self.assertIn("stale_search_verification", stale["pages"][0]["delivery_blockers"])
        future = c.acceptance_report(self.db, cohort, "pages-v20261018-1",
                                    "2026-10-18T02:59:59Z", 60)
        self.assertIn("evidence_after_cutoff", future["pages"][0]["delivery_blockers"])

        # Mismatch 1: search receipt from a different index/release leaves accepted=true & published=true,
        # but publication_proof_complete=false.
        hits_wrong_index = self.work / "hits-wrong-index.json"
        hits_wrong_index.write_text(c.canonical({
            "index_version": "pages-v20261018-9",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-tesseract", "engine": "tesseract/5.5.1 deu_latf+deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_wrong_index, self.work / "search-wrong-idx.jsonl", "search-wrong-idx",
            "public-hits", page_id, "2026-10-18T04:00:00Z",
            run_id=run_a, release_id="v20261018-1", import_id=import_a)
        mismatch_idx = c.trace(self.db, page_id)
        self.assertTrue(mismatch_idx["accepted"])
        self.assertTrue(mismatch_idx["published"])
        self.assertFalse(mismatch_idx["publication_proof_complete"])

        # Mismatch 2: search receipt for a different OCR engine/source on the expected index version.
        hits_wrong_engine = self.work / "hits-wrong-engine.json"
        hits_wrong_engine.write_text(c.canonical({
            "index_version": "pages-v20261018-1",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-tesseract", "engine": "kraken/4.3.13 deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_wrong_engine, self.work / "search-wrong-eng.jsonl", "search-wrong-eng",
            "public-hits", page_id, "2026-10-18T05:00:00Z",
            run_id=run_a, release_id="v20261018-1", import_id=import_a)
        mismatch_eng = c.trace(self.db, page_id)
        self.assertTrue(mismatch_eng["accepted"])
        self.assertTrue(mismatch_eng["published"])
        self.assertFalse(mismatch_eng["publication_proof_complete"])

        # Mismatch 3: release and search both claim Kraken for run A, while the selected RunRecord
        # for run A is Tesseract -> accepted=true & published=true, but publication_proof_complete=false.
        release_kraken = self.work / "release-kraken.json"
        release_kraken.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-1",
            "decided_at": "2026-10-18T05:30:00.000000000Z",
            "decisions": [{
                "doc_id": doc_id,
                "run_id": run_a,
                "import_id": import_a,
                "committed_at": committed_a,
                "decision": "accepted",
                "decision_reason": "rule_v1",
                "selected_source": "usnm-kraken",
                "selected_engine": "kraken/4.3.13 deu",
            }],
        }) + "\n")
        c.ingest_release(self.db, release_kraken, self.work / "rel-kraken.jsonl", "rel-kraken", "release-builder")
        hits_kraken = self.work / "hits-kraken.json"
        hits_kraken.write_text(c.canonical({
            "index_version": "pages-v20261018-1",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-kraken", "engine": "kraken/4.3.13 deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_kraken, self.work / "search-kraken.jsonl", "search-kraken",
            "public-hits", page_id, "2026-10-18T05:35:00Z",
            run_id=run_a, release_id="v20261018-1", import_id=import_a)
        mismatch_run_eng = c.trace(self.db, page_id)
        self.assertTrue(mismatch_run_eng["accepted"])
        self.assertTrue(mismatch_run_eng["published"])
        self.assertFalse(mismatch_run_eng["publication_proof_complete"])

        # Baseline text observation supersedes replacement in search and sets published & proof completeness false.
        hits_baseline = self.work / "hits-baseline.json"
        hits_baseline.write_text(c.canonical({
            "index_version": "pages-v20261018-1",
            "items": [{"doc_id": doc_id}],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_baseline, self.work / "search-base.jsonl", "search-base",
            "public-hits", page_id, "2026-10-18T06:00:00Z")
        after_base = c.trace(self.db, page_id)
        self.assertTrue(after_base["accepted"])
        self.assertFalse(after_base["published"])
        self.assertEqual(after_base["search_provenance"]["decision"], "unchanged_baseline")
        self.assertFalse(after_base["publication_proof_complete"])

        # Hyphenated engine version regression (e.g. tesseract-5.5.1-rc1/deu_latf+deu):
        # legacy ocr_engine tags preserve the hyphenated version instead of splitting at the last hyphen.
        self.assertEqual(
            c.canonical_engine_key("tesseract-5.5.1-rc1/deu_latf+deu", family="tesseract"),
            "tesseract/5.5.1-rc1 deu_latf+deu",
        )
        self.assertEqual(
            c.canonical_engine_key("tesseract-5.5.1-rc1/deu_latf+deu"),
            "tesseract/5.5.1-rc1 deu_latf+deu",
        )
        run_rc = "usnm-ocr-node3.20261018T070000000000Z"
        worker_rc_obj = json.loads(worker_fixture.read_text())
        worker_rc_obj["run_id"] = run_rc
        worker_rc_obj["started_at"] = "2026-10-18T07:00:00.000000000Z"
        worker_rc_obj["finished_at"] = "2026-10-18T07:00:05.000000000Z"
        worker_rc_obj["observations"][0]["ocr_engine"] = "tesseract-5.5.1-rc1/deu_latf+deu"
        worker_rc_obj["run_record"]["run_id"] = run_rc
        worker_rc_obj["run_record"]["ocr_engine"] = "tesseract-5.5.1-rc1/deu_latf+deu"
        worker_rc_obj["run_record"]["engine_version"] = "5.5.1-rc1"
        worker_rc_obj["run_record"]["node_finished_at"] = "2026-10-18T07:00:05.000000000Z"
        worker_rc_file = self.work / "worker-rc1.json"
        worker_rc_file.write_text(c.canonical(worker_rc_obj) + "\n")
        c.ingest_worker(self.db, worker_rc_file, self.work / "worker-rc1.jsonl",
                        "worker-rc1", "worker-capture")

        import_rc = "20261018T070500000000Z-rc1-0000"
        import_rc_file = self.work / "import-rc1.json"
        import_rc_file.write_text(c.canonical({
            "run": import_rc,
            "at": "2026-10-18T07:05:00.000000000Z",
            "index_version": "pages-v20261018-rc1",
            "sources": [
                {"path": f"pages/{issue_id}.{run_rc}.parquet", "etag": "\"rc1\"", "outcome": "imported"},
                {"path": f"alto/{doc_id}.{run_rc}.xml", "etag": "\"rc2\"", "outcome": "imported"},
            ],
            "pages": [f"ocr-local/pages/sn83045462/{import_rc}.parquet"],
            "outcomes": f"ocr-local/outcomes/2026-10-18/{import_rc}.parquet",
        }) + "\n")
        c.ingest_import(self.db, import_rc_file, self.work / "imp-rc1.jsonl", "imp-rc1", "ocr-sync")

        release_rc_file = self.work / "release-rc1.json"
        release_rc_file.write_text(c.canonical({
            "schema": 1,
            "release_id": "v20261018-rc1",
            "decided_at": "2026-10-18T07:10:00.000000000Z",
            "decisions": [{
                "doc_id": doc_id,
                "run_id": run_rc,
                "import_id": import_rc,
                "committed_at": "2026-10-18T07:05:00.000000000Z",
                "decision": "accepted",
                "decision_reason": "rule_v1",
                "selected_source": "usnm-tesseract",
                "selected_engine": "tesseract-5.5.1-rc1/deu_latf+deu",
            }],
        }) + "\n")
        c.ingest_release(self.db, release_rc_file, self.work / "rel-rc1.jsonl",
                         "rel-rc1", "release-builder")

        hits_rc_file = self.work / "hits-rc1.json"
        hits_rc_file.write_text(c.canonical({
            "index_version": "pages-v20261018-rc1",
            "items": [{
                "doc_id": doc_id,
                "ocr": {"source": "usnm-tesseract", "engine": "tesseract-5.5.1-rc1/deu_latf+deu"},
            }],
        }) + "\n")
        c.ingest_search_provenance(
            self.db, hits_rc_file, self.work / "search-rc1.jsonl", "search-rc1",
            "public-hits", page_id, "2026-10-18T07:15:00Z",
            run_id=run_rc, release_id="v20261018-rc1", import_id=import_rc)
        trace_rc = c.trace(self.db, page_id, run_id=run_rc)
        self.assertTrue(trace_rc["accepted"])
        self.assertTrue(trace_rc["published"])
        self.assertTrue(trace_rc["publication_proof_complete"])


BOINC_JOB = ROOT / "crates/usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
BOINC_JOB_PAGE = "loc:sn00000001_1900-01-01_ed-1_seq-1"
BOINC_RUST = ROOT / "crates/usnm-boinc/src/lib.rs"
BOINC_CONTRACT = ROOT / "crates/usnm-ocr-contract/src/boinc.rs"


class BoincJournalTests(unittest.TestCase):
    """The per-job journal adapter. Fixtures are built from the contract crate's real Job fixture
    and the field lists of the bridge's Record and ResultManifest; no live journal was read."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="catalog-test-"))
        self.db = self.work / "catalog.sqlite"
        self.journal = self.work / "journal"
        self.job = json.loads(BOINC_JOB.read_text())

    def tearDown(self):
        shutil.rmtree(self.work)

    def record(self, job=None, **fields):
        record = {"job": job or self.job, "plan": "plan-a", "stage": "submitted",
                  "stamp": "20261010T120000000000Z", "error": None}
        record.update(fields)
        return record

    def result(self, job=None):
        job = job or self.job
        return {"v": job["v"], "job_id": job["id"], "scan_sha256": job["scan"]["sha256"],
                "engine": job["engine"], "text_sha256": "11" * 32, "alto_sha256": "22" * 32,
                "elapsed_ms": 4200, "completed_at": "2026-10-10T13:00:00Z"}

    def write(self, record, result=None):
        directory = self.journal / "jobs" / record["job"]["id"]
        (directory / "accepted").mkdir(parents=True)
        (directory / "record.json").write_text(json.dumps(record, indent=2))
        (directory / "page").write_bytes(b"not read")
        if result is not None:
            (directory / "accepted" / "result.json").write_text(json.dumps(result))

    def ingest(self, name="boinc-1", observed="2026-10-11T00:00:00Z"):
        return c.ingest_boinc_journal(self.db, self.journal, self.work / (name + ".jsonl"), name,
                                      "bridge-test-fixture", observed)

    def runs(self, **filters):
        return c.query(self.db, "boinc_run", filters, 100)["items"]

    def other_job(self, page, **changes):
        job = copy.deepcopy(self.job)
        job["message"]["page"] = page
        job.update(changes)
        job["id"] = c.boinc_job_identity(job)
        return job

    def test_a_result_with_the_default_kind_written_out_matches_a_job_without_it(self):
        # #2490: the bridge serializes the default kind away, so either spelling is the same engine.
        self.assertNotIn("kind", self.job["engine"])
        result = self.result()
        result["engine"] = dict(result["engine"], kind="tesseract")
        self.write(self.record(stage="published"), result)
        self.assertEqual(self.ingest()["inserted"], 1)
        self.assertEqual(self.runs()[0]["data"]["result"]["elapsed_ms"], 4200)

    def test_another_kind_in_the_result_is_still_rejected(self):
        result = self.result()
        result["engine"] = dict(result["engine"], kind="ndlocr-lite")
        self.write(self.record(stage="published"), result)
        with self.assertRaisesRegex(c.CatalogError, "does not match its job"):
            self.ingest()

    def test_a_journal_over_one_batch_is_ingested_in_parts_and_reruns_cleanly(self):
        # #2490: a journal over the batch limit used to fail whole. The limit is lowered here so
        # five jobs stand in for more than 10,000.
        for number in range(5):
            self.write(self.record(self.other_job("sn00000001/1900-01-01/ed-1/seq-%d" % (number + 2))))
        with mock.patch.object(c, "BOINC_PART_EVENTS", 2):
            first = self.ingest("big")
            self.assertEqual((first["inserted"], first["parts"], first["replayed"]), (5, 3, False))
            self.assertEqual(len(self.runs()), 5)
            parts = sorted(path.name for path in self.work.glob("big.p*.jsonl"))
            self.assertEqual(parts, ["big.p0001.jsonl", "big.p0002.jsonl", "big.p0003.jsonl"])
            self.assertFalse((self.work / "big.jsonl").exists())
            # A run cut short after its first part: the same read again finishes the rest.
            (self.work / "big.p0003.jsonl").unlink()
            (self.work / "big.p0002.jsonl").unlink()
            conn = sqlite3.connect(self.db)
            with conn:
                conn.execute("DELETE FROM latest WHERE event_id IN (SELECT event_id FROM events "
                             "WHERE batch_id IN ('big.p0002','big.p0003'))")
                conn.execute("DELETE FROM events WHERE batch_id IN ('big.p0002','big.p0003')")
                conn.execute("DELETE FROM batches WHERE batch_id IN ('big.p0002','big.p0003')")
            conn.close()
            again = self.ingest("big")
            self.assertEqual((again["inserted"], again["replayed_parts"]), (3, 1))
            self.assertEqual(self.ingest("big")["replayed"], True)
            self.assertEqual(len(self.runs()), 5)
            # A part file that differs from this read is refused, not overwritten.
            (self.work / "big.p0001.jsonl").write_text("{}\n")
            with self.assertRaisesRegex(c.CatalogError, "exists with other content"):
                self.ingest("big")

    def test_a_part_is_also_cut_by_size(self):
        for number in range(3):
            self.write(self.record(self.other_job("sn00000001/1900-01-01/ed-1/seq-%d" % (number + 2))))
        c.ingest_boinc_journal(self.work / "probe.sqlite", self.journal, self.work / "probe.jsonl", "probe",
                               "bridge-test-fixture", "2026-10-11T00:00:00Z")
        line = max(len(raw) + 1 for raw in (self.work / "probe.jsonl").read_bytes().splitlines())
        with mock.patch.object(c, "MAX_BATCH", 2 * line + 4):  # Two lines fit, two with suffixes do not.
            result = self.ingest("sized")
        self.assertEqual((result["inserted"], result["parts"]), (3, 3))
        # A read that fits one batch unsuffixed stays one batch, even at the edge.
        with mock.patch.object(c, "MAX_BATCH", 3 * line + 4):
            again = c.ingest_boinc_journal(self.work / "edge.sqlite", self.journal, self.work / "edge.jsonl",
                                           "edge", "bridge-test-fixture", "2026-10-11T00:00:00Z")
        self.assertEqual(again["parts"], 1)

    def test_a_batch_id_keeps_its_layout(self):
        self.write(self.record())
        self.ingest("layout")
        self.write(self.record(self.other_job("sn00000001/1900-01-01/ed-1/seq-2")))
        self.write(self.record(self.other_job("sn00000001/1900-01-01/ed-1/seq-3")))
        with mock.patch.object(c, "BOINC_PART_EVENTS", 2), \
                self.assertRaisesRegex(c.CatalogError, "another part layout"):
            c.ingest_boinc_journal(self.db, self.journal, self.work / "layout2.jsonl", "layout",
                                   "bridge-test-fixture", "2026-10-11T00:00:00Z")

    def test_a_fifo_at_the_evidence_path_is_refused_without_waiting(self):
        self.write(self.record())
        os.mkfifo(self.work / "fifo.jsonl")
        with self.assertRaisesRegex(c.CatalogError, "regular file"):
            self.ingest("fifo")

    def test_the_fixture_job_id_is_the_contract_crates_real_hash(self):
        self.assertEqual(c.boinc_job_identity(self.job), self.job["id"])

    def test_scores_read_as_the_rust_contract_reads_them(self):
        # The same values as legacy_score_tests in the contract crate (#2600).
        self.assertEqual(c.boinc_legacy_score(0.23529411764705882), 0.2352941176470588)
        self.assertEqual(c.boinc_legacy_score(32769.0 / 262144.0), 12500381469726562 / 1e17)
        for same in (0.17192268565615462, 0.1724137931034483, 0.1, 1.0 / 3.0, 0.0, 1.0, 2.5e-9, None):
            self.assertEqual(c.boinc_legacy_score(same), same)

    def test_an_affected_score_accepts_the_new_and_the_exact_id(self):
        job = json.loads(json.dumps(self.job))
        job["message"]["score"] = 0.23529411764705882
        new, exact = c.boinc_job_identity(job), c.boinc_job_identity(job, score=0.23529411764705882)
        self.assertNotEqual(new, exact)
        self.assertEqual(c.boinc_job_identities(job), {new, exact})

    def test_a_submitted_and_a_published_job_become_page_runs(self):
        published = self.other_job("sn00000001/1900-01-01/ed-1/seq-2")
        self.write(self.record(), None)
        self.write(self.record(published, stage="published"), self.result(published))
        self.assertEqual(self.ingest()["inserted"], 2)
        by_page = {item["page_id"]: item["data"] for item in self.runs()}
        first = by_page[BOINC_JOB_PAGE]
        self.assertEqual((first["status"], first["workunit"], first["result"], first["language"]),
                         ("submitted", "usnm_" + self.job["id"], None, "eng"))
        self.assertEqual(first["engine"], {"kind": "tesseract", **self.job["engine"]})
        self.assertEqual((first["scan_sha256"], first["scan_bytes"]), ("c" * 64, 10))
        done = by_page["loc:sn00000001_1900-01-01_ed-1_seq-2"]
        self.assertEqual(done["status"], "published")
        self.assertEqual(done["result"]["elapsed_ms"], 4200)
        self.assertEqual(c.query(self.db, "boinc_run", {"status": "published"})["items"][0]["data"]["job_id"],
                         published["id"])
        # It is run evidence for the page, not an engine run, an import or a release decision.
        self.assertEqual(c.query(self.db, "run", {})["items"], [])
        self.assertEqual(c.snapshot(self.db)["runs"], {"total": 0, "pages": 0})
        trace = c.trace(self.db, BOINC_JOB_PAGE)
        self.assertFalse(trace["accepted"])
        self.assertFalse(trace["published"])
        self.assertEqual([item["kind"] for item in c.page(self.db, BOINC_JOB_PAGE)["items"]], ["boinc_run"])

    def test_a_later_read_moves_the_stage_and_replay_is_exact(self):
        self.write(self.record())
        first = self.ingest("a", "2026-10-11T00:00:00Z")
        self.assertEqual(first["inserted"], 1)
        path = self.journal / "jobs" / self.job["id"] / "record.json"
        path.write_text(json.dumps(self.record(stage="published")))
        (path.parent / "accepted" / "result.json").write_text(json.dumps(self.result()))
        self.assertEqual(self.ingest("b", "2026-10-12T00:00:00Z")["inserted"], 1)
        (item,) = self.runs()
        self.assertEqual((item["data"]["status"], item["observed_at"][:10]), ("published", "2026-10-12"))
        # An older read arriving late does not move the page back.
        path.write_text(json.dumps(self.record(stage="reserved")))
        (path.parent / "accepted" / "result.json").unlink()
        self.ingest("c", "2026-10-09T00:00:00Z")
        self.assertEqual(self.runs()[0]["data"]["status"], "published")

    def test_failed_held_retry_line_and_bundled_jobs(self):
        failed = self.other_job("sn00000001/1900-01-01/ed-1/seq-3")
        retry = copy.deepcopy(failed)
        retry.update(v=2, attempt=1, retry_of=failed["id"], id="d" * 64)  # Retries' ids aren't recomputed.
        lines = copy.deepcopy(self.job)
        lines["message"]["language"] = "eng"
        lines.update(v=3, id="e" * 64, lines={"language": "chr", "psm": 13, "lines": [
            {"id": "l1", "box": [0, 0, 10, 10]}]})
        lines["engine"].update(psm=13)
        bundled = self.other_job("sn00000001/1900-01-01/ed-1/seq-4")
        self.write(self.record(failed, stage="failed", error="BOINC workunit failed for good",
                               terminal={"error_mask": 4, "no_output_files": False,
                                         "marker_sha256": "33" * 32}))
        ledger = {"batch_version": 1, "reason": "bulk", "language": "eng", "plan": "plan-a", "attempt": 1,
                  "request_day": None, "queued_at": "2026-10-10T12:00:00.000000Z"}
        self.write(self.record(retry, stage="reserved", retry={
            "previous_job": failed["id"], "previous_attempt": 0, "previous_workunit": "usnm_" + failed["id"],
            "previous_ledger": ledger, "terminal": {"error_mask": 4, "no_output_files": False,
                                                    "marker_sha256": "33" * 32},
            "previous_error": "failed", "app_version_num": 7, "reviewed_reason": "reviewed",
            # A native retry (#1919) keeps the parent's build and deadline and its one host.
            "native": {"previous_image": "sha256:" + "a" * 64, "previous_timeout_secs": 1800,
                       "target_host": 13}}))
        self.write(self.record(lines, stage="prepared"))
        self.write(self.record(bundled, stage="submitted", bundle="f" * 64, held="trust scope held"))
        self.assertEqual(self.ingest()["inserted"], 4)
        by_job = {item["data"]["job_id"]: item["data"] for item in self.runs()}
        self.assertEqual(by_job[failed["id"]]["failure"], {"error_mask": 4, "no_output_files": False})
        self.assertTrue(by_job[failed["id"]]["has_error"])
        self.assertEqual((by_job["d" * 64]["attempt"], by_job["d" * 64]["retry_of"]), (1, failed["id"]))
        self.assertTrue(by_job["e" * 64]["line_job"])
        self.assertEqual((by_job[bundled["id"]]["workunit"], by_job[bundled["id"]]["held"]),
                         ("usnm_ocrb_" + "f" * 64, True))

    def test_how_the_engine_ended_is_kept_as_class_status_and_signal_without_its_stderr(self):
        terminal = {"error_mask": 2, "no_output_files": False, "marker_sha256": "33" * 32}
        self.write(self.record(stage="failed", error="BOINC workunit failed for good", terminal=terminal,
                               engine_failure={"class": "signal", "signal": 11,
                                               "stderr_tail": "Segmentation fault in /home/someone/work"}))
        self.assertEqual(self.ingest()["inserted"], 1)
        (item,) = self.runs()
        self.assertEqual(item["data"]["failure"], {"error_mask": 2, "no_output_files": False, "engine": {
            "class": "signal", "exit_status": None, "signal": 11}})
        self.assertNotIn("someone", json.dumps(c.query(self.db, "boinc_run", {})["items"]))
        self.assertNotIn("someone", (self.work / "boinc-1.jsonl").read_text())
        for bad, terminal_of in (({"class": "crashed"}, terminal), ({"class": "exit", "host": 13}, terminal),
                                 ({"class": "exit", "exit_status": "1"}, terminal),
                                 ({"class": "exit", "stderr_tail": "x" * 401}, terminal),
                                 ({"exit_status": 1}, terminal), ({"class": "exit"}, None)):
            extra = {} if terminal_of is None else {"terminal": terminal_of}
            shutil.rmtree(self.journal, ignore_errors=True)
            self.write(self.record(stage="failed", error="failed", engine_failure=bad, **extra))
            with self.assertRaises(c.CatalogError):
                self.ingest("bad")

    def test_the_failed_results_exit_status_is_read_and_not_kept(self):
        terminal = {"error_mask": 2, "no_output_files": False, "marker_sha256": "33" * 32}
        self.write(self.record(stage="failed", error="BOINC workunit failed for good", terminal=terminal,
                               engine_failure={"class": "exit", "exit_status": 3}, result_exit_status=117))
        self.assertEqual(self.ingest()["inserted"], 1)
        (item,) = self.runs()
        self.assertEqual(item["data"]["failure"], {"error_mask": 2, "no_output_files": False, "engine": {
            "class": "exit", "exit_status": 3, "signal": None}})
        self.assertNotIn("result_exit_status", json.dumps(item["data"]))
        self.assertNotIn("result_exit_status", (self.work / "boinc-1.jsonl").read_text())
        # The exit status alone (no readable failure line) changes nothing in the projection.
        shutil.rmtree(self.journal, ignore_errors=True)
        self.write(self.record(stage="failed", error="failed", terminal=terminal, result_exit_status=-1))
        self.ingest("alone")
        self.assertEqual(self.runs()[0]["data"]["failure"], {"error_mask": 2, "no_output_files": False})
        for bad in ("1", 1.0, True, 2147483648, -2147483649, [1]):
            shutil.rmtree(self.journal, ignore_errors=True)
            self.write(self.record(stage="failed", error="failed", terminal=terminal, result_exit_status=bad))
            with self.assertRaises(c.CatalogError):
                self.ingest("bad")

    def test_the_exporter_build_is_read_and_not_kept(self):
        self.write(self.record(exporter_build="ab" * 20))
        self.assertEqual(self.ingest()["inserted"], 1)
        self.assertNotIn("exporter_build", json.dumps(self.runs()[0]["data"]))
        for bad in ("ab", "AB" * 20, 1, True):
            shutil.rmtree(self.journal, ignore_errors=True)
            self.write(self.record(exporter_build=bad))
            with self.assertRaises(c.CatalogError):
                self.ingest("bad")

    def test_a_cut_re_reads_marker_is_read_and_not_kept(self):
        # #2122: the bridge marks a listed page of a column-cut plan with the list's sha256.
        cut = copy.deepcopy(self.job)
        cut["engine"]["column_cut"] = True
        cut["id"] = c.boinc_job_identity(cut)
        self.write(self.record(cut, reread="ab" * 32))
        self.assertEqual(self.ingest()["inserted"], 1)
        (item,) = self.runs()
        self.assertTrue(item["data"]["engine"]["column_cut"])
        self.assertNotIn("reread", json.dumps(item["data"]))
        self.assertNotIn("reread", (self.work / "boinc-1.jsonl").read_text())
        # A marker on a whole-page read, or one that is not a sha256, is refused.
        for job, bad in ((self.job, "ab" * 32), (cut, "AB" * 32), (cut, "ab" * 31), (cut, 1), (cut, ["ab" * 32])):
            shutil.rmtree(self.journal, ignore_errors=True)
            self.write(self.record(job, reread=bad))
            with self.subTest(bad=bad), self.assertRaisesRegex(c.CatalogError, "re-read marker"):
                self.ingest("bad")

    def test_failed_jobs_are_counted_by_class_and_profile(self):
        terminal = {"error_mask": 2, "no_output_files": False, "marker_sha256": "33" * 32}
        failed = lambda job, retry=None, **failure: self.record(
            job=job, stage="failed", error="BOINC workunit failed for good", terminal=terminal,
            **({"retry": retry} if retry else {}), **({"engine_failure": failure} if failure else {}))
        profile = self.job["engine"]["profile"]
        other = {**self.job["engine"], "profile": profile + "x"}
        first = self.other_job("sn00000001/1900-01-01/ed-1/seq-2")
        retry = copy.deepcopy(first)
        retry.update(v=2, attempt=1, retry_of=first["id"], id="d" * 64)  # Retries' ids aren't recomputed.
        self.write(failed(self.job))  # No class recorded.
        self.write(failed(first, **{"class": "timeout"}))
        ledger = {"batch_version": 1, "reason": "bulk", "language": "eng", "plan": "plan-a", "attempt": 1,
                  "request_day": None, "queued_at": "2026-10-10T12:00:00.000000Z"}
        # The same page again: two jobs, one page.
        self.write(failed(retry, retry={
            "previous_job": first["id"], "previous_attempt": 0, "previous_workunit": "usnm_" + first["id"],
            "previous_ledger": ledger, "terminal": terminal, "previous_error": "failed",
            "app_version_num": 7, "reviewed_reason": "reviewed"}, **{"class": "timeout"}))
        self.write(failed(self.other_job("sn00000001/1900-01-01/ed-1/seq-3"),
                          **{"class": "signal", "signal": 11, "stderr_tail": "Segmentation fault"}))
        self.write(failed(self.other_job("sn00000001/1900-01-01/ed-1/seq-4", engine=other),
                          **{"class": "timeout"}))
        self.write(self.record(job=self.other_job("sn00000001/1900-01-01/ed-1/seq-5")))  # Not failed.
        self.assertEqual(self.ingest()["inserted"], 6)
        source = "bridge-test-fixture"
        expected = {"sources": [{"source": source, "jobs": 5}], "items": [
            {"source": source, "class": None, "profile": profile, "jobs": 1, "pages": 1},
            {"source": source, "class": "signal", "profile": profile, "jobs": 1, "pages": 1},
            {"source": source, "class": "timeout", "profile": profile, "jobs": 2, "pages": 1},
            {"source": source, "class": "timeout", "profile": profile + "x", "jobs": 1, "pages": 1}]}
        self.assertEqual(c.boinc_failures(self.db, {}), expected)
        self.assertEqual(c.boinc_failures(self.db, {"source": source}), expected)
        self.assertEqual(c.boinc_failures(self.db, {"source": "another"}), {"sources": [], "items": []})
        self.assertNotIn("Segmentation", json.dumps(c.boinc_failures(self.db, {})))
        # The same journal read under a second source: each source keeps its own counts and total.
        c.ingest_boinc_journal(self.db, self.journal, self.work / "again.jsonl", "again", "bridge-test-other",
                               "2026-10-11T00:00:00Z")
        both = c.boinc_failures(self.db, {})
        self.assertEqual(both["sources"], [{"source": source, "jobs": 5},
                                           {"source": "bridge-test-other", "jobs": 5}])
        self.assertEqual([item for item in both["items"] if item["source"] == source], expected["items"])
        self.assertEqual(len(both["items"]), 8)
        self.assertNotIn("jobs", both)
        self.assertEqual(c.boinc_failures(self.db, {"source": source}), expected)
        # A later read in which a job is no longer failed moves it out of the counts.
        shutil.rmtree(self.journal)
        self.write(self.record(job=self.job, stage="published"), self.result())
        self.ingest("boinc-2", "2026-10-12T00:00:00Z")
        self.assertEqual(c.boinc_failures(self.db, {"source": source})["sources"], [{"source": source, "jobs": 4}])
        for filters in ({"status": "failed"}, {"page_id": BOINC_JOB_PAGE}, {"source": "not a token"}):
            with self.assertRaises(c.CatalogError):
                c.boinc_failures(self.db, filters)
        with mock.patch.object(c, "MAX_BOINC_FAILURE_GROUPS", 2), self.assertRaises(c.CatalogError):
            c.boinc_failures(self.db, {})
        listed = json.loads(subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(self.db), "query", "boinc_failures", "--source", source],
            cwd=ROOT, capture_output=True, text=True, timeout=10, check=True).stdout)
        self.assertEqual(listed["sources"], [{"source": source, "jobs": 4}])

    def test_no_free_text_scan_url_or_ledger_is_kept(self):
        self.write(self.record(error="a volunteer wrote this", ledger={"batch_version": 1}))
        self.ingest()
        for text in ((self.work / "boinc-1.jsonl").read_text(),
                     json.dumps(c.query(self.db, "boinc_run", {})["items"])):
            for leftover in ("volunteer", "tile.loc.gov", "ledger", "plan-a-secret", "iiif"):
                self.assertNotIn(leftover, text)

    def test_the_adapter_reads_only_the_record_and_the_accepted_result(self):
        self.write(self.record(), self.result())
        directory = self.journal / "jobs" / self.job["id"]
        (directory / "request.json").write_text("not json at all")
        (directory / "accepted" / "layout.xml").write_bytes(b"\xff" * 100)
        opened = []
        real = os.open

        def spy(path, *args, **kwargs):
            if str(self.journal) in str(path):
                opened.append(Path(path).name)
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=spy):
            self.ingest()
        self.assertEqual(sorted(opened), ["record.json", "result.json"])

    def test_a_controller_retry_journal_carries_its_provenance(self):
        # #1938: the note a controller-side retry keeps is checked like the rest of the journal.
        def ingest_retry(provenance, native=None, tag="ok"):
            shutil.rmtree(self.journal, ignore_errors=True)
            failed = self.other_job("sn00000001/1900-01-01/ed-1/seq-3")
            retry = copy.deepcopy(failed)
            retry.update(v=2, attempt=1, retry_of=failed["id"], id="d" * 64)
            terminal = {"error_mask": 2, "no_output_files": False, "marker_sha256": "33" * 32}
            self.write(self.record(failed, stage="failed", error="failed for good", terminal=terminal))
            ledger = {"batch_version": 1, "reason": "bulk", "language": "eng", "plan": "plan-a", "attempt": 1,
                      "request_day": None, "queued_at": "2026-10-10T12:00:00.000000Z"}
            body = {"previous_job": failed["id"], "previous_attempt": 0,
                    "previous_workunit": "usnm_" + failed["id"], "previous_ledger": ledger,
                    "terminal": terminal, "previous_error": "failed", "app_version_num": 7,
                    "reviewed_reason": "reviewed"}
            if provenance is not None:
                body["provenance"] = {**provenance, "retry_of": provenance.get("retry_of", failed["id"])}
            if native is not None:
                body["native"] = native
            self.write(self.record(retry, stage="reserved", retry=body))
            return self.ingest(tag)

        good = {"parent_image": "sha256:" + "a" * 64, "reason": "slow-class", "target_hosts": [1, 9]}
        self.assertEqual(ingest_retry(good)["inserted"], 2)
        # With no hosts it is for the pool (the same jobs, so nothing new is inserted).
        ingest_retry({k: v for k, v in good.items() if k != "target_hosts"}, tag="pool")
        bad = {
            "parent image is a tag": {**good, "parent_image": "latest"},
            "unknown reason": {**good, "reason": "because"},
            "hosts are not sorted": {**good, "target_hosts": [9, 1]},
            "a host is zero": {**good, "target_hosts": [0]},
            "retry_of is another job": {**good, "retry_of": "b" * 64},
            "unknown field": {**good, "who": "me"},
        }
        for name, provenance in bad.items():
            with self.subTest(name), self.assertRaises(c.CatalogError):
                ingest_retry(provenance, tag="bad-" + name.replace(" ", "-"))
        with self.assertRaises(c.CatalogError):
            ingest_retry(good, native={"previous_image": "sha256:" + "a" * 64,
                                       "previous_timeout_secs": 1800, "target_host": 13}, tag="both")

    def test_a_platform_reroute_retry_carries_both_notes(self):
        # #1919: a page another platform's build failed is re-read natively on the one host named,
        # so its journal has the native note and a provenance naming the parent platform (#2490).
        def ingest_reroute(provenance=None, native=None, tag="ok"):
            shutil.rmtree(self.journal, ignore_errors=True)
            failed = self.other_job("sn00000001/1900-01-01/ed-1/seq-3")
            retry = copy.deepcopy(failed)
            retry.update(v=2, attempt=1, retry_of=failed["id"], id="d" * 64)
            parent_image = "sha256:" + "c" * 64
            self.assertNotEqual(retry["engine"]["image"], parent_image)
            native = {"previous_image": parent_image, "target_host": 13,
                      "previous_timeout_secs": retry["engine"]["timeout_secs"], **(native or {})}
            provenance = {"retry_of": failed["id"], "parent_image": parent_image,
                          "reason": "platform-reroute", "target_hosts": [13],
                          "parent_platform": "windows_x86_64", **(provenance or {})}
            provenance = {k: v for k, v in provenance.items() if v is not None}
            terminal = {"error_mask": 2, "no_output_files": False, "marker_sha256": "33" * 32}
            self.write(self.record(failed, stage="failed", error="failed for good", terminal=terminal))
            ledger = {"batch_version": 1, "reason": "bulk", "language": "eng", "plan": "plan-a", "attempt": 1,
                      "request_day": None, "queued_at": "2026-10-10T12:00:00.000000Z"}
            body = {"previous_job": failed["id"], "previous_attempt": 0,
                    "previous_workunit": "usnm_" + failed["id"], "previous_ledger": ledger,
                    "terminal": terminal, "previous_error": "failed", "app_version_num": 7,
                    "reviewed_reason": "reviewed", "native": native, "provenance": provenance}
            self.write(self.record(retry, stage="reserved", retry=body))
            return self.ingest(tag)

        self.assertEqual(ingest_reroute()["inserted"], 2)
        bad = {
            "platform is upper case": ({"parent_platform": "Windows"}, None),
            "platform is empty": ({"parent_platform": ""}, None),
            "platform is too long": ({"parent_platform": "x" * 33}, None),
            "platform is not a string": ({"parent_platform": 7}, None),
            "platform without the re-route reason": ({"reason": "slow-class"}, None),
            "re-route reason without a platform": ({"parent_platform": None}, None),
            "host is not the native host": ({"target_hosts": [14]}, None),
            "parent image is not the native one": ({"parent_image": "sha256:" + "b" * 64}, None),
            "deadline is not the parent's": (None, {"previous_timeout_secs": 1}),
            "more than 64 hosts": ({"target_hosts": list(range(1, 66))}, None),
        }
        for name, (provenance, native) in bad.items():
            with self.subTest(name), self.assertRaises(c.CatalogError):
                ingest_reroute(provenance, native, tag="bad-" + name.replace(" ", "-"))

    def test_a_half_prepared_job_directory_is_skipped_and_counted(self):
        self.write(self.record())
        (self.journal / "jobs" / ("9" * 64)).mkdir()
        result = self.ingest()
        self.assertEqual((result["inserted"], result["skipped"]), (1, 1))

    def test_a_journal_that_the_bridge_would_reject_fails_the_whole_batch(self):
        def tamper(mutate):
            shutil.rmtree(self.journal, ignore_errors=True)
            record, result = self.record(), self.result()
            mutate(record, result)
            self.write(record, result)
        cases = {
            "unknown record field": lambda r, x: r.update(owner="x"),
            "unknown stage": lambda r, x: r.update(stage="done"),
            "job id is not its hash": lambda r, x: r["job"].update(batch_version=2),
            "result for another job": lambda r, x: x.update(job_id="a" * 64),
            "result for another scan": lambda r, x: x.update(scan_sha256="a" * 64),
            "result engine differs": lambda r, x: x["engine"].update(version="9"),
            "short result checksum": lambda r, x: x.update(text_sha256="11"),
            "page is not a page key": lambda r, x: r["job"]["message"].update(page="a/b"),
            "unknown reason": lambda r, x: r["job"]["message"].update(reason="other"),
            "worker image is a tag": lambda r, x: r["job"]["engine"].update(image="latest"),
        }
        for name, mutate in cases.items():
            with self.subTest(name), self.assertRaises(c.CatalogError):
                tamper(mutate)
                self.ingest("bad-" + name.replace(" ", "-"))
        self.assertFalse(self.db.exists() and c.query(self.db, "boinc_run", {})["items"])

    def test_a_directory_named_for_another_job_is_rejected(self):
        self.write(self.record())
        jobs = self.journal / "jobs"
        (jobs / self.job["id"]).rename(jobs / ("a" * 64))
        with self.assertRaises(c.CatalogError):
            self.ingest()

    def test_symlinks_and_oversized_files_are_rejected(self):
        self.write(self.record())
        record = self.journal / "jobs" / self.job["id"] / "record.json"
        real = self.work / "elsewhere.json"
        real.write_text(record.read_text())
        record.unlink()
        record.symlink_to(real)
        with self.assertRaises((c.CatalogError, OSError)):
            self.ingest()
        record.unlink()
        record.write_text(" " * (c.BOINC_RECORD_BYTES + 1))
        with self.assertRaises(c.CatalogError):
            self.ingest("big")

    def test_an_empty_or_missing_journal_is_an_error(self):
        with self.assertRaises(c.CatalogError):
            self.ingest()
        (self.journal / "jobs").mkdir(parents=True)
        with self.assertRaises(c.CatalogError):
            self.ingest()

    def test_the_payload_is_validated_when_it_is_ingested_by_hand_too(self):
        self.write(self.record())
        self.ingest()
        good = self.runs()[0]["data"]
        wrapper = {"schema_version": 1, "batch_id": "b1", "event_id": "h1", "kind": "boinc_run",
                   "source": "hand", "observed_at": T0, "page_id": BOINC_JOB_PAGE, "payload": good}
        c.validate_event(wrapper)
        for change in ({"page_id": "sn1_x"}, {"page_id": None},
                       {"payload": dict(good, status="accepted")},
                       {"payload": dict(good, scan_url="https://x.example/")},
                       {"payload": dict(good, workunit="usnm_" + "a" * 64)},
                       {"payload": dict(good, attempt=1)},
                       {"payload": dict(good, held="yes")}):
            with self.subTest(change), self.assertRaises(c.CatalogError):
                c.validate_event(dict(wrapper, **change))

    def test_cli_imports_and_lists_the_journal(self):
        self.write(self.record())
        out = self.work / "cli.jsonl"
        runner = lambda *args: json.loads(subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(self.db), *args], cwd=ROOT, capture_output=True,
            text=True, timeout=10, check=True).stdout)
        result = runner("ingest-boinc-journal", "--journal", str(self.journal), "--evidence-out", str(out),
                        "--batch-id", "cli-1", "--source", "bridge-test-fixture",
                        "--observed-at", "2026-10-11T00:00:00Z")
        self.assertEqual((result["inserted"], result["skipped"]), (1, 0))
        listed = runner("query", "boinc_run", "--status", "submitted")
        self.assertEqual([item["page_id"] for item in listed["items"]], [BOINC_JOB_PAGE])

    def test_field_lists_match_the_bridge_sources(self):
        def fields(source, name):
            body = source.split("pub struct " + name + " {", 1)[1].split("\n}", 1)[0]
            return set(re.findall(r"^    pub (\w+):", body, re.MULTILINE))
        lib, contract = BOINC_RUST.read_text(), BOINC_CONTRACT.read_text()
        self.assertEqual(c.BOINC_RECORD_FIELDS, fields(lib, "Record"))
        self.assertEqual(c.BOINC_JOB_FIELDS, fields(contract, "Job"))
        self.assertEqual(c.BOINC_SCAN_FIELDS, fields(contract, "Scan"))
        self.assertEqual(c.BOINC_ENGINE_FIELDS, fields(contract, "Engine"))
        self.assertEqual(c.BOINC_RESULT_FIELDS, fields(contract, "ResultManifest"))
        self.assertEqual(c.BOINC_MESSAGE_FIELDS, fields(
            (ROOT / "crates/usnm-ocr-contract/src/message.rs").read_text(), "OcrMessage"))
        stages = lib.split("pub enum Stage {", 1)[1].split("}", 1)[0]
        self.assertEqual(c.BOINC_STAGES, tuple(w.lower() for w in re.findall(r"^\s+(\w+),", stages, re.MULTILINE)))
        self.assertEqual({"error_mask", "no_output_files", "marker_sha256"}, fields(lib, "TerminalFailure"))
        self.assertEqual(c.BOINC_RETRY_FIELDS, fields((ROOT / "crates/usnm-boinc/src/retry.rs").read_text(), "Retry"))
        # Field order matters to the job hash: the adapter's order lists are the structs' orders.
        for name, order in (("Scan", c.BOINC_SCAN_ORDER), ("Engine", c.BOINC_ENGINE_ORDER)):
            body = contract.split("pub struct " + name + " {", 1)[1].split("\n}", 1)[0]
            self.assertEqual(tuple(re.findall(r"^    pub (\w+):", body, re.MULTILINE)), order)
        self.assertEqual(c.BOINC_LINE_PSM, int(re.search(r"LINE_PSM: u8 = (\d+)", contract).group(1)))
        self.assertEqual(c.BOINC_LINE_LANGUAGES, tuple(re.findall(
            r'"(\w+)"', re.search(r"LINE_LANGUAGES: &\[&str\] = &\[(.*?)\]", contract).group(1))))

    def test_a_reordered_but_unchanged_job_keeps_its_identity(self):
        job = json.loads(BOINC_JOB.read_text())
        job["scan"] = dict(sorted(job["scan"].items()))
        job["engine"] = dict(sorted(job["engine"].items()))
        self.write(self.record(job))
        self.assertEqual(self.ingest()["inserted"], 1)

    def test_column_cut_is_in_the_identity_only_when_on(self):
        # #2122: a legacy job (no column_cut) and one written out with column_cut false share the
        # bridge's id; a cut job has its own, and its projection says it was cut.
        legacy = copy.deepcopy(self.job)
        self.assertNotIn("column_cut", legacy["engine"])
        self.assertEqual(c.boinc_job_identity(legacy), legacy["id"])
        off = copy.deepcopy(legacy)
        off["engine"]["column_cut"] = False
        self.assertEqual(c.boinc_job_identity(off), legacy["id"])
        cut = copy.deepcopy(legacy)
        cut["engine"]["column_cut"] = True
        cut["id"] = c.boinc_job_identity(cut)
        self.assertNotEqual(cut["id"], legacy["id"])
        for job, flag in ((legacy, None), (off, None), (cut, True)):
            with self.subTest(flag=flag, written=job["engine"].get("column_cut")):
                page_id, projection = c.adapt_boinc_record(self.record(job), job["id"])
                self.assertEqual(projection["engine"].get("column_cut"), flag)
                c.check_boinc_run(projection, page_id)
        for bad in (1, "true", None):
            job = copy.deepcopy(legacy)
            job["engine"]["column_cut"] = bad
            with self.subTest(bad=bad), self.assertRaises(c.CatalogError):
                c.adapt_boinc_record(self.record(job), job["id"])
        page_id, projection = c.adapt_boinc_record(self.record(cut), cut["id"])
        projection["engine"]["column_cut"] = False
        with self.assertRaisesRegex(c.CatalogError, "column_cut"):
            c.check_boinc_run(projection, page_id)

    def test_a_default_column_cut_matches_its_result_either_way(self):
        # The bridge compares engines as structs: column_cut false written out equals it left
        # out, on the record's job or on the result's engine, and true matches only true.
        legacy = copy.deepcopy(self.job)
        off = copy.deepcopy(legacy)
        off["engine"]["column_cut"] = False
        for job, result_engine in ((legacy, off["engine"]), (off, legacy["engine"])):
            with self.subTest(job=job["engine"].get("column_cut"), result=result_engine.get("column_cut")):
                result = dict(self.result(job), engine=copy.deepcopy(result_engine))
                _, projection = c.adapt_boinc_record(self.record(job, stage="published"), job["id"], result)
                self.assertIsNotNone(projection["result"])
        cut = copy.deepcopy(legacy)
        cut["engine"]["column_cut"] = True
        cut["id"] = c.boinc_job_identity(cut)
        with self.assertRaisesRegex(c.CatalogError, "does not match its job"):
            c.adapt_boinc_record(self.record(cut, stage="published"), cut["id"],
                                 dict(self.result(cut), engine=copy.deepcopy(off["engine"])))
        c.adapt_boinc_record(self.record(cut, stage="published"), cut["id"], self.result(cut))
        # Rust's Engine takes only a bool: 0, 1 and "true" on the result's engine are refused.
        for job in (legacy, cut):
            for bad in (0, 1, "true"):
                engine = dict(copy.deepcopy(job["engine"]), column_cut=bad)
                with self.subTest(job=job["engine"].get("column_cut"), bad=bad), \
                        self.assertRaisesRegex(c.CatalogError, "invalid BOINC column_cut"):
                    c.adapt_boinc_record(self.record(job, stage="published"), job["id"],
                                         dict(self.result(job), engine=engine))

    def test_a_hand_ingested_run_takes_the_cut_only_on_a_tesseract_page_job(self):
        cut = copy.deepcopy(self.job)
        cut["engine"]["column_cut"] = True
        cut["id"] = c.boinc_job_identity(cut)
        page_id, projection = c.adapt_boinc_record(self.record(cut), cut["id"])
        c.check_boinc_run(copy.deepcopy(projection), page_id)
        line = copy.deepcopy(projection)
        line["line_job"] = True
        ndlocr = copy.deepcopy(projection)
        ndlocr["engine"]["kind"] = "ndlocr-lite"
        for bad in (line, ndlocr):
            with self.assertRaisesRegex(c.CatalogError, "Tesseract page jobs only"):
                c.check_boinc_run(bad, page_id)

    def test_findings_the_bridge_would_reject_fail_the_batch(self):
        def case(mutate):
            shutil.rmtree(self.journal, ignore_errors=True)
            job, record = copy.deepcopy(self.job), self.record()
            mutate(job, record)
            job["id"] = c.boinc_job_identity(job)
            record["job"] = job
            self.write(record)
        def unsupported_version(job, record):
            job["v"] = 99
        def retry_missing_its_journal(job, record):
            job.update(v=2, attempt=1, retry_of="d" * 64)
        def retry_with_partial_journal(job, record):
            job.update(v=2, attempt=1, retry_of="d" * 64)
            record["retry"] = {"previous_job": "d" * 64}
        def line_job_with_the_wrong_psm(job, record):
            job.update(v=3, lines={"language": "chr", "psm": 7, "lines": [{"id": "a", "box": [0, 0, 5, 5]}]})
            job["engine"]["psm"] = 7
        def line_job_with_no_lines(job, record):
            job.update(v=3, lines={"language": "chr", "psm": 13, "lines": []})
            job["engine"]["psm"] = 13
        def page_job_with_the_wrong_psm(job, record):
            job["engine"]["psm"] = 6
        def japanese_page_on_tesseract(job, record):
            job["message"]["language"] = "jpn"
        def scan_off_loc(job, record):
            job["scan"]["url"] = "https://example.com/x.jp2"
        def column_cut_on_a_line_job(job, record):
            line_job_with_the_wrong_psm(job, record)
            job["lines"]["psm"] = job["engine"]["psm"] = 13
            job["lines"]["language"], job["message"]["language"] = "chr", "chr"
            job["engine"]["column_cut"] = True
        def column_cut_on_ndlocr(job, record):
            job["message"]["language"] = "jpn"
            job["engine"].update(kind="ndlocr-lite", column_cut=True)
        for mutate in (unsupported_version, retry_missing_its_journal, retry_with_partial_journal,
                       line_job_with_the_wrong_psm, line_job_with_no_lines, page_job_with_the_wrong_psm,
                       japanese_page_on_tesseract, scan_off_loc, column_cut_on_a_line_job,
                       column_cut_on_ndlocr):
            with self.subTest(mutate.__name__), self.assertRaises(c.CatalogError):
                case(mutate)
                self.ingest("bad-" + mutate.__name__.replace("_", "-"))

    def test_a_null_lines_field_is_a_page_job_and_keeps_its_hash_check(self):
        job = copy.deepcopy(self.job)
        job["lines"] = None
        self.write(self.record(job))
        self.assertEqual(self.ingest()["inserted"], 1)
        self.assertIs(self.runs()[0]["data"]["line_job"], False)
        shutil.rmtree(self.journal)
        job["id"] = "a" * 64  # A forged id is rejected, not waved through as a line job.
        self.write(self.record(job))
        with self.assertRaises(c.CatalogError):
            self.ingest("forged")

    def test_a_slash_separated_page_id_is_not_accepted(self):
        self.write(self.record())
        self.ingest()
        good = self.runs()[0]["data"]
        wrapper = {"schema_version": 1, "batch_id": "b1", "event_id": "h1", "kind": "boinc_run",
                   "source": "hand", "observed_at": T0, "payload": good}
        with self.assertRaises(c.CatalogError):
            c.validate_event(dict(wrapper, page_id="loc:sn00000001/1900-01-01/ed-1/seq-1"))

    def test_a_named_pipe_and_a_symlinked_accepted_directory_fail_rather_than_hang(self):
        self.write(self.record())
        directory = self.journal / "jobs" / self.job["id"]
        (directory / "record.json").unlink()
        os.mkfifo(directory / "record.json")
        with self.assertRaises(c.CatalogError):
            self.ingest()
        (directory / "record.json").unlink()
        (directory / "record.json").write_text(json.dumps(self.record()))
        outside = self.work / "outside"
        outside.mkdir()
        (outside / "result.json").write_text(json.dumps(self.result()))
        shutil.rmtree(directory / "accepted")
        (directory / "accepted").symlink_to(outside)
        with self.assertRaises(c.CatalogError):
            self.ingest("linked")


if __name__ == "__main__":
    unittest.main()
