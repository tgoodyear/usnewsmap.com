"""Tests for the bundle input cleanup, with no BOINC state. The database is a stand-in `mysql`
that runs the tool's own SQL in SQLite."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bundle_input_cleanup", HERE / "bundle_input_cleanup.py")
bic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bic)

JP2 = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
JPEG = b"\xff\xd8\xff\xe0"
PAST, NOW = 1_000_000, int(time.time())
DONE = {"canonical_resultid": 1, "error_mask": 0, "assimilate_state": 2, "file_delete_state": 2,
        "transition_time": 2**31 - 1}

FAKE_MYSQL = """#!{python}
import sqlite3, sys
sql = sys.argv[sys.argv.index("--execute") + 1]
assert any(x.startswith("--defaults-file=") for x in sys.argv)
prefix = "SET SESSION TRANSACTION READ ONLY; START TRANSACTION READ ONLY; SELECT @@global.read_only; "
assert sql.startswith(prefix + "SELECT ") and sql.endswith("; COMMIT"), sql
sql = sql[len(prefix):-len("; COMMIT")]
assert ";" not in sql
db = sqlite3.connect("file:{db}?mode=ro", uri=True)
db.create_function("LOCATE", 2, lambda needle, hay: hay.find(needle) + 1)
db.create_function("CONCAT", 2, lambda a, b: a + b)
print(db.execute("SELECT value FROM settings").fetchone()[0])
for row in db.execute(sql):
    print("\\t".join(str(x) for x in row))
