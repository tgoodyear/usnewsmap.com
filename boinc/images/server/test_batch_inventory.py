import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("batch_inventory", Path(__file__).with_name("batch-inventory.py"))
inventory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inventory)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="inventory-test-"))
        self.results = self.root / "results"
        self.results.mkdir()
        self.job = "a" * 64
        directory = self.root / "jobs" / self.job
        directory.mkdir(parents=True)
        (directory / "record.json").write_text(json.dumps({
            "job": {"id": self.job}, "stage": "submitted",
        }))
        self.spool = self.results / "batch1"
        self.spool.mkdir()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.root)

    def payload(self):
        return inventory.inventory(self.root, self.results, [3, 2], "b" * 32)

    def write(self, suffix):
        (self.spool / ("usnm_" + self.job + suffix)).write_text("test")

    def test_requires_complete_outputs_and_counts_all_apps(self):
        self.write("__file_result.json")
        self.assertIsNone(self.payload()["jobs"][self.job]["spool"])
        self.write("__file_text.txt")
        self.write("__file_layout.xml")
        result = self.payload()
        self.assertEqual(result["pending_workunits"], 3)
        self.assertEqual(result["active_hosts"], 2)
        self.assertEqual(result["jobs"][self.job]["spool"], str(self.spool))
        self.assertIn("assimilate_state != 2", inventory.QUERY)
        self.assertNotIn("DELETE", inventory.QUERY)

    def test_terminal_markers_do_not_require_outputs(self):
        self.write("_error")
        self.assertEqual(self.payload()["jobs"][self.job]["spool"], str(self.spool))

    def test_the_trials_batch_is_passed_over(self):
        # Trials have a batch of their own (docs/boinc/apps/trial-models.md). Even a job's own
        # complete outputs are not taken from there, and production's batches still are.
        trials = self.results / str(inventory.TRIAL_BATCH)
        self.spool = trials
        trials.mkdir()
        for suffix in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
            self.write(suffix)
        for trial in (self.job, "c" * 64):
            for suffix in ("__file_result.json", "__file_texts.bin", "__file_layouts.bin", "_error"):
                (trials / f"usnm_trial_{trial}{suffix}").write_text("test")
        self.assertEqual(self.payload()["jobs"], {self.job: {"stage": "submitted", "spool": None}})
        self.spool = self.results / "1"
        self.spool.mkdir()
        for suffix in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
            self.write(suffix)
        self.assertEqual(self.payload()["jobs"],
                         {self.job: {"stage": "submitted", "spool": str(self.spool)}})
        # Nor does a trial's name pass for a production workunit's.
        pattern = re.search("REGEXP '([^']+)'", inventory.QUERY)[1]
        self.assertTrue(re.search(pattern, "usnm_" + self.job))
        self.assertIsNone(re.search(pattern, "usnm_trial_" + self.job))

    def test_the_count_of_each_app_leaves_trials_out(self):
        # The one statement in SQLite; InventorySQLTests runs the whole query in MySQL.
        count, = (q for q in inventory.query().split(";") if "SELECT 'app'" in q)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
CREATE TABLE app (id INTEGER, name TEXT);
CREATE TABLE workunit (appid INTEGER, batch INTEGER, assimilate_state INTEGER);
INSERT INTO app VALUES (1, 'usnm_ocr'), (2, 'usnm_qwen');
INSERT INTO workunit VALUES (1, 0, 0), (1, 1, 1), (1, 1, 2), (2, 8, 0), (1, 7301, 0), (1, 7301, 1);
""")
            self.assertEqual(db.execute(count).fetchall(), [("app", "usnm_ocr", 2), ("app", "usnm_qwen", 1)])

    def test_a_stranded_trial_is_no_apps_stale_assignment(self):
        # Unit 2 is a trial that its one computer never asked for. StaleAssignedSQLTests has the
        # other cases.
        with closing(sqlite3.connect(":memory:")) as db:
            db.create_function("UNIX_TIMESTAMP", 0, lambda: 2000)
            db.executescript("""
CREATE TABLE app (id INTEGER, name TEXT);
CREATE TABLE workunit (id INTEGER, appid INTEGER, batch INTEGER, create_time INTEGER, delay_bound INTEGER,
 transitioner_flags INTEGER, error_mask INTEGER, canonical_resultid INTEGER);
