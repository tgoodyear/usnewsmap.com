"""Tests for spool_archive.py (#1864, #2407), with a synthetic spool, campaign roots and archive only."""

import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = load("spool_archive")
OUTPUTS = tool.counted.OUTPUTS
DAY = 86400


def job_id(number):
    return f"{number:064x}"


class SpoolArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.spool = self.base / "results" / "8"
        self.spool.mkdir(parents=True)
        self.target = self.base / "archive" / "8"
        self.now = time.time()
        self.roots = {}

    def root(self, name, units, published_days_ago=1):
        root = self.base / "qwen" / name
        for number in units:
            unit = root / "units" / job_id(number)
            unit.mkdir(parents=True)
            (unit / "qwen.json").write_text(json.dumps({"v": 4, "id": job_id(number), "doc_id": f"page-{number}"}))
        table = self.base / "tables" / name / "pages.parquet"
        table.parent.mkdir(parents=True)
        table.write_bytes(b"PAR1 pages of " + name.encode())
        table.with_name("crops.parquet").write_bytes(b"PAR1 crops of " + name.encode())
        self.age(table, published_days_ago)
        self.roots[name] = (root, table)
        return root, table

    def age(self, path, days):
        when = self.now - days * DAY
        os.utime(path, (when, when))

    def result(self, number, days_ago=40, names=OUTPUTS):
        for name in names:
            path = self.spool / f"usnm_qwen_{job_id(number)}__file_{name}"
            path.write_text(f"{name} of {number}\n")
            self.age(path, days_ago)

    def gave_up(self, number, days_ago=40, marker="_error"):
        path = self.spool / f"usnm_qwen_{job_id(number)}{marker}"
        path.write_text("")
        self.age(path, days_ago)

    def cover(self, *names, accounted=lambda workunit: True, shared={}):
        """Each campaign's coverage record as a collect that listed the spool now would write it."""
        for name in names or self.roots:
            root, table = self.roots[name]
            units = []
            for unit in sorted(path.name for path in (root / "units").iterdir()):
                workunit = f"usnm_qwen_{unit}"
                files = [{"name": path.name, "bytes": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns}
                         for path in sorted(self.spool.glob(f"{workunit}_*"))]
                if files:
                    units.append({"workunit": workunit, "spool": 0, "state": "result", "excluded": False,
                                  "pages": 1, "pages_joined": 1, "accounted": accounted(workunit), "files": files})
            record = {"schema": 2, "campaign": name, "listed_at": "2026-12-01T00:00:00Z",
                      "listed_at_unix": 1796083200, "qwen_root": str(root), "spools": [str(self.spool)],
                      "tables": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sorted(table.parent.glob("*.parquet"))},
                      "staged_sha256": hashlib.sha256("\n".join(sorted(
                          f"usnm_qwen_{path.name}" for path in (root / "units").iterdir())).encode()).hexdigest(),
                      "counts": {}, "units": units, "shared_pages": shared.get(name, [])}
            table.with_name("qwen-coverage.json").write_text(json.dumps(record))

    def campaigns(self, *names):
        return [f"{self.roots[name][0]}={self.roots[name][1]}" for name in names or self.roots]

    def archive(self, *extra, campaigns=None, target=None, feed=("--feed-campaign", "another-campaign")):
        argv = [*feed, "--spool", str(self.spool), "--archive-dir", str(target or self.target)]
        for campaign in self.campaigns() if campaigns is None else campaigns:
            argv += ["--campaign", campaign]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(argv + list(extra))
        lines = [json.loads(line) for line in (out.getvalue() + err.getvalue()).splitlines()]
        self.assertEqual(len(lines), 1, lines)
        return code, lines[0]

    def tree(self, root):
        return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}

    def quiet_spool(self):
        """Two campaigns, three units with a result and one BOINC gave up: ten files, all covered."""
        self.root("first", [1, 2, 9])
        self.root("second", [3, 4])
        for number in (1, 2, 3):
            self.result(number)
        self.gave_up(4)
        self.cover()

    def stop_after(self, count):
        unlink, removed = os.unlink, []

        def stopped(path):
            if len(removed) == count:
                raise KeyboardInterrupt
            removed.append(Path(path))
            unlink(path)

        return mock.patch.object(tool.os, "unlink", stopped), removed

    # the plan

    def test_the_dry_run_writes_nothing(self):
        self.quiet_spool()
        before = self.tree(self.base)
        code, report = self.archive()
        self.assertEqual(code, 0, report)
        self.assertEqual((report["event"], report["applied"], report["files"]), ("boinc_spool_archive", False, 10))
        self.assertEqual(self.tree(self.base), before)
        self.assertFalse(self.target.exists())

    def test_a_dry_run_on_an_existing_archive_directory_writes_nothing(self):
        self.quiet_spool()
        self.target.mkdir(parents=True)
        before = self.tree(self.base)
        code, report = self.archive()
        self.assertEqual((code, report["applied"]), (0, False))
        self.assertEqual(self.tree(self.base), before)
        self.assertFalse((self.target / ".lock").exists())

    def test_apply_moves_every_file_and_keeps_its_name_content_and_time(self):
        self.quiet_spool()
        before = self.tree(self.spool)
        times = {path.name: path.stat().st_mtime_ns for path in self.spool.iterdir()}
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual((report["applied"], report["copied"], report["removed"], report["archived_files"]),
                         (True, 10, 10, 10))
        self.assertEqual(list(self.spool.iterdir()), [])
        files = self.target / "files"
        self.assertEqual(report["collect_spool"], str(files))
        self.assertEqual(self.tree(files), before)
        self.assertEqual({path.name: path.stat().st_mtime_ns for path in files.iterdir()}, times)
        manifest = json.loads((self.target / "manifest.json").read_text())
        for name, digest in manifest["files"].items():
            self.assertEqual(digest, tool.sha256_file(files / name))
        receipt = json.loads((self.target / "receipt.json").read_text())
        self.assertEqual((receipt["files"], receipt["bytes"]), (10, sum(len(data) for data in before.values())))

    def shared_spool(self):
        """More pages two units read than a report's sample holds, each with both results."""
        self.quiet_spool()
        results = [f"usnm_qwen_{job_id(number)}" for number in (1, 2)]
        pages = [{"doc_id": f"page-{number:02}", "staged": 2, "results": results}
                 for number in range(tool.counted.SAMPLE + 2)]
        self.cover(shared={"first": pages})
        return pages

    def listed(self):
        return json.loads((self.target / "shared-pages.json").read_text())["campaigns"]

    def test_both_units_of_a_shared_page_are_archived_and_every_such_page_is_listed(self):
        pages = self.shared_spool()
        before = self.tree(self.spool)
        code, report = self.archive()
        self.assertEqual(code, 0, report)
        self.assertEqual(report["campaigns"][str(self.roots["first"][0])]["coverage"]["shared_pages"],
                         {"count": len(pages), "sample": pages[:tool.counted.SAMPLE]})
        self.assertFalse(self.target.exists())
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual(self.tree(self.target / "files"), before)
        self.assertEqual(self.listed(), {str(self.roots["first"][0]): pages, str(self.roots["second"][0]): []})

    def test_a_unit_staged_after_the_collect_keeps_the_spool(self):
        self.quiet_spool()
        unit = self.roots["first"][0] / "units" / job_id(7)
        unit.mkdir()
        (unit / "qwen.json").write_text(json.dumps({"v": 4, "id": job_id(7), "doc_id": "page-1"}))
        before = self.tree(self.spool)
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("collect this campaign again", report["blockers"][0])
        self.assertEqual(self.tree(self.spool), before)
        self.assertFalse((self.target / tool.INTENT).exists())
        self.cover("first")
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)

    def test_the_list_of_shared_pages_is_there_before_the_first_removal(self):
        pages = self.shared_spool()
        stopped, removed = self.stop_after(0)
        with stopped, self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        self.assertEqual(removed, [])
        self.assertEqual(self.listed()[str(self.roots["first"][0])], pages)
        # The resume keeps the plan's list, whatever a later collect published.
        self.cover()
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual((code, report.get("applied")), (0, True), report)
        self.assertEqual(self.listed()[str(self.roots["first"][0])], pages)

    def test_a_resume_without_the_plans_list_of_shared_pages_removes_nothing(self):
        self.shared_spool()
        stopped, _ = self.stop_after(3)
        with stopped, self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        left = self.tree(self.spool)
        self.assertEqual(len(left), 7)
        shared, intent = self.target / "shared-pages.json", self.target / "intent.json"
        good, planned = shared.read_bytes(), json.loads(intent.read_text())

        def refused():
            for extra in ((), ("--expect-files", "10", "--apply")):
                code, report = self.archive(*extra)
                self.assertEqual(code, 1, report)
                self.assertIn("is not the list of shared pages", report["refused"])
            self.assertEqual(self.tree(self.spool), left)
            self.assertFalse((self.target / "receipt.json").exists())

        shared.unlink()
        refused()
        shared.write_text("{}")
        refused()
        # An intent from before the list was written, with no list or with one added by hand.
        older = {key: value for key, value in planned.items() if key != "shared_pages_sha256"}
        intent.write_text(json.dumps(older))
        refused()
        shared.unlink()
        refused()
        shared.write_bytes(good)
        intent.write_text(json.dumps(planned))
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual((code, report.get("applied")), (0, True), report)

    def test_apply_needs_the_file_count_of_the_dry_run(self):
        self.quiet_spool()
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("--apply needs --expect-files", report["refused"])
        code, report = self.archive("--expect-files", "9", "--apply")
        self.assertIn("--expect-files 9 is not the 10 files", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)
        self.assertFalse((self.target / "intent.json").exists())

    def test_apply_is_refused_while_the_count_lists_a_blocker(self):
        self.quiet_spool()
        (self.roots["first"][0] / "HOLD").write_text("reopen pending\n")
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual((code, report["applied"]), (1, False))
        self.assertIn(f"{self.roots['first'][0]} is on hold (HOLD)", report["blockers"])
        self.assertFalse((self.target / "intent.json").exists())
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_the_archive_may_not_be_inside_the_spool_or_around_it(self):
        self.quiet_spool()
        for target in (self.spool / "archive", self.spool.parent):
            code, report = self.archive("--expect-files", "10", "--apply", target=target)
            self.assertEqual(code, 1)
            self.assertIn("must not hold one another", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    # (a) the coverage record

    def test_a_campaign_without_a_coverage_record_is_refused(self):
        self.quiet_spool()
        record = self.roots["second"][1].with_name("qwen-coverage.json")
        record.unlink()
        for extra in ((), ("--expect-files", "10", "--apply")):
            code, report = self.archive(*extra)
            self.assertEqual(code, 1)
            self.assertIn(f"{self.roots['second'][0]}: {record} is not a file", report["refused"])
        self.assertFalse((self.target / "intent.json").exists())
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_a_page_mode_campaign_moves_only_once_every_unit_is_accounted_for(self):
        # `qwen page-collect` writes ocr_outputs.jsonl, not pages.parquet, with its record beside it.
        root, _ = self.root("pages", [1, 2])
        rows = self.base / "held" / "ocr_outputs.jsonl"
        rows.parent.mkdir()
        rows.write_text("{}\n")
        self.roots["pages"] = (root, rows)
        self.result(1)
        self.result(2)
        record = rows.with_name("qwen-coverage.json")

        def cover(accounted):
            self.cover(accounted=accounted)
            written = json.loads(record.read_text())
            written["tables"] = {rows.name: hashlib.sha256(rows.read_bytes()).hexdigest()}
            record.write_text(json.dumps(written))

        cover(lambda workunit: not workunit.endswith("2"))
        code, report = self.archive("--apply", "--expect-files", "6")
        self.assertEqual(code, 1)
        self.assertIn(f"{root}: 3 of its 6 files are not covered by {record}", report["blockers"])
        self.assertEqual(len(list(self.spool.iterdir())), 6)
        cover(lambda workunit: True)
        code, report = self.archive("--apply", "--expect-files", "6")
        self.assertEqual(code, 0, report)
        self.assertEqual(list(self.spool.iterdir()), [])
        self.assertEqual(len(list((self.target / "files").iterdir())), 6)

    def test_a_campaign_with_no_file_in_the_spool_still_needs_its_record(self):
        self.quiet_spool()
        root, table = self.root("later", [50])
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn(f"{root}: {table.with_name('qwen-coverage.json')} is not a file", report["refused"])
        self.cover("later")
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)

    def test_records_written_in_a_container_are_archived_with_their_paths_mapped(self):
        self.quiet_spool()
        for _, table in self.roots.values():
            record = table.with_name("qwen-coverage.json")
            record.write_text(record.read_text().replace(str(self.base), "/project"))
        code, report = self.archive()
        self.assertEqual(code, 1)
        self.assertIn("is the record of /project/", report["refused"])
        mapped = ("--recorded-path", f"/project={self.base}")
        code, report = self.archive(*mapped)
        self.assertEqual((code, report["blockers"]), (0, []))
        code, report = self.archive(*mapped, "--expect-files", "10", "--apply")
        self.assertEqual((code, report["applied"]), (0, True))
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_a_campaign_given_without_a_table_is_refused(self):
        self.quiet_spool()
        root = self.roots["second"][0]
        code, report = self.archive(campaigns=self.campaigns("first") + [str(root)])
        self.assertEqual(code, 1)
        self.assertIn(f"{root}: no published table was given", report["refused"])

    def test_a_campaign_the_scheduled_feed_collects_is_refused(self):
        self.quiet_spool()
        name = sorted(self.roots)[0]
        root = self.roots[name][0]
        before = self.tree(self.spool)
        for given in (name, f"{name}=/project/ops/collector"):
            feed = ("--feed-campaign", "another-campaign", "--feed-campaign", given)
            for extra in ((), ("--apply", "--expect-files", "10")):
                code, report = self.archive(*extra, feed=feed)
                self.assertEqual(code, 1)
                self.assertEqual(report["blockers"], [tool.fed_message([str(root)])])
                self.assertEqual(self.tree(self.spool), before)
                self.assertFalse((self.target / "intent.json").exists())
        code, report = self.archive("--apply", "--expect-files", "10", feed=("--no-feed-campaigns",))
        self.assertEqual(code, 0, report)

    def test_a_fed_campaign_is_refused_under_a_symlinks_name(self):
        self.quiet_spool()
        name = sorted(self.roots)[0]
        root, table = self.roots[name]
        others = [f"{self.roots[other][0]}={self.roots[other][1]}" for other in self.roots if other != name]
        link = root.with_name("feed-name")
        link.symlink_to(root)
        # A link elsewhere is found only by the path given.
        far = self.base / "far-name"
        far.symlink_to(root)
        for given, fed in ((link, "feed-name"), (link, name), (root, "feed-name"), (far, "far-name"),
                           (far, "feed-name")):
            with self.subTest(given=given.name, fed=fed):
                code, report = self.archive("--apply", "--expect-files", "10", feed=("--feed-campaign", fed),
                                            campaigns=[f"{given}={table}", *others])
                self.assertEqual(code, 1)
                self.assertEqual(report["blockers"], [tool.fed_message([str(root)])])
                self.assertFalse((self.target / "intent.json").exists())
        with self.stop_after(3)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--apply", "--expect-files", "10", campaigns=[f"{far}={table}", *others])
        left = self.tree(self.spool)
        # The resume names the root itself. The plan's path for it still counts.
        code, report = self.archive("--apply", feed=("--feed-campaign", "far-name"))
        self.assertEqual(code, 1)
        self.assertIn("The archive is not resumed", report["refused"])
        self.assertEqual(self.tree(self.spool), left)
        code, report = self.archive("--apply")
        self.assertEqual(code, 0, report)

    def test_what_the_feed_collects_has_to_be_said(self):
        self.quiet_spool()
        root = next(iter(self.roots.values()))[0]
        for feed, message in (
                ((), "one of the arguments --feed-campaign --no-feed-campaigns is required"),
                (("--feed-campaign", "a-name", "--no-feed-campaigns"), "not allowed with argument"),
                # A path or an empty value would match no root and let a fed campaign through.
                (("--feed-campaign", str(root)), "the bare name"),
                (("--feed-campaign", ""), "the bare name")):
            err = io.StringIO()
            with self.subTest(feed=feed), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                tool.main([*feed, "--spool", str(self.spool), "--archive-dir", str(self.target),
                           "--campaign", self.campaigns()[0]])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn(message, err.getvalue())
        self.assertFalse(self.target.exists())

    def test_a_campaign_put_on_the_feed_after_the_plan_stops_the_resume(self):
        self.quiet_spool()
        name = sorted(self.roots)[0]
        with self.stop_after(3)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--apply", "--expect-files", "10")
        left = self.tree(self.spool)
        for extra in ((), ("--apply",)):
            code, report = self.archive(*extra, feed=("--feed-campaign", name))
            self.assertEqual(code, 1)
            self.assertIn("The archive is not resumed", report["refused"])
        self.assertEqual(self.tree(self.spool), left)
        self.assertFalse((self.target / "receipt.json").exists())
        code, report = self.archive("--apply")
        self.assertEqual(code, 0, report)

    def test_a_file_the_record_does_not_cover_is_not_archived(self):
        self.quiet_spool()
        self.cover("first", accounted=lambda workunit: workunit != f"usnm_qwen_{job_id(2)}")
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual((code, report["applied"]), (1, False))
        self.assertTrue(any("3 spool files are not covered by a coverage record" in blocker
                            for blocker in report["blockers"]), report["blockers"])
        self.assertFalse((self.target / "intent.json").exists())
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_a_file_changed_since_the_record_is_not_archived(self):
        self.quiet_spool()
        self.age(self.spool / f"usnm_qwen_{job_id(1)}__file_diag.txt", 45)
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertTrue(any("1 spool files are not covered" in blocker for blocker in report["blockers"]))
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_the_intent_names_the_files_as_the_record_lists_them(self):
        self.quiet_spool()
        with self.stop_after(0)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        intent = json.loads((self.target / "intent.json").read_text())
        records = {}
        for _, table in self.roots.values():
            for unit in json.loads(table.with_name("qwen-coverage.json").read_text())["units"]:
                records.update({entry["name"]: [entry["bytes"], entry["mtime_ns"]] for entry in unit["files"]})
        self.assertEqual(intent["files"], records)

    # (b) the lock

    def hold_lock(self):
        self.target.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.target / ".lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def test_a_held_lock_refuses_before_the_intent_or_receipt_is_read(self):
        self.quiet_spool()
        fd = self.hold_lock()
        (self.target / "intent.json").write_text("not json")
        (self.target / "receipt.json").write_text("not json")
        for extra in ((), ("--expect-files", "10", "--apply")):
            err = io.StringIO()
            with mock.patch.object(tool.json, "loads", side_effect=AssertionError("read under no lock")), \
                    contextlib.redirect_stderr(err):
                code = tool.main(["--no-feed-campaigns", "--spool", str(self.spool),
                                  "--archive-dir", str(self.target), *extra]
                                 + [arg for campaign in self.campaigns() for arg in ("--campaign", campaign)])
            self.assertEqual(code, 1)
            self.assertIn("is held by another archive run", json.loads(err.getvalue())["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)
        fcntl.flock(fd, fcntl.LOCK_UN)
        (self.target / "intent.json").unlink()
        (self.target / "receipt.json").unlink()
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)

    def test_the_lock_is_held_until_the_receipt_is_written(self):
        self.quiet_spool()
        write_json, seen = tool.write_json, []

        def probe(path, payload):
            fd = os.open(self.target / ".lock", os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append((path.name, "free"))
            except BlockingIOError:
                seen.append((path.name, "held"))
            finally:
                os.close(fd)
            write_json(path, payload)

        with mock.patch.object(tool, "write_json", probe):
            self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)
        self.assertEqual(seen, [(name, "held") for name in ("shared-pages.json", "intent.json", "manifest.json",
                                                         "receipt.json")])
        # Released once the run ends.
        self.hold_lock()

    def test_a_resume_takes_the_lock_too(self):
        self.quiet_spool()
        with self.stop_after(4)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        self.hold_lock()
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("is held by another archive run", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 6)

    def test_a_second_run_on_the_same_spool_into_another_archive_is_refused(self):
        self.quiet_spool()
        fd = os.open(self.spool, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, report = self.archive("--expect-files", "10", "--apply", target=self.base / "archive" / "other")
        self.assertEqual(code, 1)
        self.assertIn(f"{self.spool} is held by another archive run", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_a_symlinked_files_directory_is_refused(self):
        self.quiet_spool()
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        self.target.mkdir(parents=True)
        os.symlink(elsewhere, self.target / "files")
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("is not a directory of its own", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_a_hold_set_during_the_copy_stops_the_run_before_any_removal(self):
        self.quiet_spool()
        copy_file = tool.copy_file

        def holding(source, path, mtime_ns):
            copy_file(source, path, mtime_ns)
            (self.roots["first"][0] / "HOLD").write_text("reopen pending\n")

        with mock.patch.object(tool, "copy_file", holding):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("is on hold (HOLD)", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)
        self.assertFalse((self.target / "receipt.json").exists())

    def test_the_copy_time_is_set_before_its_fsync(self):
        self.quiet_spool()
        events, utime, fsync = [], os.utime, os.fsync
        source = next(self.spool.iterdir())

        def set_time(*args, **kwargs):
            events.append("utime")
            utime(*args, **kwargs)

        def sync(fd):
            events.append("fsync")
            fsync(fd)

        with mock.patch.object(tool.os, "utime", set_time), mock.patch.object(tool.os, "fsync", sync):
            tool.copy_file(source, self.base / "copy", 123456789000)
        self.assertEqual(events, ["utime", "fsync"])
        self.assertEqual((self.base / "copy").stat().st_mtime_ns, 123456789000)

    # (c) syncing the ancestors

    def synced_before_removal(self, *extra):
        events = []
        fsync_dir, unlink = tool.fsync_dir, os.unlink

        def sync(path):
            events.append(("sync", Path(path)))
            fsync_dir(path)

        def remove(path):
            events.append(("unlink", Path(path)))
            unlink(path)

        with mock.patch.object(tool, "fsync_dir", sync), mock.patch.object(tool.os, "unlink", remove):
            code, report = self.archive(*extra)
        first = next(index for index, event in enumerate(events) if event[0] == "unlink")
        return code, report, {path for kind, path in events[:first] if kind == "sync"}

    def ancestors(self):
        return {self.target / "files", self.target, *self.target.parents}

    def test_a_first_run_syncs_every_ancestor_before_any_removal(self):
        self.quiet_spool()
        code, report, synced = self.synced_before_removal("--expect-files", "10", "--apply")
        self.assertEqual(code, 0, report)
        self.assertLessEqual(self.ancestors(), synced)
        self.assertIn(Path("/"), synced)

    def test_a_resume_syncs_every_ancestor_before_any_removal(self):
        self.quiet_spool()
        with self.stop_after(4)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        code, report, synced = self.synced_before_removal("--apply")
        self.assertEqual((code, report["copied"], report["removed"]), (0, 0, 6))
        self.assertLessEqual(self.ancestors(), synced)

    def test_a_failed_sync_removes_nothing(self):
        self.quiet_spool()
        fsync_dir = tool.fsync_dir

        def failing(path):
            if Path(path) == self.target.parent:
                raise OSError("injected sync failure")
            fsync_dir(path)

        with mock.patch.object(tool, "fsync_dir", failing), self.assertRaises(OSError):
            self.archive("--expect-files", "10", "--apply")
        self.assertEqual(len(list(self.spool.iterdir())), 10)
        self.assertEqual(self.archive("--apply")[0], 0)
        self.assertEqual(list(self.spool.iterdir()), [])

    # stopped and changed runs, carried over from the first archive step

    def test_a_file_that_arrives_during_the_copy_stops_the_run_before_anything_is_removed(self):
        self.quiet_spool()
        copy_file, calls = tool.copy_file, []

        def late(source, path, mtime_ns):
            copy_file(source, path, mtime_ns)
            if not calls:
                self.result(9, days_ago=0)
            calls.append(path.name)

        with mock.patch.object(tool, "copy_file", late):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("3 entries arrived in the spool after the archive was planned", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 13)
        self.assertFalse((self.target / "receipt.json").exists())

    def test_a_copy_that_differs_is_never_followed_by_a_removal(self):
        self.quiet_spool()

        def short(source, path, mtime_ns):
            path.write_bytes(source.read_bytes()[:-1])

        with mock.patch.object(tool, "copy_file", short):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("is not the spool's file", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_a_run_stopped_while_removing_is_finished_by_running_it_again(self):
        self.quiet_spool()
        before = self.tree(self.spool)
        with self.stop_after(4)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        self.assertEqual(len(list(self.spool.iterdir())), 6)
        code, report = self.archive()
        self.assertEqual((code, report["applied"], report["resumed"]), (0, False, True))
        self.assertEqual(len(list(self.spool.iterdir())), 6)
        code, report = self.archive("--apply")
        self.assertEqual((code, report["copied"], report["removed"], report["archived_files"]), (0, 0, 6, 10))
        self.assertEqual(self.tree(self.target / "files"), before)

    def test_a_hold_set_after_the_plan_stops_the_resume_and_its_dry_run(self):
        self.quiet_spool()
        with self.stop_after(4)[0], self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        hold = self.roots["second"][0] / "HOLD"
        hold.write_text("reopen pending\n")
        for extra in ((), ("--apply",)):
            code, report = self.archive(*extra, campaigns=self.campaigns("first"))
            self.assertEqual(code, 1)
            self.assertIn(f"{self.roots['second'][0]} is on hold (HOLD)", report["refused"])
        hold.unlink()
        self.assertEqual(self.archive("--apply")[1]["removed"], 6)

    def test_a_file_that_arrives_while_the_spool_is_emptied_leaves_no_receipt(self):
        self.quiet_spool()
        unlink, removed = os.unlink, []

        def arriving(path):
            unlink(path)
            if not removed:
                self.result(9, days_ago=0)
            removed.append(path)

        with mock.patch.object(tool.os, "unlink", arriving):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("no receipt was written", report["refused"])
        self.assertFalse((self.target / "receipt.json").exists())

    def test_a_resume_refuses_when_an_archived_file_is_gone_from_both_places(self):
        self.quiet_spool()
        patch, removed = self.stop_after(2)
        with patch, self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        (self.target / "files" / removed[0].name).unlink()
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("is in neither the spool nor the archive", report["refused"])

    def test_a_finished_archive_is_not_run_again(self):
        self.quiet_spool()
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)
        self.result(1)
        code, report = self.archive("--expect-files", "3", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("this archive is finished", report["refused"])

    def test_another_spools_intent_is_refused(self):
        self.quiet_spool()
        other = self.base / "results" / "9"
        other.mkdir()
        self.target.mkdir(parents=True)
        (self.target / "intent.json").write_text(json.dumps({"schema": 2, "spool": str(other), "files": {}}))
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("is another spool's", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)


if __name__ == "__main__":
    unittest.main()