"""


class World:
    def __init__(self, base):
        self.base = Path(base).resolve()
        self.download, self.root = self.base / "download", self.base / "handoff"
        self.dispatch, self.archive = self.base / "dispatch/jobs", self.base / "archive"
        self.kept, self.journal = self.base / "kept", self.base / "journal.jsonl"
        self.plan = self.base / "plan.jsonl"
        for d in (self.download, self.root / "jobs", self.root / "bundles", self.dispatch,
                  self.archive / "batches", self.kept / "keep"):
            d.mkdir(parents=True)
        self.sqlite = sqlite3.connect(self.base / "db")
        self.sqlite.executescript("""
            CREATE TABLE workunit (id INTEGER PRIMARY KEY, name TEXT, xml_doc TEXT, canonical_resultid INT,
                error_mask INT, assimilate_state INT, file_delete_state INT, transition_time INT);
            CREATE TABLE result (id INTEGER PRIMARY KEY, workunitid INT, server_state INT, report_deadline INT,
                received_time INT);
            CREATE TABLE settings (value INT); INSERT INTO settings VALUES (0);""")
        self.mysql = self.base / "mysql"
        self.mysql.write_text(FAKE_MYSQL.format(python=sys.executable, db=self.base / "db"))
        self.mysql.chmod(0o755)
        self.code, self.count, self.other_pool = None, 0, True

    def sql(self, text, *values):
        cursor = self.sqlite.execute(text, values)
        self.sqlite.commit()
        return cursor.lastrowid

    def path(self, name):
        d = self.download / bic.hier_dir(name, 1024)
        d.mkdir(exist_ok=True)
        return d / name

    def pages(self, bundle):
        return self.path(bundle + "_pages")

    def bundle(self, scans=(JP2 + b"one", JPEG + b"two!"), exts=None, row=True, kept=True, stage="published"):
        """A finished bundle whose scans are kept elsewhere. Returns (id, its member jobs)."""
        self.count += 1
        members, jobs, offset = [], [], 0
        for i, scan in enumerate(scans):
            job = {"id": hashlib.sha256(b"%d/%d" % (self.count, i)).hexdigest(),
                   "scan": {"sha256": hashlib.sha256(scan).hexdigest(), "bytes": len(scan)},
                   "message": {"page": f"sn1/1890-01-01/ed-1/seq-{self.count * 100 + i}", "batch": "b_one"}}
            members.append({"job": job, "offset": offset})
            jobs.append(job)
            offset += len(scan)
            if kept:
                path = self.kept_path(job, "jpg" if scan.startswith(JPEG) else "jp2")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(scan)
            self.record(job, stage)
        ids = json.dumps([1, [job["id"] for job in jobs]], separators=(",", ":"))
        bundle = hashlib.sha256(ids.encode()).hexdigest()
        self.path(bundle + "_ocr_bundle_json").write_text(json.dumps({"v": 1, "id": bundle, "pages": members}))
        self.pages(bundle).write_bytes(b"".join(scans))
        os.utime(self.pages(bundle), (PAST, PAST))
        if row:
            self.workunit("usnm_ocrb_" + bundle, f"<open_name>{bundle}_pages</open_name>")
        return bundle, jobs

    def workunit(self, name, xml, **changes):
        row = {**DONE, **changes}
        unit = self.sql(f"INSERT INTO workunit (name, xml_doc, {', '.join(row)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        name, xml, *row.values())
        self.sql("INSERT INTO result (workunitid, server_state, report_deadline, received_time) VALUES (?, 5, ?, ?)",
                 unit, PAST, PAST - 10)
        return unit

    def kept_path(self, job, ext="jp2"):
        return self.kept / "keep/b_one/sn1/1890-01-01/1" / f"{job['message']['page'].split('-')[-1]}.{ext}"

    def record(self, job, stage="published", where=None, **more):
        d = (where or self.dispatch) / job["id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "record.json").write_text(json.dumps({"job": job, "plan": "p1", "stage": stage, **more}))
        return d

    def archive_rows(self, bundle, **changes):
        """The rows as archive_history.py's db step exports them before it deletes them."""
        attempt = self.archive / "batches/0001/db/chunk-0000-attempt-1"
        attempt.mkdir(parents=True)
        unit = {"id": 7, "name": "usnm_ocrb_" + bundle, "xml_doc": f"<a>\\n{bundle}_pages", **DONE}
        result = {"id": 9, "workunitid": 7, "server_state": 5, "report_deadline": PAST,
                  "received_time": PAST - 10, **changes}
        for name, row in (("workunit.tsv", unit), ("result.tsv", result)):
            (attempt / name).write_text("\t".join(row) + "\n" + "\t".join(map(str, row.values())) + "\n")
        chunk = {"chunk": 0, "ids": 1, "deleted": [7], "deleted_earlier": [], "deferred": [], "vanished": [],
                 "files": {f"{attempt.name}/{n}": hashlib.sha256((attempt / n).read_bytes()).hexdigest()
                           for n in ("workunit.tsv", "result.tsv")}}
        self.chunk = attempt.parent / "chunk-0000.json"
        self.chunk.write_text(json.dumps(chunk))
        return attempt

    def run(self, *extra, pools=("--download-pool", "a")):
        """One run. The test's files are all on one device, so whether a kept copy is on another
        pool is `other_pool`, or with None what the tool finds."""
        out = io.StringIO()
        apart = bic.Pools.apart if self.other_pool is None else lambda pools, bundle, kept: self.other_pool
        with contextlib.redirect_stdout(out), mock.patch.object(bic.Pools, "apart", apart):
            self.code = bic.main([
                "--download", str(self.download), "--root", str(self.root), "--dispatch-jobs", str(self.dispatch),
                "--archive", str(self.archive), "--allow-root-device", "--kept-root", str(self.kept),
                "--mysql", str(self.mysql), "--mysql-defaults-file", "/none", "--database", "boinc",
                "--max-read-mib-per-sec", "0", *pools, *extra])
        return json.loads(out.getvalue())

    def planned(self, *extra):
        self.plan.unlink(missing_ok=True)
        return self.run("--plan-out", str(self.plan), *extra)

    def apply(self, summary, *extra):
        return self.run("--apply", "--plan", str(self.plan), "--plan-sha256", summary["plan_sha256"],
                        "--journal", str(self.journal), "--commit", "abc", *extra)

    def lines(self):
        return [json.loads(x) for x in self.journal.read_text().splitlines()]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = World(tmp.name)
        self.addCleanup(self.w.sqlite.close)

    def kept(self, why, *extra):
        """One bundle is there and it is kept for `why`."""
        summary = self.w.run(*extra)
        self.assertEqual((summary["bundles"], list(summary["kept"])), (0, [why]))
        return summary