CREATE TABLE assignment (workunitid INTEGER, target_type INTEGER, target_id INTEGER);
CREATE TABLE result (id INTEGER, workunitid INTEGER);
INSERT INTO app VALUES (1, 'usnm_ocr');
INSERT INTO workunit VALUES (1, 1, 1, 1000, 900, 2, 0, 0), (2, 1, 7301, 1000, 900, 2, 0, 0);
INSERT INTO assignment VALUES (1, 1, 13), (2, 1, 13);
""")
            self.assertEqual(db.execute(inventory.STALE_ASSIGNED_QUERY).fetchall(), [("stale", "usnm_ocr", 1)])

    def test_an_exact_only_settle_marker_in_results_0_is_a_failed_spool(self):
        # #2600: the server settles a reserved exact-only job with this marker in results/0.
        (self.root / "jobs" / self.job / "record.json").write_text(json.dumps({
            "job": {"id": self.job}, "stage": "reserved",
        }))
        spool = self.results / "0"
        spool.mkdir()
        (spool / ("usnm_" + self.job + "_no_output_files")).write_text("exact-only")
        job = self.payload()["jobs"][self.job]
        self.assertEqual((job["stage"], job["spool"], job.get("spool_failed")),
                         ("reserved", str(spool), True))

    def test_a_reserved_job_the_server_refused_says_when(self):
        at = "2026-12-21T10:00:00+00:00"
        (self.root / "gate/refused").mkdir(parents=True)
        (self.root / "gate/refused" / f"{self.job}.json").write_text(json.dumps({"at": at}))
        self.assertNotIn("refused_at", self.payload()["jobs"][self.job])
        (self.root / "jobs" / self.job / "record.json").write_text(json.dumps({
            "job": {"id": self.job}, "stage": "reserved",
        }))
        self.assertEqual(self.payload()["jobs"][self.job],
                         {"stage": "reserved", "spool": None, "refused_at": at})
        # A reason that trying again can't change is given too; any other is not.
        for lasting in (True, False):
            (self.root / "gate/refused" / f"{self.job}.json").write_text(
                json.dumps({"at": at, "lasting": lasting, "reason": "no such worker"}))
            said = {"refused_lasting": True, "refused_reason": "no such worker",
                    "refused_stamp": ""} if lasting else {}
            self.assertEqual(self.payload()["jobs"][self.job],
                             {"stage": "reserved", "spool": None, "refused_at": at, **said})
        # The refusal of an earlier reservation under the same id says nothing of this one.
        for stamp, said in ("20261221T090000000000Z", {"refused_at": at}), ("20261220T090000000000Z", {}):
            (self.root / "gate/refused" / f"{self.job}.json").write_text(json.dumps({"at": at, "stamp": stamp}))
            (self.root / "jobs" / self.job / "record.json").write_text(json.dumps({
                "job": {"id": self.job}, "stage": "reserved", "stamp": "20261221T090000000000Z"}))
            self.assertEqual(self.payload()["jobs"][self.job], {"stage": "reserved", "spool": None, **said})
        # One that lasts names its reservation.
        stamp = "20261221T090000000000Z"
        (self.root / "gate/refused" / f"{self.job}.json").write_text(
            json.dumps({"at": at, "stamp": stamp, "lasting": True, "reason": "no such worker"}))
        self.assertEqual(self.payload()["jobs"][self.job]["refused_stamp"], stamp)

    def test_a_terminal_marker_is_reported_and_whole_outputs_alone_are_not(self):
        # #2340: the controller may collect a job whose bridge journal is at failed only when
        # the spool is a terminal failure's.
        for suffix in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
            self.write(suffix)
        self.assertEqual(self.payload()["jobs"][self.job], {"stage": "submitted", "spool": str(self.spool)})
        for marker in ("_error", "_no_output_files"):
            with self.subTest(marker=marker):
                self.write(marker)
                self.assertEqual(self.payload()["jobs"][self.job],
                                 {"stage": "submitted", "spool": str(self.spool), "spool_failed": True})
                (self.spool / ("usnm_" + self.job + marker)).unlink()

    def test_ambiguous_spools_fail_closed(self):
        self.write("_error")
        second = self.results / "batch2"
        second.mkdir()
        (second / ("usnm_" + self.job + "_no_output_files")).write_text("error")
        with self.assertRaisesRegex(ValueError, "multiple"):
            self.payload()

    def test_complete_plus_partial_spools_are_also_ambiguous(self):
        for suffix in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
            self.write(suffix)
        second = self.results / "partial"
        second.mkdir()
        (second / ("usnm_" + self.job + "__file_result.json")).write_text("partial")
        with self.assertRaisesRegex(ValueError, "multiple"):
            self.payload()

    def test_limits_and_invalid_counts(self):
        with patch.object(inventory, "MAX_JOBS", 0), self.assertRaises(ValueError):
            self.payload()
        with patch.object(inventory, "DEFAULT_MAX_SPOOL_ENTRIES", 0), self.assertRaises(ValueError):
            self.payload()
        with self.assertRaises(ValueError):
            inventory.inventory(self.root, self.results, [-1, 2], "b" * 32)
        with self.assertRaises(ValueError):
            inventory.inventory(self.root, self.root / "missing", [1, 2], "b" * 32)

    def test_other_apps_batch_dirs_and_symlinks_are_not_followed(self):
        # #932, #2008: a job's spool is found in a batch directory or in results itself, other
        # apps' files and unknown jobs are ignored, and symlinks are neither followed nor yielded.
        other = self.results / "0"
        other.mkdir()
        for suffix in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
            (other / ("usnm_" + self.job + suffix)).write_text("ok")
        (other / ("usnm_quality_" + "c" * 64 + "_0")).write_text("other app")
        (other / ("usnm_" + "d" * 64 + "_error")).write_text("unknown job")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / ("usnm_" + self.job + "_error")).write_text("outside")
        (self.results / "link").symlink_to(outside, target_is_directory=True)
        (self.spool / ("usnm_" + self.job + "_error")).symlink_to(outside / ("usnm_" + self.job + "_error"))
        self.assertEqual(self.payload()["jobs"][self.job]["spool"], str(other))

    def test_results_itself_is_searched_and_deeper_directories_are_not(self):
        (self.results / ("usnm_" + self.job + "_error")).write_text("flat")
        self.assertEqual(self.payload()["jobs"][self.job]["spool"], str(self.results))
        (self.results / ("usnm_" + self.job + "_error")).unlink()
        deeper = self.spool / "deeper"
        deeper.mkdir()
        (deeper / ("usnm_" + self.job + "_error")).write_text("too deep")
        self.assertIsNone(self.payload()["jobs"][self.job]["spool"])

    def test_other_apps_results_are_not_counted(self):
        # #2008: the cost follows the controller's jobs. 50 other-app files in a batch directory
        # leave spool_entries at the directory (1) plus the job's file (1), and the cap, set below
        # the other files' number, doesn't trip.
        for i in range(50):
            (self.spool / f"usnm_quality_{i}").write_text("other app")
        self.write("_error")
        with patch.object(inventory, "DEFAULT_MAX_SPOOL_ENTRIES", 10):
            result = self.payload()
        self.assertEqual((result["spool_entries"], result["spool_entries_limit"]), (2, 10))
        self.assertEqual(result["jobs"][self.job]["spool"], str(self.spool))

    def test_the_cap_counts_what_the_walk_visits(self):
        with patch.object(inventory, "DEFAULT_MAX_SPOOL_ENTRIES", 1):  # batch1 only
            self.assertEqual(self.payload()["spool_entries"], 1)
        self.write("_error")
        with patch.object(inventory, "DEFAULT_MAX_SPOOL_ENTRIES", 1), self.assertRaisesRegex(ValueError, "spool limit"):
            self.payload()  # batch1 and the job's file
        for i in range(3):
            (self.results / f"batch{i + 2}").mkdir()
        with patch.object(inventory, "DEFAULT_MAX_SPOOL_ENTRIES", 3), self.assertRaisesRegex(ValueError, "spool limit"):
            self.payload()  # four entries listed

    def test_directory_and_listing_limits_fail_closed(self):
        with patch.object(inventory, "MAX_SPOOL_DIRS", 1), self.assertRaisesRegex(ValueError, "directories"):
            self.payload()
        for i in range(3):
            (self.spool / f"usnm_quality_{i}").write_text("other app")
        with patch.object(inventory, "MAX_LISTED", 3), self.assertRaisesRegex(ValueError, "too many files"):
            self.payload()  # batch1 in results, three files in batch1
        with patch.object(inventory, "MAX_LISTED", 4):
            self.payload()

    def test_only_the_jobs_own_files_are_looked_at(self):
        # One lstat for each output file that is there, however many names a job could have and
        # however many files other apps and unknown jobs left.
        for i in range(50):
            (self.spool / f"usnm_quality_{i}").write_text("other app")
        (self.spool / ("usnm_" + "d" * 64 + "_error")).write_text("not a journalled job")
        (self.spool / ("usnm_ocrb_" + self.job + "_error")).write_text("not a known bundle")
        self.write("__file_text.txt")
        self.write("_error")
        statted = []
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            statted.append(Path(path).name)
            return real_lstat(path, *args, **kwargs)

        with patch.object(inventory.os, "lstat", lstat):
            found, _ = inventory.spool_candidates(self.results, {self.job: {}})
        self.assertEqual(sorted(statted), ["usnm_" + self.job + "__file_text.txt", "usnm_" + self.job + "_error"])
        self.assertEqual(len(found), 2)

    def test_a_batch_directory_or_file_removed_meanwhile_is_passed_over(self):
        self.write("_error")
        real_listdir = os.listdir

        def listdir(path):
            names = real_listdir(path)
            if Path(path) == self.spool:
                (self.spool / ("usnm_" + self.job + "_error")).unlink()
            return names

        with patch.object(inventory.os, "listdir", listdir):
            self.assertIsNone(self.payload()["jobs"][self.job]["spool"])

        def gone(path):
            if Path(path) == self.spool:
                raise FileNotFoundError(path)
            return real_listdir(path)

        with patch.object(inventory.os, "listdir", gone):
            self.assertIsNone(self.payload()["jobs"][self.job]["spool"])

    def cached(self, settle=-60):
        """(what read_journals returns, the journals it opened), with the cache in use."""
        opened = []
        real = Path.read_text

        def read_text(path, *args, **kwargs):
            opened.append(path.parent.name)
            return real(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_text), patch.object(inventory, "CACHE_SETTLE_SECS", settle):
            journals = inventory.read_journals(self.root, str(self.root / "cache.json"))
        self.assertEqual(journals, inventory.read_journals(self.root))
        return journals, opened

    def replace_journal(self, job, stage):
        directory = self.root / "jobs" / job
        directory.mkdir(exist_ok=True)
        (directory / "new").write_text(json.dumps({"job": {"id": job}, "stage": stage}))
        (directory / "new").replace(directory / "record.json")

    def test_a_journal_is_opened_again_only_when_it_changed(self):
        other = "c" * 64
        self.replace_journal(other, "reserved")
        self.assertEqual(self.cached()[1], [self.job, other])
        self.assertEqual(self.cached()[1], [])
        self.replace_journal(other, "submitted")
        journals, opened = self.cached()
        self.assertEqual(opened, [other])
        self.assertEqual(journals[1], (other, "submitted", None, None))
        # Written over in place, same size: the change time moves.
        path = self.root / "jobs" / other / "record.json"
        time.sleep(0.02)
        path.write_text(path.read_text().replace("submitted", "published"))
        self.assertEqual(self.cached()[0][1][1], "published")
        # A journal that is gone is gone, whatever the cache holds.
        path.unlink()
        self.assertEqual([journal[0] for journal in self.cached()[0]], [self.job])

    def test_a_journal_just_changed_is_not_kept(self):
        self.assertEqual(self.cached(settle=60)[1], [self.job])
        self.assertEqual(self.cached(settle=60)[1], [self.job])

    def test_a_damaged_cache_is_ignored(self):
        cache = self.root / "cache.json"
        self.cached()
        good = json.loads(cache.read_text())
        row = good["journals"][self.job]
        for text in ("", "{", "[]", "null", json.dumps({**good, "version": 0}), json.dumps({**good, "journals": []}),
                     *(json.dumps({**good, "journals": {self.job: bad}})
                       for bad in (None, row[:5], [*row[:3], ["x"], *row[4:]], [*row[:3], "other", *row[4:]],
                                   [*row[:4], 7, row[5]], [*row[:4], "x", row[5]], [*row[:5], 7],
                                   [0, *row[1:]]))):
            cache.write_text(text)
            self.assertEqual(self.cached()[1], [self.job], text)

    def test_the_cache_still_fails_closed_on_the_journals(self):
        self.cached()
        with patch.object(inventory, "MAX_JOBS", 0), self.assertRaisesRegex(ValueError, "job limit"):
            inventory.read_journals(self.root, str(self.root / "cache.json"))
        path = self.root / "jobs" / self.job / "record.json"
        path.rename(self.root / "elsewhere")
        path.symlink_to(self.root / "elsewhere")
        with self.assertRaisesRegex(ValueError, "invalid inventory journal"):
            inventory.read_journals(self.root, str(self.root / "cache.json"))

    def test_an_unwritable_cache_costs_nothing(self):
        with patch("sys.stderr", io.StringIO()) as stderr:
            journals = inventory.read_journals(self.root, str(self.root / "missing" / "cache.json"))
        self.assertEqual(journals[0][0], self.job)
        self.assertIn("journal cache not written", stderr.getvalue())

    def test_the_cache_path_is_read_from_the_environment(self):
        self.assertIsNone(inventory.journal_cache({}))
        self.assertEqual(inventory.journal_cache({"USNM_JOURNAL_CACHE": " /x/y.json "}), "/x/y.json")
        with self.assertRaisesRegex(ValueError, "USNM_JOURNAL_CACHE"):
            inventory.journal_cache({"USNM_JOURNAL_CACHE": "y.json"})
        cache = self.root / "cache.json"
        with patch.dict(inventory.os.environ, {"USNM_JOURNAL_CACHE": str(cache)}):
            self.run_main("2\n")
        self.assertTrue(cache.exists())

    def test_bundle_outputs_are_found_by_name(self):
        bundle = "e" * 64
        self.bundle(bundle, [self.job])
        for suffix in ("__file_results.json", "__file_texts", "__file_layouts"):
            (self.spool / ("usnm_ocrb_" + bundle + suffix)).write_text("ok")
        self.assertEqual(self.payload()["jobs"][self.job]["spool"], str(self.spool))

    def run_main(self, stdout, extra=()):
        out = self.root / "inventory.json"
        argv = ["batch-inventory.py", "--root", str(self.root), "--results", str(self.results),
                "--mysql-defaults-file", "my.cnf", "--database", "boinc", "--nonce", "b" * 32,
                "--out", str(out), *extra]
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout)
        with patch.object(inventory.subprocess, "run", return_value=done), patch("sys.argv", argv):
            inventory.main()
        return json.loads(out.read_text())

    def test_per_app_counts_tell_other_apps_work_from_ocrs(self):
        # #1474: the controller budgets other apps' share of the global cap by these counts.
        # The total is their sum, from the same read, so the two can't disagree; work of no known
        # app counts only in the total.
        payload = self.run_main(f"2\napp\t\t1\napp\tusnm_ocr\t3\napp\tusnm_qwen\t2\nusnm_{self.job}\t0\n")
        self.assertEqual(payload["pending_workunits_by_app"], {"usnm_ocr": 3, "usnm_qwen": 2})
        self.assertEqual((payload["pending_workunits"], payload["active_hosts"], payload["pending_jobs"]),
                         (6, 2, [self.job]))
        self.assertEqual(self.run_main("2\n")["pending_workunits"], 0)
        for bad in ("app\tusnm_qwen\t-1", "app\tusnm qwen\t2", "app\tusnm_qwen\t2\napp\tusnm_qwen\t3",
                    "app\t\t1\napp\t\t2"):
            with self.assertRaisesRegex(ValueError, "invalid database inventory"):
                self.run_main(f"2\n{bad}\n")
        with self.assertRaisesRegex(ValueError, "invalid database inventory"):
            self.run_main("5\t2\n")
        with self.assertRaisesRegex(ValueError, "per-app"):
            inventory.inventory(self.root, self.results, [3, 2], "b" * 32, pending_by_app={"usnm_qwen": -1})

    def test_says_how_the_submit_steps_checks_are_set(self):
        for env, gates in (({}, ("0", "0")),
                           ({"USNM_REFUSE_UNTESTED_KINDS": "preview", "USNM_PAIRING_GATE": ""}, ("preview", "0")),
                           ({"USNM_REFUSE_UNTESTED_KINDS": "1", "USNM_PAIRING_GATE": "1"}, ("1", "1"))):
            with patch.dict(inventory.os.environ, env):
                for name in ("USNM_REFUSE_UNTESTED_KINDS", "USNM_PAIRING_GATE"):
                    if name not in env:
                        inventory.os.environ.pop(name, None)
                self.assertEqual(self.run_main("2\n")["job_gates"],
                                 dict(zip(("untested_kinds", "pairings"), gates)))

    def test_reports_units_assigned_to_a_host_with_no_result_after_their_deadline(self):
        # #1944: by app, apps with none and units of no known app left out; the rows come last.
        payload = self.run_main(f"2\napp\tusnm_ocr\t3\nusnm_{self.job}\t0\n"
                                "stale\t\t4\nstale\tusnm_line\t0\nstale\tusnm_ocr\t2\n")
        self.assertEqual(payload["assigned_no_result_by_app"], {"usnm_ocr": 2})
        self.assertEqual((payload["pending_workunits"], payload["pending_jobs"]), (3, [self.job]))
        self.assertEqual(self.run_main("2\n")["assigned_no_result_by_app"], {})
        for bad in ("stale\tusnm ocr\t1", "stale\tusnm_ocr\t-1", "stale\tusnm_ocr",
                    "stale\tusnm_ocr\t1\nstale\tusnm_ocr\t2"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "stale assignment inventory"):
                self.run_main(f"2\n{bad}\n")
        for word in ("DELETE", "INSERT", "UPDATE "):
            self.assertNotIn(word, inventory.STALE_ASSIGNED_QUERY)
        self.assertNotIn("stale", inventory.QUERY)

    def test_reports_the_ocr_versions_the_feeder_can_load(self):
        # #1687: the controller checks a bundle's pinned version against these before submitting.
        payload = self.run_main("2\nminver\t0\nversion\tarm64-apple-darwin\tdocker\t106\n"
                                "version\tx86_64-pc-linux-gnu\tdocker\t106\nversion\tx86_64-pc-linux-gnu\tdocker\t107\n"
                                "version\tx86_64-pc-linux-gnu\t\t108\n")
        self.assertEqual(payload["ocr_app_versions"], {"min_version": 0, "versions": [
            {"platform": "arm64-apple-darwin", "plan_class": "docker", "version_num": 106},
            {"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": 106},
            {"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": 107},
            {"platform": "x86_64-pc-linux-gnu", "plan_class": "", "version_num": 108}]})
        self.assertEqual(self.run_main("2\nminver\t106\n")["ocr_app_versions"], {"min_version": 106, "versions": []})
        # No usnm_ocr app row: nothing to report, and the controller says it is unchecked.
        self.assertNotIn("ocr_app_versions", self.run_main("2\n"))
        for bad in ("minver\t-1", "minver\t1\nminver\t2", "version\tlinux\tdocker\t106",
                    "minver\t0\nversion\tlinux\tdocker\t0", "minver\t0\nversion\tlinux docker\t106",
                    "minver\t0\nversion\tlinux\tdocker\t106\nversion\tlinux\tdocker\t106"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "app version inventory"):
                self.run_main(f"2\n{bad}\n")
        many = "".join(f"version\tlinux\tdocker\t{n}\n" for n in range(1, inventory.MAX_VERSIONS + 2))
        with self.assertRaisesRegex(ValueError, "app version inventory"):
            self.run_main("2\nminver\t0\n" + many)
        self.assertIn("app_version.deprecated = 0", inventory.QUERY)
        self.assertIn(f"LIMIT {inventory.MAX_VERSIONS + 1};", inventory.query())

    def test_reports_each_active_hosts_cpus(self):
        # #1780: a native OCR plan gives each of its hosts one unit per CPU.
        payload = self.run_main("2\nhost\t3\t2\nhost\t13\t24\nhost\t14\t-1\n")
        self.assertEqual(payload["host_cpus"], {"3": 2, "13": 24, "14": 0})
        self.assertEqual(self.run_main("0\n")["host_cpus"], {})
        for bad in ("host\t0\t4", "host\tx\t4", "host\t3\t2\nhost\t3\t4", "host\t3"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "host inventory"):
                self.run_main(f"2\n{bad}\n")
        many = "".join(f"host\t{n}\t1\n" for n in range(1, inventory.MAX_HOSTS + 2))
        with self.assertRaisesRegex(ValueError, "host inventory"):
            self.run_main("2\n" + many)
        self.assertIn(f"LIMIT {inventory.MAX_HOSTS + 1};", inventory.query())
        self.assertNotIn("host_cpus", self.payload())

    def test_reports_each_hosts_native_units_across_plans(self):
        # #1780: a host's native units of every plan count against its room in each plan.
        job, other = "c" * 64, "d" * 64
        payload = self.run_main(f"2\nnative\t13\tusnm_{job}\nnative\t13\tusnm_{other}\n"
                                f"native\t13\tusnm_spot_replay_1\nnative\t21\tusnm_{self.job}\n")
        self.assertEqual(payload["native_host_units"], {
            "13": {"units": 3, "jobs": [job, other]}, "21": {"units": 1, "jobs": [self.job]}})
        self.assertEqual(self.run_main("0\n")["native_host_units"], {})
        for bad in ("native\t0\tusnm_x", "native\t13\tother", f"native\t13\tusnm_{job}\nnative\t14\tusnm_{job}",
                    "native\t13"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "native unit inventory"):
                self.run_main(f"2\n{bad}\n")
        # Past the limit the key is left out, and a native plan sends nothing.
        with patch.object(inventory, "MAX_NATIVE_UNITS", 1):
            self.assertNotIn("native_host_units",
                             self.run_main(f"2\nnative\t13\tusnm_{job}\nnative\t13\tusnm_{other}\n"))
        self.assertIn(f"LIMIT {inventory.MAX_NATIVE_UNITS + 1};", inventory.query())
        self.assertIn("assignment.target_type = 1", inventory.QUERY)
        self.assertNotIn("native_host_units", self.payload())

    def test_reports_native_results_in_progress_by_platform(self):
        # #1971: the status page counts an app's results across every platform.
        payload = self.run_main("2\nnplat\twindows_x86_64\t94\nnplat\tx86_64-pc-linux-gnu\t3\n")
        self.assertEqual(payload["native_in_progress_by_platform"],
                         {"windows_x86_64": 94, "x86_64-pc-linux-gnu": 3})
        self.assertEqual(self.run_main("0\n")["native_in_progress_by_platform"], {})
        for bad in ("nplat\twindows x86\t1", "nplat\twindows_x86_64\t-1", "nplat\twindows_x86_64",
                    "nplat\twindows_x86_64\t1\nnplat\twindows_x86_64\t2"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "native platform inventory"):
                self.run_main(f"2\n{bad}\n")
        many = "".join(f"nplat\tp{n}\t1\n" for n in range(inventory.MAX_PLATFORMS + 1))
        with self.assertRaisesRegex(ValueError, "native platform inventory"):
            self.run_main("2\n" + many)
        self.assertIn("result.server_state = 4", inventory.QUERY)
        self.assertIn("app_version.id = result.app_version_id", inventory.QUERY)
        self.assertNotIn("native_in_progress_by_platform", self.payload())

    def test_reports_the_native_trusted_hosts_only_when_given(self):
        # #1780: from `usnm-boinc host-trust native-trusted`, on the host that holds trust.json.
        digest = "sha256:" + "4" * 64
        trusted = self.root / "native-trusted.json"
        trusted.write_text(json.dumps({digest: {"eng": [13, 21]}}))
        payload = self.run_main("2\n", ["--native-trusted", str(trusted)])
        self.assertEqual(payload["native_trusted_hosts"], {digest: {"eng": [13, 21]}})
        self.assertNotIn("native_trusted_hosts", self.run_main("2\n"))
        for bad in ({"4" * 64: {"eng": [13]}}, {digest: {"english": [13]}}, {digest: {"eng": [0]}},
                    {digest: {"eng": [13, 13]}}, {digest: {"eng": ["13"]}}, [digest]):
            trusted.write_text(json.dumps(bad))
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "native trusted hosts"):
                self.run_main("2\n", ["--native-trusted", str(trusted)])
        bridge = Path(__file__).with_name("bridge-job.sh").read_text()
        self.assertIn('usnm-boinc host-trust native-trusted --trust "$SHARE_DIR/gold/trust.json"', bridge)

    def test_query_and_bridge_integration_are_read_only(self):
        bridge = Path(__file__).with_name("bridge-job.sh").read_text()
        self.assertIn('if [ "$step" = batch-inventory ]; then', bridge)
        self.assertIn('--prefix scheduler', bridge)
        self.assertNotIn("INSERT", inventory.QUERY)
        self.assertNotIn("UPDATE", inventory.QUERY)
        self.assertIn("rpc_time > UNIX_TIMESTAMP() - 86400", inventory.QUERY)

    def bundle(self, bundle, pages, stage="submitted"):
        for page in pages:
            directory = self.root / "jobs" / page
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "record.json").write_text(json.dumps({
                "job": {"id": page}, "stage": stage, "bundle": bundle,
            }))

    def test_a_bundle_workunit_counts_as_its_pages_and_spools_for_each(self):
        bundle, pages = "c" * 64, ["d" * 64, "e" * 64]
        self.bundle(bundle, pages)
        result = inventory.inventory(self.root, self.results, [3, 2], "b" * 32,
                                     [self.job], [self.job], [bundle], [bundle])
        self.assertEqual(result["pending_jobs"], [self.job] + pages)
        self.assertEqual(result["pending_ocr_workunits"], 2)
        self.assertEqual(result["existing_jobs"], [self.job] + pages)
        # Partial bundle outputs give no spool; complete ones give every page the bundle's.
        (self.spool / f"usnm_ocrb_{bundle}__file_results.json").write_text("{}")
        payload = inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None,
                                      (), [bundle])
        self.assertTrue(all(payload["jobs"][p]["spool"] is None for p in pages))
        self.assertEqual(payload["pending_jobs"], [])
        self.assertEqual(payload["existing_jobs"], pages)
        for name in ("texts", "layouts"):
            (self.spool / f"usnm_ocrb_{bundle}__file_{name}").write_text("x")
        payload = inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None,
                                      (), [bundle])
        self.assertEqual({payload["jobs"][p]["spool"] for p in pages}, {str(self.spool)})
        self.assertIsNone(payload["jobs"][self.job]["spool"])

    def test_existing_workunits_have_their_own_cap_above_the_journal_cap(self):
        # Finished workunits stay in the database for delete_delay_hours, so more than MAX_JOBS
        # of them is normal (#1483); the cap that applies is the existing-workunit one.
        existing = [f"{n:064x}" for n in range(1, inventory.MAX_JOBS + 2)]
        payload = inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), existing)
        self.assertEqual(len(payload["existing_jobs"]), inventory.MAX_JOBS + 1)
        self.assertEqual(payload["existing_jobs_limit"], inventory.DEFAULT_MAX_EXISTING_WORKUNITS)
        with self.assertRaisesRegex(ValueError, "existing workunit inventory"):
            inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), existing,
                                existing_limit=inventory.MAX_JOBS)
        for limit in (0, inventory.MAX_EXISTING_WORKUNITS_CEILING + 1, "50000"):
            with self.assertRaisesRegex(ValueError, "existing workunit limit"):
                inventory.inventory(self.root, self.results, [3, 2], "b" * 32,
                                    existing_limit=limit)

    def test_existing_bundles_have_the_existing_workunit_cap_too(self):
        # Assimilated bundles wait for db_purge like single-page units do; at about 1,100 bundles
        # a day, a month of them outgrew MAX_JOBS and stopped every inventory.
        bundles = [f"{n:064x}" for n in range(1, inventory.MAX_JOBS + 2)]
        payload = inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None,
                                      (), bundles)
        self.assertEqual(payload["existing_workunits"], inventory.MAX_JOBS + 1)
        with self.assertRaisesRegex(ValueError, "existing bundle inventory"):
            inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None, (), bundles,
                                existing_limit=inventory.MAX_JOBS)
        # Pending bundles keep the journal cap.
        with self.assertRaisesRegex(ValueError, "pending bundle inventory"):
            inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None, bundles,
                                bundles)

    def test_the_existing_workunit_cap_is_read_from_the_environment(self):
        self.assertEqual(inventory.max_existing_workunits({}), inventory.DEFAULT_MAX_EXISTING_WORKUNITS)
        self.assertEqual(inventory.max_existing_workunits({"USNM_MAX_EXISTING_WORKUNITS": "75000"}), 75000)
        for value in ("0", "-1", "1e5", "abc", str(inventory.MAX_EXISTING_WORKUNITS_CEILING + 1)):
            with self.assertRaises(ValueError):
                inventory.max_existing_workunits({"USNM_MAX_EXISTING_WORKUNITS": value})
        self.assertIn("LIMIT 75001", inventory.query(75000))
        self.assertNotIn("{limit}", inventory.query())

    def test_the_journal_cap_is_read_from_the_environment(self):
        # The controller's --max-journals: bridge.env's USNM_MAX_JOURNALS raises the journal and
        # pending caps here too; unset keeps 10,000.
        self.assertEqual(inventory.max_journals({}), inventory.DEFAULT_MAX_JOBS)
        self.assertEqual(inventory.max_journals({"USNM_MAX_JOURNALS": " 110000 "}), 110000)
        for value in ("0", "-1", "1e5", "abc", str(inventory.MAX_JOURNALS_CEILING + 1)):
            with self.assertRaisesRegex(ValueError, "USNM_MAX_JOURNALS"):
                inventory.max_journals({"USNM_MAX_JOURNALS": value})
        with patch.object(inventory, "MAX_JOBS", inventory.MAX_JOBS):
            with patch.dict(inventory.os.environ, {"USNM_MAX_JOURNALS": "many"}), \
                    self.assertRaisesRegex(ValueError, "USNM_MAX_JOURNALS"):
                self.run_main("2\n")
            with patch.dict(inventory.os.environ, {"USNM_MAX_JOURNALS": "20000"}):
                self.run_main("2\n")
            self.assertEqual(inventory.MAX_JOBS, 20000)

    def test_the_spool_cap_is_read_from_the_environment(self):
        # #1864: the default is unchanged, bridge.env can raise or lower it within the ceiling,
        # and the inventory enforces and reports the value in force.
        self.assertEqual(inventory.max_spool_entries({}), 100000)
        self.assertEqual(inventory.max_spool_entries({"USNM_MAX_SPOOL_ENTRIES": " 250000 "}), 250000)
        for value in ("0", "-1", "1e5", "abc", str(inventory.MAX_SPOOL_ENTRIES_CEILING + 1)):
            with self.assertRaisesRegex(ValueError, "USNM_MAX_SPOOL_ENTRIES"):
                inventory.max_spool_entries({"USNM_MAX_SPOOL_ENTRIES": value})
        self.assertEqual(self.run_main("2\n")["spool_entries_limit"], 100000)
        with patch.dict(inventory.os.environ, {"USNM_MAX_SPOOL_ENTRIES": "7"}):
            self.assertEqual(self.run_main("2\n")["spool_entries_limit"], 7)
        for i in range(3):
            (self.results / f"batch{i + 2}").mkdir()
        with patch.dict(inventory.os.environ, {"USNM_MAX_SPOOL_ENTRIES": "3"}), \
                self.assertRaisesRegex(ValueError, "spool limit"):
            self.run_main("2\n")  # four entries listed
        with patch.dict(inventory.os.environ, {"USNM_MAX_SPOOL_ENTRIES": "many"}), \
                self.assertRaisesRegex(ValueError, "USNM_MAX_SPOOL_ENTRIES"):
            self.run_main("2\n")
        with self.assertRaisesRegex(ValueError, "spool entry limit"):
            inventory.inventory(self.root, self.results, [1, 2], "b" * 32,
                                spool_limit=inventory.MAX_SPOOL_ENTRIES_CEILING + 1)

    def test_a_truncated_workunit_read_is_refused_before_bundles_expand(self):
        # Bundles with no journals left add no pages, so the row count, not the page count, shows
        # that the LIMIT cut the read short.
        rows = "".join(f"usnm_ocrb_{n:064x}\t2\n" for n in (1, 2))
        with patch.dict(inventory.os.environ, {"USNM_MAX_EXISTING_WORKUNITS": "1"}):
            with self.assertRaisesRegex(ValueError, "existing workunit inventory"):
                self.run_main(f"2\n{rows}")
            payload = self.run_main(f"2\nusnm_ocrb_{1:064x}\t2\n")
            self.assertEqual((payload["existing_jobs"], payload["existing_workunits"]), ([], 1))

    def test_a_page_requeued_from_its_bundle_leaves_it(self):
        bundle, pages = "c" * 64, ["d" * 64, "e" * 64]
        self.bundle(bundle, pages)
        # The second page went back to reserved, out of the bundle (spool-out's requeue).
        (self.root / "jobs" / pages[1] / "record.json").write_text(json.dumps({
            "job": {"id": pages[1]}, "stage": "reserved", "unbundled": bundle,
        }))
        (self.spool / f"usnm_ocrb_{bundle}_error").write_text("")
        payload = inventory.inventory(self.root, self.results, [3, 2], "b" * 32, (), None,
                                      (), [bundle])
        self.assertEqual(payload["existing_jobs"], pages[:1])
        self.assertEqual(payload["jobs"][pages[0]]["spool"], str(self.spool))
        self.assertIsNone(payload["jobs"][pages[1]]["spool"])
        # A bundle's marker sends its pages back to reserved, so it is not a page's failure (#2340).
        self.assertNotIn("spool_failed", payload["jobs"][pages[0]])
        # The same page in a single-page workunit and a bundle is refused.
        with self.assertRaises(ValueError):
            inventory.inventory(self.root, self.results, [3, 2], "b" * 32, [], [pages[0]],
                                [], [bundle])


@unittest.skipUnless(os.environ.get("USNM_WORK_VOLUME_MYSQL_PORT"),
                     "set USNM_WORK_VOLUME_MYSQL_PORT for the isolated MySQL fixture")
class StaleAssignedSQLTests(unittest.TestCase):
    def test_counts_only_host_assigned_units_past_their_deadline_with_no_result(self):
        # #1944. Unit 1 is counted; 2 has a result, 3 isn't past its deadline, 4 isn't assigned to
        # a host, 5 is cancelled, 6 may get new results, 7 has a canonical result. Unit 8 is
        # assigned to two hosts and counts once, 9 is another app's and 10 no known app's. Unit 11
        # is a trial.
        result = subprocess.run(
            ["mysql", "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
             f"--port={os.environ['USNM_WORK_VOLUME_MYSQL_PORT']}", "--user=root",
             "--database=mysql", "--batch", "--raw", "--skip-column-names"],
            input="""