class DryRun(Case):
    def test_finds_a_finished_mixed_bundle_and_changes_nothing(self):
        # A scan can hold the other format's signature: only the manifest's lengths tell them apart.
        bundle, _ = self.w.bundle([JP2 + b"a" + JPEG, JPEG + b"b" + JP2, JP2 + b"c"])
        self.w.path("f" * 64 + "_page").write_bytes(b"single")
        self.w.path("f" * 64 + "_page_jpg").write_bytes(b"other app")
        self.w.path("n_pages").write_bytes(b"not a bundle")
        size = self.w.pages(bundle).stat().st_size
        summary = self.w.planned()
        self.assertEqual((summary["bundles"], summary["bytes"], summary["kept"]), (1, size, {}))
        self.assertEqual((summary["examined"], summary["complete"], summary["read_bytes"]), (1, True, 2 * size))
        self.assertTrue(self.w.pages(bundle).exists())
        header, entry = [json.loads(x) for x in self.w.plan.read_text().splitlines()]
        self.assertEqual((header["bundles"], entry["bundle"], entry["scans"]), (1, bundle, 3))
        self.assertEqual(summary["plan_sha256"], hashlib.sha256(self.w.plan.read_bytes()).hexdigest())

    def test_keeps_a_file_that_is_not_a_plain_one_in_its_place(self):
        bundle, _ = self.w.bundle()
        pages = self.w.pages(bundle)
        os.link(pages, self.w.base / "other")
        self.kept("not a regular file with one link")
        pages.unlink()
        pages.symlink_to(self.w.base / "other")
        self.kept("not a regular file with one link")
        pages.unlink()
        wrong = self.w.download / ("0" if pages.parent.name != "0" else "1")
        wrong.mkdir(exist_ok=True)
        os.rename(self.w.base / "other", wrong / pages.name)
        self.kept("not in the directory its name gives")

    def test_a_linked_directory_ends_the_run(self):
        bundle, _ = self.w.bundle()
        d = self.w.pages(bundle).parent
        d.rename(self.w.base / "moved")
        d.symlink_to(self.w.base / "moved")
        with self.assertRaises(SystemExit):
            self.w.run()

    def test_keeps_a_new_file(self):
        bundle, _ = self.w.bundle()
        os.utime(self.w.pages(bundle))
        self.kept("newer than the minimum age")

    def test_keeps_a_bundle_whose_manifest_does_not_describe_it(self):
        bundle, _ = self.w.bundle()
        path = self.w.path(bundle + "_ocr_bundle_json")
        good = json.loads(path.read_text())

        def manifest(change):
            value = json.loads(json.dumps(good))
            change(value)
            path.write_text(json.dumps(value))

        manifest(lambda m: m["pages"][1].update(offset=1))
        self.kept("the manifest does not lay its scans end to end")
        manifest(lambda m: m["pages"][1]["job"]["scan"].update(bytes=5))
        self.kept("not the size its manifest gives")
        manifest(lambda m: m["pages"].reverse())
        self.kept("the manifest is another bundle's")
        manifest(lambda m: m["pages"].pop())
        self.kept("no usable manifest")
        manifest(lambda m: m["pages"][0]["job"].update(id="../../x"))
        self.kept("no usable manifest")
        path.unlink()
        path.symlink_to(self.w.base / "db")
        self.kept("no usable manifest")
        path.unlink()
        self.kept("no usable manifest")

    def test_keeps_a_bundle_whose_workunit_is_not_finished(self):
        self.w.bundle()
        for table, column, value, why in (
                ("workunit", "assimilate_state", 1, "its workunit is not assimilated"),
                ("workunit", "canonical_resultid", 0, "its workunit is not assimilated"),
                ("workunit", "file_delete_state", 1, "file_deleter has not marked its workunit"),
                ("workunit", "transition_time", NOW + 100, "a transition is scheduled"),
                ("workunit", "xml_doc", "nothing", "its workunit does not name the file"),
                ("result", "server_state", 2, "a result is not over"),
                ("result", "server_state", 4, "a result is not over"),
                ("result", "report_deadline", NOW + 1000, "a result's deadline has not passed")):
            with self.subTest(column=column):
                old = self.w.sqlite.execute(f"SELECT {column} FROM {table}").fetchone()[0]
                self.w.sql(f"UPDATE {table} SET {column} = ?", value)
                self.kept(why)
                self.w.sql(f"UPDATE {table} SET {column} = ?", old)
        self.w.sql("UPDATE workunit SET canonical_resultid = 0, error_mask = 16")
        self.assertEqual(self.w.run()["bundles"], 1)
        self.w.sql("UPDATE workunit SET canonical_resultid = 1, error_mask = 0")
        self.w.sql("DELETE FROM result")
        self.kept("its canonical result has no row")

    def test_a_row_the_archive_step_deleted_is_read_from_its_export(self):
        bundle, _ = self.w.bundle(row=False)
        self.kept("no workunit row in the database or the archive")
        attempt = self.w.archive_rows(bundle)
        self.assertEqual(self.w.run()["bundles"], 1)
        chunk = json.loads(self.w.chunk.read_text())
        self.w.chunk.write_text(json.dumps(dict(chunk, deleted=[], deferred=[7])))
        self.kept("no workunit row in the database or the archive")
        self.w.chunk.write_text(json.dumps(chunk))
        (attempt / "result.tsv").write_text("changed")
        with self.assertRaises(SystemExit):
            self.w.run()

    def test_an_archived_result_with_its_deadline_ahead_keeps_the_bundle(self):
        bundle, _ = self.w.bundle(row=False)
        self.w.archive_rows(bundle, report_deadline=NOW + 1000)
        self.kept("a result's deadline has not passed")

    def test_the_seven_days_start_when_the_last_result_was_over(self):
        self.w.bundle()
        recent, old = NOW - 6 * 86400, NOW - 8 * 86400
        late, unknown = "its workunit finished too recently", "when its workunit finished is not known"
        for received, deadline, why in (
                (recent, old, late), (old, recent, None), (0, recent, late), (0, old, None),
                (0, 0, unknown), (None, old, unknown)):
            with self.subTest(received=received, deadline=deadline):
                self.w.sql("UPDATE result SET received_time = ?, report_deadline = ?", received, deadline)
                self.kept(why) if why else self.assertEqual(self.w.run()["bundles"], 1)
        self.w.sql("UPDATE result SET received_time = ?, report_deadline = ?", recent, old)
        self.assertEqual(self.w.run("--min-finished-days", "5")["bundles"], 1)
        # A second result: one that was never sent does not count, one that came in late does.
        self.w.sql("UPDATE result SET received_time = ?", old)
        self.w.sql("INSERT INTO result (workunitid, server_state, report_deadline, received_time) "
                   "SELECT workunitid, 5, 0, 0 FROM result")
        self.assertEqual(self.w.run()["bundles"], 1)
        self.w.sql("UPDATE result SET received_time = ? WHERE report_deadline = 0", recent)
        self.kept(late)

    def test_an_archived_result_that_came_in_too_recently_keeps_the_bundle(self):
        bundle, _ = self.w.bundle(row=False)
        self.w.archive_rows(bundle, received_time=NOW - 6 * 86400)
        self.kept("its workunit finished too recently")

    def test_keeps_a_file_another_workunit_names(self):
        bundle, _ = self.w.bundle()
        self.w.workunit("usnm_ocrb_" + "e" * 64, f"<a>{'e' * 64}_pages</a><a>{bundle}_pages</a>")
        self.kept("another workunit names it")
        self.w.sql("UPDATE workunit SET name = 'retry_1' WHERE name LIKE '%eeee'")
        self.kept("another workunit names it")

    def test_a_file_named_by_a_workunit_whose_own_name_is_like_it_is_seen(self):
        bundle, _ = self.w.bundle()
        for name in (bundle + "_pages", "_pages", "usnm_ocrb_"):
            unit = self.w.workunit(name, f"<a>{bundle}_pages</a>")
            self.kept("another workunit names it")
            self.w.sql("DELETE FROM workunit WHERE id = ?", unit)

    def test_a_link_that_leads_nowhere_in_a_batch_ends_the_run(self):
        self.w.bundle(row=False)
        batch = self.w.archive / "batches/0001"
        for part in ("handoff", "handoff/dispatch", "handoff/dispatch/jobs", "db"):
            with self.subTest(part=part):
                link = batch / part
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(self.w.base / "nowhere")
                with self.assertRaises(SystemExit):
                    self.w.run()
                link.unlink()

    def test_every_export_of_an_archived_row_counts(self):
        bundle, _ = self.w.bundle(row=False)
        first = self.w.archive_rows(bundle)
        second = first.parent / "chunk-0000-attempt-2"
        second.mkdir()
        (second / "workunit.tsv").write_text(
            (first / "workunit.tsv").read_text().replace(str(2**31 - 1), str(NOW + 100)))
        chunk = json.loads(self.w.chunk.read_text())
        chunk["files"]["chunk-0000-attempt-2/workunit.tsv"] = \
            hashlib.sha256((second / "workunit.tsv").read_bytes()).hexdigest()
        self.w.chunk.write_text(json.dumps(chunk))
        self.kept("a transition is scheduled")

    def test_keeps_a_bundle_with_an_unsettled_page(self):
        bundle, jobs = self.w.bundle()
        job, journals = jobs[1], self.w.root / "jobs"
        for stage in ("reserved", "submitted", "split"):
            self.w.record(job, stage)
            self.kept("a page's result is not collected")
        self.w.record(job, "published", held="scope")
        self.kept("a page is held")
        d = self.w.record(job, "failed")
        self.assertEqual(self.w.run()["bundles"], 1)
        self.w.record(job, "reserved", journals, bundle=bundle)
        self.kept("a page is still being submitted")
        # Put back: the journal names no bundle, and the first dispatch record is still there.
        self.w.record(job, "reserved", journals)
        self.kept("a page is still being submitted")
        self.w.record(job, "submitted", journals, bundle=bundle)
        self.assertEqual(self.w.run()["bundles"], 1)
        again = dict(job, message=dict(job["message"], queued_at="later"))
        self.w.record(again, "submitted", journals, bundle=bundle)
        self.kept("a page was dispatched again since its settled record")
        self.w.record(job, "submitted", journals, bundle=bundle, plan="p2")
        self.kept("a page was dispatched again since its settled record")
        (journals / job["id"] / "record.json").write_text("{")
        self.kept("a page's bridge journal is unreadable")
        (journals / job["id"] / "record.json").unlink()
        (journals / job["id"]).rmdir()
        (d / "record.json").write_text("{")
        self.kept("a page's dispatch record is unreadable")
        (d / "record.json").unlink()
        d.rmdir()
        self.kept("a page has no dispatch record")
        archived = self.w.archive / "batches/0003/handoff/dispatch/jobs"
        self.w.record(job, "published", archived)
        self.assertEqual(self.w.run()["bundles"], 1)
        self.w.record(job, "failed", self.w.archive / "batches/0004/handoff/dispatch/jobs")
        self.kept("a page's archived dispatch record is unreadable or disputed")

    def test_keeps_a_bundle_without_a_proven_original_of_every_scan(self):
        bundle, jobs = self.w.bundle()
        original = self.w.kept_path(jobs[1], "jpg")
        good = original.read_bytes()
        original.write_bytes(good[:-1] + b"?")
        self.kept("a scan has no matching original in the kept store")
        original.write_bytes(good + b"?")
        self.kept("a scan has no matching original in the kept store")
        original.unlink()
        self.kept("a scan has no matching original in the kept store")
        original.symlink_to(self.w.pages(bundle))
        self.kept("a scan has no matching original in the kept store")
        # Nor does a link into a tree that a cleanup step can prune.
        for tree in (self.w.root / "jobs", self.w.dispatch, self.w.archive / "batches"):
            page = tree / "linked" / "page"
            page.parent.mkdir()
            page.write_bytes(good)
            original.unlink()
            original.symlink_to(page)
            self.kept("a scan has no matching original in the kept store")
            page.unlink()
            page.parent.rmdir()
        # Nor does a link that leaves the kept store, also through a linked archive directory.
        elsewhere = self.w.base / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "page").write_bytes(good)
        linked = self.w.archive / "batches/0009/handoff/dispatch/jobs"
        linked.parent.mkdir(parents=True)
        linked.symlink_to(elsewhere)
        for page in (elsewhere / "page", linked / "page"):
            original.unlink()
            original.symlink_to(page)
            self.kept("a scan has no matching original in the kept store")
        linked.unlink()
        original.unlink()
        # A link that stays inside the kept store does.
        (self.w.kept / "same").write_bytes(good)
        original.symlink_to(self.w.kept / "same")
        self.assertEqual(self.w.run()["kept"], {})
        original.unlink()
        original.write_bytes(good)
        self.w.other_pool = None
        self.kept("a scan's original is on the same or an unknown pool")
        self.w.other_pool = True
        pages = self.w.pages(bundle)
        pages.write_bytes(b"?" + pages.read_bytes()[1:])
        os.utime(pages, (PAST, PAST))
        self.kept("its bytes are not its manifest's scans")

    def test_a_silent_kept_store_ends_the_run_with_an_error(self):
        self.w.bundle()
        with mock.patch.object(bic.hr, "scan_digests", side_effect=bic.hr.KeptStoreSilent):
            summary = self.w.run()
        self.assertEqual((self.w.code, summary["stopped"], summary["bundles"]), (1, "kept store did not answer", 0))

    def test_cursor_goes_through_the_tree_in_bounded_runs(self):
        for _ in range(5):
            self.w.bundle()
        cursor, seen = self.w.base / "cursor", 0
        for want in (2, 2, 1):
            summary = self.w.run("--cursor", str(cursor), "--max-examined", "2")
            self.assertEqual((summary["bundles"], summary["complete"]), (want, want == 1))
            seen += want
        self.assertEqual((seen, cursor.exists()), (5, False))
        self.assertEqual(self.w.run("--max-checks", "1")["stopped"], "bound reached")

    def test_sample_and_census(self):
        for _ in range(6):
            self.w.bundle()
        summary = self.w.run("--sample", "4", "--seed", "3")
        self.assertEqual((summary["bundles"], summary["complete"]), (4, False))
        self.assertEqual(self.w.run("--sample", "9")["bundles"], 6)
        summary = self.w.run("--no-hash")
        self.assertEqual((summary["mode"], summary["bundles"], summary["read_bytes"]), ("census", 6, 0))

    def test_reads_are_slowed_to_the_rate(self):
        self.w.bundle([JP2 + b"x" * 100_000, JPEG + b"y" * 100_000])
        began = time.monotonic()
        self.w.run("--max-read-mib-per-sec", "1")
        self.assertGreater(time.monotonic() - began, 0.35)

    def test_reads_without_a_rate_still_tell_the_watchdog(self):
        beats = []
        bic.Throttle(0, lambda: beats.append(1))(10)
        self.assertEqual(beats, [1])