CREATE TEMPORARY TABLE workunit (id INTEGER NOT NULL PRIMARY KEY, appid INTEGER NOT NULL,
 create_time INTEGER NOT NULL, delay_bound INTEGER NOT NULL, transitioner_flags INTEGER NOT NULL,
 error_mask INTEGER NOT NULL, canonical_resultid INTEGER NOT NULL, batch INTEGER NOT NULL DEFAULT 0);
CREATE TEMPORARY TABLE assignment (workunitid INTEGER NOT NULL, target_type INTEGER NOT NULL, target_id INTEGER NOT NULL);
CREATE TEMPORARY TABLE result (id INTEGER NOT NULL PRIMARY KEY, workunitid INTEGER NOT NULL);
CREATE TEMPORARY TABLE app (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(254) NOT NULL);
INSERT INTO app VALUES (1,'usnm_ocr'),(2,'usnm_line');
SET @old = UNIX_TIMESTAMP() - 1000;
INSERT INTO workunit (id, appid, create_time, delay_bound, transitioner_flags, error_mask, canonical_resultid) VALUES
 (1,1,@old,900,2,0,0),(2,1,@old,900,2,0,0),(3,1,@old,2000,2,0,0),
 (4,1,@old,900,2,0,0),(5,1,@old,900,2,16,0),(6,1,@old,900,0,0,0),(7,1,@old,900,2,0,44),
 (8,1,@old,900,2,0,0),(9,2,@old,900,2,0,0),(10,7,@old,900,2,0,0);
INSERT INTO workunit VALUES (11,1,@old,900,2,0,0,7301);
INSERT INTO assignment VALUES (1,1,13),(2,1,13),(3,1,13),(4,2,13),(5,1,13),(6,1,13),(7,1,13),
 (8,1,13),(8,1,14),(9,1,15),(10,1,13),(11,1,13);
INSERT INTO result VALUES (1,2);
""" + inventory.STALE_ASSIGNED_QUERY + ";",
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), "stale\t\t1\nstale\tusnm_line\t1\nstale\tusnm_ocr\t2")
        self.assertEqual(inventory.stale_assigned(result.stdout.strip().splitlines()),
                         {"usnm_line": 1, "usnm_ocr": 2})


@unittest.skipUnless(os.environ.get("USNM_WORK_VOLUME_MYSQL_PORT"),
                     "set USNM_WORK_VOLUME_MYSQL_PORT for the isolated MySQL fixture")
class InventorySQLTests(unittest.TestCase):
    def test_counts_all_unassimilated_work_and_recent_rpc_hosts(self):
        result = subprocess.run(
            ["mysql", "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
             f"--port={os.environ['USNM_WORK_VOLUME_MYSQL_PORT']}", "--user=root",
             "--database=mysql", "--batch", "--raw", "--skip-column-names"],
            input="""