class Pool(unittest.TestCase):
    def test_a_zfs_mount_gives_its_pool_and_another_needs_a_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = os.stat(tmp).st_dev
            info = Path(tmp) / "mountinfo"
            info.write_text(f"36 35 {os.major(dev)}:{os.minor(dev)} / /x rw - zfs fast/data/x rw\n"
                            "37 35 0:999 / /y rw,noatime shared:1 - zfs cold/y rw\n"
                            "38 35 0:998 / /z rw - nfs4 server:/z rw\n")
            with mock.patch.object(bic, "MOUNTINFO", str(info)):
                pools = bic.Pools(tmp, None, [], 60)
                self.assertEqual(pools.download, "fast")
                cold, unnamed = os.makedev(0, 999), os.makedev(0, 998)
                self.assertTrue(pools.apart(dev, cold))
                for pair in ((dev, dev), (dev, unnamed), (unnamed, cold), (cold, cold)):
                    self.assertFalse(pools.apart(*pair))
                with self.assertRaises(SystemExit):
                    bic.Pools(tmp, None, [(tmp, "cold")], 60)
            info.write_text("")
            with mock.patch.object(bic, "MOUNTINFO", str(info)):
                self.assertIsNone(bic.Pools(tmp, None, [], 60).download)
                self.assertFalse(bic.Pools(tmp, "a", [(tmp, "a")], 60).apart(dev, dev))

    def test_a_kept_directory_that_does_not_answer_ends_the_run(self):
        with mock.patch.object(bic.subprocess, "Popen", lambda argv, _real=bic.subprocess.Popen, **k:
                                  _real(["sleep", "30"], **k)), self.assertRaises(SystemExit):
            bic.device_of("/", 0.2)

    def test_the_hierarchy_is_boincs(self):
        # dir_hier_path("input_1") with a fanout of 1024: md5 characters 1 to 7.
        digest = hashlib.md5(b"input_1").hexdigest()
        self.assertEqual(bic.hier_dir("input_1", 1024), "%x" % (int(digest[1:8], 16) % 1024))