CREATE TEMPORARY TABLE workunit (id INTEGER NOT NULL AUTO_INCREMENT PRIMARY KEY, assimilate_state INTEGER NOT NULL,
 name VARCHAR(254), appid INTEGER NOT NULL, batch INTEGER NOT NULL DEFAULT 0);
CREATE TEMPORARY TABLE assignment (workunitid INTEGER NOT NULL, target_type INTEGER NOT NULL, target_id INTEGER NOT NULL);
CREATE TEMPORARY TABLE host (id INTEGER NOT NULL PRIMARY KEY, rpc_time DOUBLE NOT NULL,
 p_ncpus INTEGER NOT NULL DEFAULT 0);
CREATE TEMPORARY TABLE app (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(254) NOT NULL,
 min_version INTEGER NOT NULL DEFAULT 0);
CREATE TEMPORARY TABLE platform (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(254) NOT NULL);
CREATE TEMPORARY TABLE app_version (id INTEGER NOT NULL AUTO_INCREMENT PRIMARY KEY, appid INTEGER NOT NULL,
 platformid INTEGER NOT NULL, version_num INTEGER NOT NULL, plan_class VARCHAR(254) NOT NULL, deprecated SMALLINT NOT NULL);
CREATE TEMPORARY TABLE result (appid INTEGER NOT NULL, app_version_id INTEGER NOT NULL, server_state INTEGER NOT NULL);
INSERT INTO app (id, name) VALUES (1,'usnm_ocr'),(2,'usnm_qwen'),(3,'usnm_idle'),(4,'usnm_ocr_native');
INSERT INTO platform VALUES (1,'x86_64-pc-linux-gnu'),(2,'windows_x86_64');
INSERT INTO app_version (appid, platformid, version_num, plan_class, deprecated) VALUES
 (1,1,106,'docker',0),(1,1,107,'docker',1),(2,1,200,'docker',0),(4,2,300,'',0),(4,1,300,'',0);