class Apply(Case):
    def test_deletes_only_the_planned_pages_and_journals_each(self):
        bundle, jobs = self.w.bundle()
        summary = self.w.planned()
        later, _ = self.w.bundle()
        done = self.w.apply(summary)
        self.assertEqual((done["bundles"], done["kept"], self.w.code), (1, {}, 0))
        self.assertFalse(self.w.pages(bundle).exists())
        self.assertTrue(self.w.pages(later).exists() and self.w.path(bundle + "_ocr_bundle_json").exists())
        self.assertTrue(self.w.kept_path(jobs[0]).exists())
        self.assertEqual([x["action"] for x in self.w.lines()], ["deleting", "deleted"])
        self.assertEqual({(x["bundle"], x["commit"], x["plan_sha256"]) for x in self.w.lines()},
                         {(bundle, "abc", summary["plan_sha256"])})
        self.assertEqual(self.w.apply(summary)["kept"], {"not in the download tree": {"bundles": 1, "bytes": 0}})

    def test_small_batches_go_on_where_the_last_one_ended(self):
        for _ in range(3):
            self.w.bundle()
        summary = self.w.planned()
        self.assertEqual([self.w.apply(summary, "--max-bundles", "2")["bundles"] for _ in range(3)], [2, 1, 0])
        self.assertEqual(len(self.w.lines()), 6)

    def refused(self, summary, *extra):
        with self.assertRaises(SystemExit):
            self.w.apply(summary, *extra)
        self.assertFalse(self.w.journal.exists() and self.w.journal.read_text())

    def test_refuses_a_plan_that_is_not_the_reviewed_one(self):
        bundle, _ = self.w.bundle()
        summary = self.w.planned()
        self.refused(summary, "--max-plan-age-hours", "0")
        self.refused(dict(summary, plan_sha256="0" * 64))
        self.w.plan.write_text(self.w.plan.read_text().replace('"scans": 2', '"scans": 3'))
        self.refused(summary)
        self.assertTrue(self.w.pages(bundle).exists())

    def test_refuses_a_replica_and_a_second_run(self):
        self.w.bundle()
        summary = self.w.planned()
        self.w.sql("UPDATE settings SET value = 1")
        self.refused(summary)
        self.w.sql("UPDATE settings SET value = 0")
        with open(self.w.journal, "a") as other:
            bic.fcntl.flock(other, bic.fcntl.LOCK_EX)
            self.refused(summary)

    def test_checks_every_condition_again(self):
        for change, why in (
                (lambda b, j: self.w.sql("UPDATE result SET server_state = 4"), "a result is not over"),
                (lambda b, j: self.w.workunit("retry", b + "_pages"), "another workunit names it"),
                (lambda b, j: self.w.record(j[0], "reserved"), "a page's result is not collected"),
                (lambda b, j: self.w.kept_path(j[0]).unlink(),
                 "a scan has no matching original in the kept store"),
                (lambda b, j: os.utime(self.w.pages(b), (PAST + 1, PAST + 1)), "not the file the plan describes")):
            with self.subTest(why=why):
                self.setUp()
                bundle, jobs = self.w.bundle()
                summary = self.w.planned()
                change(bundle, jobs)
                self.assertEqual(list(self.w.apply(summary)["kept"]), [why])
                self.assertTrue(self.w.pages(bundle).exists())
                self.assertEqual(self.w.journal.read_text(), "")

    def test_a_change_while_the_scans_are_read_keeps_the_bundle(self):
        for change, why in ((lambda b: self.w.workunit("retry", b + "_pages"), "another workunit names it"),
                            (lambda b: os.utime(self.w.pages(b)), "it changed while it was read")):
            with self.subTest(why=why):
                self.setUp()
                bundle, _ = self.w.bundle()
                summary = self.w.planned()
                with self.during_the_reads(lambda c=change, b=bundle: c(b)):
                    self.assertEqual(list(self.w.apply(summary)["kept"]), [why])
                self.assertTrue(self.w.pages(bundle).exists())

    def during_the_reads(self, change):
        real = bic.unproven

        def during(*args):
            found = real(*args)
            change()
            return found

        return mock.patch.object(bic, "unproven", during)

    def test_what_is_archived_while_the_scans_are_read_counts(self):
        bundle, jobs = self.w.bundle()
        summary = self.w.planned()
        live = self.w.dispatch / jobs[0]["id"]
        self.w.record(jobs[0], "published", self.w.archive / "batches/0001/handoff/dispatch/jobs")

        def archive():
            (live / "record.json").unlink()
            live.rmdir()
            self.w.record(jobs[0], "published", self.w.archive / "batches/0002/handoff/dispatch/jobs", held="scope")

        with self.during_the_reads(archive):
            self.assertEqual(list(self.w.apply(summary)["kept"]),
                             ["a page's archived dispatch record is unreadable or disputed"])
        self.assertTrue(self.w.pages(bundle).exists())

    def test_an_export_changed_while_the_scans_are_read_ends_the_run(self):
        bundle, _ = self.w.bundle(row=False)
        attempt = self.w.archive_rows(bundle)
        summary = self.w.planned()
        with self.during_the_reads(lambda: (attempt / "result.tsv").write_text("changed")), \
                self.assertRaises(SystemExit):
            self.w.apply(summary)
        self.assertTrue(self.w.pages(bundle).exists())
        self.assertEqual(self.w.journal.read_text(), "")

    def test_a_jobs_directory_that_goes_while_the_scans_are_read_ends_the_run(self):
        bundle, _ = self.w.bundle()
        summary = self.w.planned()
        jobs = self.w.root / "jobs"
        with self.during_the_reads(lambda: (jobs.rmdir(), jobs.symlink_to(self.w.base / "nowhere"))), \
                self.assertRaises(SystemExit):
            self.w.apply(summary)
        self.assertTrue(self.w.pages(bundle).exists())

    def test_a_replica_that_answers_after_a_failover_ends_the_run(self):
        bundle, _ = self.w.bundle()
        summary = self.w.planned()
        with self.during_the_reads(lambda: self.w.sql("UPDATE settings SET value = 1")), \
                self.assertRaises(SystemExit):
            self.w.apply(summary)
        self.assertTrue(self.w.pages(bundle).exists())

    def test_a_failed_unlink_ends_the_run(self):
        for _ in range(2):
            self.w.bundle()
        summary = self.w.planned()
        with mock.patch.object(bic.os, "unlink", side_effect=PermissionError("no")):
            done = self.w.apply(summary)
        self.assertEqual((self.w.code, done["stopped"], done["bundles"]), (1, "unlink failed", 0))
        self.assertEqual([x["action"] for x in self.w.lines()], ["deleting", "unlink failed"])

    def test_a_dry_run_and_a_deletion_do_not_mix(self):
        for extra in (["--apply"], ["--plan", "x"], ["--no-hash", "--plan-out", "x"],
                      ["--cursor", "x", "--sample", "2"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                self.w.run(*extra)


if __name__ == "__main__":
    unittest.main()