-- Native results in progress count by their app version's platform (#1971); one that is over, and another app's, don't.
INSERT INTO result VALUES (4,4,4),(4,4,4),(4,5,4),(4,4,5),(1,1,4);
INSERT INTO workunit (assimilate_state, name, appid) VALUES (0,'other-app',2),(1,'usnm_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1),
 (2,'done',2),(2,'usnm_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',1),(9,'unknown',2),
 (0,'usnm_ocrb_cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',1),(0,'usnm_ocrb_short',1),(0,'orphan',7),
 (0,'usnm_dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',4),(2,'usnm_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',4);
-- An unfinished trial is no app's pending work.
INSERT INTO workunit (assimilate_state, name, appid, batch) VALUES (0,'usnm_trial_ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',1,7301);
-- The unassimilated native unit counts against its host; the assimilated one, and a host-type (2) row, don't.
INSERT INTO assignment VALUES (9,1,13),(10,1,13),(1,2,13);
INSERT INTO host VALUES (1,0,4),(2,UNIX_TIMESTAMP()-90000,8),(13,UNIX_TIMESTAMP(),24),(3,UNIX_TIMESTAMP()-1,2);
""" + inventory.query() + ";",
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.strip(),
                         "2\nhost\t3\t2\nhost\t13\t24\nminver\t0\nversion\tx86_64-pc-linux-gnu\tdocker\t106\napp\t\t1\napp\tusnm_ocr\t3\napp\tusnm_ocr_native\t1\napp\tusnm_qwen\t2\n"
                         "native\t13\tusnm_" + "d" * 64 + "\nnplat\twindows_x86_64\t2\nnplat\tx86_64-pc-linux-gnu\t1\nusnm_" + "a" * 64 + "\t1\nusnm_" + "b" * 64 + "\t2\nusnm_"
                         + "d" * 64 + "\t0\nusnm_" + "e" * 64 + "\t2\nusnm_ocrb_" + "c" * 64 + "\t0")


if __name__ == "__main__":
    unittest.main()
