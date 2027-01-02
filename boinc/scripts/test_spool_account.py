"""Tests for spool_account.py (#1864, #2407), with a synthetic spool and campaign roots only."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = load("spool_account")
REPO = Path(__file__).resolve().parents[2]
DAY = 86400


def job_id(number):
    return f"{number:064x}"


class SpoolAccount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.spool = self.base / "results" / "8"
        self.spool.mkdir(parents=True)
        self.now = time.time()
        self.roots = {}

    def root(self, name, units, published_days_ago=1):
        """A campaign root with the units staged, and its table published that long ago."""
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

    def result(self, number, days_ago=40, names=tool.OUTPUTS):
        for name in names:
            path = self.spool / f"usnm_qwen_{job_id(number)}__file_{name}"
            path.write_text(f"{name} of {number}\n")
            self.age(path, days_ago)

    def gave_up(self, number, days_ago=40, marker="_error"):
        path = self.spool / f"usnm_qwen_{job_id(number)}{marker}"
        path.write_text("")
        self.age(path, days_ago)

    def cover(self, *names, accounted=lambda workunit: True, **changes):
        """Writes each campaign's coverage record as a collect that listed the spool now would:
        every staged unit with a file, each file with its size and time."""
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
                      "counts": {}, "units": units, "shared_pages": []}
            record.update(changes)
            table.with_name("qwen-coverage.json").write_text(json.dumps(record))

    def coverage(self, report, name):
        return report["campaigns"][str(self.roots[name][0])]["coverage"]

    def campaigns(self, *names, table=True):
        return [f"{self.roots[name][0]}={self.roots[name][1]}" if table else str(self.roots[name][0])
                for name in names or self.roots]

    def run_tool(self, campaigns=None, extra=()):
        argv = ["--spool", str(self.spool)]
        for campaign in self.campaigns() if campaigns is None else campaigns:
            argv += ["--campaign", campaign]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main([*argv, *extra])
        lines = [json.loads(line) for line in (out.getvalue() + err.getvalue()).splitlines()]
        self.assertEqual(len(lines), 1, lines)
        return code, lines[0]

    def tree(self, root):
        return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}

    def quiet_spool(self):
        """Two campaigns, three units with a result and one BOINC gave up: ten files."""
        self.root("first", [1, 2, 9])
        self.root("second", [3, 4])
        for number in (1, 2, 3):
            self.result(number)
        self.gave_up(4)
        self.cover()

    # account

    def test_account_counts_the_files_by_unit_and_campaign(self):
        self.quiet_spool()
        self.result(5, names=tool.OUTPUTS[:2])
        self.gave_up(5)
        self.root("third", [5])
        self.cover("third")
        code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(report["event"], "boinc_spool_account")
        self.assertEqual((report["entries"], report["files"]), (13, 13))
        self.assertEqual(report["units"], {"total": 5, "with_result": 3, "gave_up": 2, "partial": 1,
                                           "partial_without_give_up": {"count": 0, "sample": []}})
        first = report["campaigns"][str(self.roots["first"][0])]
        self.assertEqual((first["staged_units"], first["units_in_spool"], first["files"],
                          first["staged_without_files"]), (3, 2, 6, 1))
        self.assertEqual(first["coverage"], {
            "record": str(self.roots["first"][1].with_name("qwen-coverage.json")),
            "listed_at": "2026-12-01T00:00:00Z", "covered": 6,
            "not_listed": {"count": 0, "sample": []}, "changed_since": {"count": 0, "sample": []},
            "unit_not_accounted": {"count": 0, "sample": []}, "staged_as_recorded": True,
            "shared_pages": {"count": 0, "sample": []}})
        self.assertEqual(report["unstaged"]["count"], 0)
        self.assertEqual(report["quiet_days"], 40.0)
        self.assertEqual(report["blockers"], [])
        self.assertNotIn("archivable", report)

    def test_account_reads_only(self):
        self.quiet_spool()
        before = self.tree(self.base)
        self.run_tool()
        self.assertEqual(self.tree(self.base), before)

    def test_a_file_of_no_staged_unit_is_listed_as_a_blocker(self):
        self.quiet_spool()
        self.result(77)
        code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(report["unstaged"]["count"], 3)
        self.assertIn(f"usnm_qwen_{job_id(77)}__file_result.json", report["unstaged"]["sample"])
        self.assertIn("3 files belong to no staged unit of the campaigns given", report["blockers"])

    def test_an_entry_that_is_not_a_spool_file_is_a_blocker(self):
        self.quiet_spool()
        (self.spool / "notes.txt").write_text("x")
        (self.spool / f"usnm_qwen_{job_id(1)}__file_other.json").write_text("x")
        (self.spool / "sub").mkdir()
        os.symlink(self.spool / f"usnm_qwen_{job_id(1)}__file_result.json",
                   self.spool / f"usnm_qwen_{job_id(2)}_error")
        _, report = self.run_tool()
        self.assertEqual(report["unrecognised"]["count"], 4)
        self.assertIn("4 entries are not usnm_qwen spool files", report["blockers"])

    def test_a_recent_file_is_a_blocker(self):
        self.quiet_spool()
        self.gave_up(2, days_ago=29, marker="_no_output_files")
        self.cover("first")
        _, report = self.run_tool()
        self.assertEqual(report["quiet_days"], 29.0)
        self.assertEqual(report["blockers"], ["the newest file is 29.0 days old; the rule asks for 30"])

    # the coverage record (#2407)

    def test_a_campaign_with_files_and_no_coverage_record_is_a_blocker(self):
        self.quiet_spool()
        root, table = self.roots["second"]
        record = table.with_name("qwen-coverage.json")
        record.unlink()
        _, report = self.run_tool()
        self.assertEqual(self.coverage(report, "second")["record"], None)
        self.assertEqual(report["blockers"],
                         [f"{root}: {record} is not a file, so nothing shows which files its collect read"])

    def test_a_file_that_arrived_after_the_listing_is_not_covered(self):
        self.quiet_spool()
        self.root("third", [5, 6])
        self.result(5)
        self.cover("third")
        self.result(6)
        _, report = self.run_tool()
        coverage = self.coverage(report, "third")
        self.assertEqual((coverage["covered"], coverage["not_listed"]["count"]), (3, 3))
        self.assertIn(f"usnm_qwen_{job_id(6)}__file_result.json", coverage["not_listed"]["sample"])
        root, table = self.roots["third"]
        self.assertEqual(report["blockers"], [f"{root}: 3 of its 6 files are not covered by "
                                              f"{table.with_name('qwen-coverage.json')}"])

    def test_a_file_changed_after_the_listing_is_not_covered(self):
        self.quiet_spool()
        changed = self.spool / f"usnm_qwen_{job_id(1)}__file_readings.json"
        self.age(changed, 39)
        resized = self.spool / f"usnm_qwen_{job_id(2)}__file_diag.txt"
        when = resized.stat().st_mtime_ns
        resized.write_text("another diag\n")
        os.utime(resized, ns=(when, when))
        _, report = self.run_tool()
        coverage = self.coverage(report, "first")
        self.assertEqual(coverage["covered"], 4)
        self.assertEqual(coverage["changed_since"], {"count": 2, "sample": [changed.name, resized.name]})
        self.assertEqual(len(report["blockers"]), 1)
        self.assertIn("2 of its 6 files are not covered by", report["blockers"][0])

    def test_a_unit_the_record_does_not_account_for_is_not_covered(self):
        # A result whose page had no rows yet: collect published and never looked the readings up.
        self.quiet_spool()
        self.cover("first", accounted=lambda workunit: workunit != f"usnm_qwen_{job_id(2)}")
        _, report = self.run_tool()
        coverage = self.coverage(report, "first")
        self.assertEqual((coverage["covered"], coverage["unit_not_accounted"]["count"]), (3, 3))
        self.assertIn("3 of its 6 files are not covered by", report["blockers"][0])
        self.cover("first", accounted=lambda workunit: "yes")
        _, report = self.run_tool()
        self.assertEqual(self.coverage(report, "first")["unit_not_accounted"]["count"], 6)

    def test_a_record_of_other_tables_covers_nothing(self):
        # The record is written after the tables. A later publication that stopped between the
        # two leaves the earlier record beside newer tables.
        self.quiet_spool()
        root, table = self.roots["first"]
        record = table.with_name("qwen-coverage.json")
        for name in ("pages.parquet", "crops.parquet"):
            kept = table.with_name(name).read_bytes()
            table.with_name(name).write_bytes(b"PAR1 a later publication")
            _, report = self.run_tool()
            self.assertEqual(report["blockers"],
                             [f"{root}: {record} is not the record of the {name} beside it, so it covers nothing"])
            table.with_name(name).write_bytes(kept)
        table.with_name("crops.parquet").unlink()
        _, report = self.run_tool()
        self.assertIn("is not the record of the crops.parquet beside it", report["blockers"][0])

    def page_mode(self, name, units):
        """A page-mode campaign: `qwen page-collect` publishes two row files, not Parquet tables."""
        root, table = self.root(name, units)
        held = self.base / "held" / name
        held.mkdir(parents=True)
        tables = {"ocr_outputs.jsonl": b'{"doc_id":"page"}\n', "vlm_page_cost.jsonl": b""}
        for file, content in tables.items():
            (held / file).write_bytes(content)
        self.roots[name] = (root, held / "ocr_outputs.jsonl")
        return root, held, {file: hashlib.sha256(content).hexdigest() for file, content in tables.items()}

    def test_a_page_collect_record_covers_its_files(self):
        root, held, tables = self.page_mode("pages", [1, 2])
        self.result(1)
        self.gave_up(2)
        self.cover(tables=tables)
        _, report = self.run_tool()
        self.assertEqual(report["blockers"], [])
        self.assertEqual(self.coverage(report, "pages")["covered"], 4)
        # Rows written after the record, in either file, and the wrong file as the table.
        record = held / "qwen-coverage.json"
        for file in tables:
            kept = (held / file).read_bytes()
            (held / file).write_bytes(b"later rows\n")
            _, report = self.run_tool()
            self.assertEqual(report["blockers"],
                             [f"{root}: {record} is not the record of the {file} beside it, so it covers nothing"])
            (held / file).write_bytes(kept)
        _, report = self.run_tool([f"{root}={held / 'vlm_page_cost.jsonl'}"])
        self.assertEqual(report["blockers"], [f"{root}: {record} is the record of ocr_outputs.jsonl, "
                                              "not of vlm_page_cost.jsonl, so it covers nothing"])
        self.cover(tables={"vlm_page_cost.jsonl": tables["vlm_page_cost.jsonl"]})
        _, report = self.run_tool()
        self.assertIn("it names no pages.parquet and no ocr_outputs.jsonl", report["blockers"][0])

    def test_an_empty_table_of_another_name_is_refused(self):
        # Only give-ups: both row files are empty, so they have the same digest and only the
        # name tells them apart.
        root, held, _ = self.page_mode("pages", [1])
        self.gave_up(1)
        main, cost = held / "ocr_outputs.jsonl", held / "vlm_page_cost.jsonl"
        main.write_bytes(b"")
        self.assertEqual(main.read_bytes(), cost.read_bytes())
        empty = hashlib.sha256(b"").hexdigest()
        self.cover(tables={main.name: empty, cost.name: empty})
        _, report = self.run_tool()
        self.assertEqual((report["blockers"], self.coverage(report, "pages")["covered"]), ([], 1))
        refused = [f"{root}: {held / 'qwen-coverage.json'} is the record of ocr_outputs.jsonl, "
                   "not of vlm_page_cost.jsonl, so it covers nothing"]
        wrong = [f"{root}={cost}"]
        self.assertEqual(self.run_tool(wrong)[1]["blockers"], refused)
        main.write_bytes(b"later rows\n")
        self.assertEqual(self.run_tool(wrong)[1]["blockers"], refused)
        main.unlink()
        self.assertEqual(self.run_tool(wrong)[1]["blockers"], refused)

    def test_a_record_of_another_root_or_spool_covers_nothing(self):
        self.quiet_spool()
        root, table = self.roots["first"]
        record = table.with_name("qwen-coverage.json")
        self.cover("first", qwen_root=str(self.roots["second"][0]))
        _, report = self.run_tool()
        self.assertEqual(report["blockers"], [f"{root}: {record} is the record of {self.roots['second'][0]}, "
                                              f"not of {root}"])
        self.cover("first", spools=[str(self.base / "results" / "7")])
        _, report = self.run_tool()
        self.assertEqual(self.coverage(report, "first")["not_listed"]["count"], 6)
        self.assertEqual(report["blockers"], [f"{root}: 6 of its 6 files are not covered by {record}"])

    def test_a_record_written_in_a_container_is_read_with_its_paths_mapped(self):
        self.quiet_spool()
        for name in ("first", "second"):
            self.cover(name, qwen_root=f"/project/qwen/{name}", spools=["/project/results/8"])
        _, report = self.run_tool()
        self.assertEqual(len(report["blockers"]), 2)
        self.assertIn("is the record of /project/qwen/first, not of", report["blockers"][0])
        code, report = self.run_tool(extra=["--recorded-path", f"/project={self.base}"])
        self.assertEqual((code, report["blockers"]), (0, []))
        self.assertEqual(self.coverage(report, "first")["covered"], 6)
        # This host may reach the tree through a symlink.
        link = self.base / "link"
        link.symlink_to(self.base)
        self.assertEqual(self.run_tool(extra=["--recorded-path", f"/project={link}"])[1]["blockers"], [])
        # Another directory, or one whose name only starts the same way, does not match.
        for wrong in (f"/project={self.base / 'qwen'}", f"/proj={self.base}"):
            self.assertEqual(len(self.run_tool(extra=["--recorded-path", wrong])[1]["blockers"]), 2, wrong)
        # The mapped record of another root or spool still covers nothing.
        self.cover("first", qwen_root="/project/qwen/second", spools=["/project/results/8"])
        self.cover("second", qwen_root="/project/qwen/second", spools=["/project/results/7"])
        report = self.run_tool(extra=["--recorded-path", f"/project={self.base}"])[1]
        self.assertEqual(len(report["blockers"]), 2)

    def test_a_page_two_units_read_is_listed_and_blocks_nothing(self):
        self.quiet_spool()
        self.assertEqual(self.coverage(self.run_tool()[1], "first")["shared_pages"], {"count": 0, "sample": []})
        here = f"usnm_qwen_{job_id(1)}"
        both = {"doc_id": "page-a", "staged": 2, "results": [here, f"usnm_qwen_{job_id(2)}"]}
        # Its other result came from a unit of another batch.
        half = {"doc_id": "page-b", "staged": 3, "results": [here, f"usnm_qwen_{job_id(77)}"]}
        elsewhere = {"doc_id": "page-c", "staged": 2, "results": [f"usnm_qwen_{job_id(77)}"]}
        self.cover("first", shared_pages=[both, half, elsewhere])
        code, report = self.run_tool()
        self.assertEqual((code, report["blockers"]), (0, []))
        self.assertEqual(self.coverage(report, "first")["shared_pages"], {"count": 2, "sample": [both, half]})

    def test_the_longest_recorded_path_is_used(self):
        pairs = [("/project", "/a"), ("/project/results", "/b")]
        self.assertEqual(tool.here("/project/results/8", pairs), "/b/8")
        self.assertEqual(tool.here("/project/qwen/x", pairs), "/a/qwen/x")
        self.assertEqual(tool.here("/elsewhere", pairs), "/elsewhere")
        for bad in ("/project", "project=/a", "/project=a", "/project/=/a", "="):
            with self.assertRaises(tool.argparse.ArgumentTypeError):
                tool.recorded_path_arg(bad)

    def test_a_record_this_count_cannot_read_is_a_blocker(self):
        self.quiet_spool()
        root, table = self.roots["first"]
        record = table.with_name("qwen-coverage.json")
        good = json.loads(record.read_text())
        no_tables = {key: value for key, value in good.items() if key != "tables"}
        page = {"doc_id": "a", "staged": 2, "results": [good["units"][0]["workunit"]]}
        bad_unit = {**good, "units": [{**good["units"][0], "spool": 3}]}
        bad_file = {**good, "units": [{**good["units"][0], "files": [{"name": "x", "bytes": "1", "mtime_ns": 1}]}]}
        for text in ("{", "[]", json.dumps({**good, "schema": 1}), json.dumps({**good, "schema": 3}),
                     json.dumps({key: value for key, value in good.items() if key != "shared_pages"}),
                     json.dumps({key: value for key, value in good.items() if key != "staged_sha256"}),
                     json.dumps({**good, "staged_sha256": None}),
                     *(json.dumps({**good, "shared_pages": [{**page, **wrong}]})
                       for wrong in ({"doc_id": 7}, {"staged": "2"}, {"results": "x"}, {"results": [7]})),
                     json.dumps({**good, "shared_pages": [{"doc_id": "a"}]}), json.dumps(no_tables),
                     *(json.dumps({**good, "shared_pages": wrong}) for wrong in ({}, "", None, 0)),
                     json.dumps({**good, "tables": {"crops.parquet": "0"}}),
                     json.dumps({**good, "tables": {**good["tables"], "../pages.parquet": "0"}}),
                     json.dumps(bad_unit), json.dumps(bad_file), json.dumps({**good, "units": {}})):
            record.write_text(text)
            code, report = self.run_tool()
            self.assertEqual(code, 0, text)
            self.assertEqual(len(report["blockers"]), 1, text)
            self.assertIn(f"{root}: {record} ", report["blockers"][0], text)
            self.assertIn("can't be read as a coverage record", report["blockers"][0], text)
            self.assertEqual(self.coverage(report, "first")["record"], None, text)

    def test_a_unit_staged_or_removed_after_the_collect_is_a_blocker(self):
        # It has no file here, so every file is still covered, but it may read a page of this spool.
        self.quiet_spool()
        root, _ = self.roots["first"]
        unit = root / "units" / job_id(7)
        unit.mkdir()
        (unit / "qwen.json").write_text(json.dumps({"v": 4, "id": job_id(7), "doc_id": "page-1"}))
        for change in (lambda: None, lambda: (self.cover("first"), (unit / "qwen.json").unlink(), unit.rmdir())):
            change()
            _, report = self.run_tool()
            coverage = self.coverage(report, "first")
            self.assertEqual((coverage["covered"], coverage["staged_as_recorded"]), (6, False))
            self.assertEqual(len(report["blockers"]), 1)
            self.assertIn("collect this campaign again", report["blockers"][0])
        self.cover("first")
        self.assertEqual(self.run_tool()[1]["blockers"], [])

    def test_a_unit_cannot_cover_the_files_of_another(self):
        # One unit's files listed under another, with the sizes and times they have: no entry
        # accounts for the first unit, so the record covers nothing.
        self.quiet_spool()
        root, table = self.roots["first"]
        record = table.with_name("qwen-coverage.json")
        good = json.loads(record.read_text())
        one, other = good["units"][0], good["units"][1]
        self.assertNotEqual(one["workunit"], other["workunit"])
        moved = {**good, "units": [{**other, "files": one["files"] + other["files"]}]}
        not_a_spool_file = {**good, "units": [{**one, "files": [{**one["files"][0], "name": "notes.txt"}]}]}
        for wrong in (moved, not_a_spool_file, {**good, "units": [{**one, "workunit": 7}]}):
            record.write_text(json.dumps(wrong))
            code, report = self.run_tool()
            self.assertEqual(code, 0)
            self.assertEqual(len(report["blockers"]), 1)
            self.assertIn("can't be read as a coverage record", report["blockers"][0])
            self.assertIn("which is not one of its files", report["blockers"][0])
            self.assertEqual(self.coverage(report, "first")["record"], None)

    def test_a_record_or_table_that_cannot_be_opened_is_a_blocker(self):
        self.quiet_spool()
        root, table = self.roots["first"]
        record = table.with_name("qwen-coverage.json")
        real = Path.read_bytes

        def denied(path):
            if path == record:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with unittest.mock.patch.object(Path, "read_bytes", denied):
            code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(len(report["blockers"]), 1)
        self.assertIn(f"{root}: {record} or a table beside it can't be read (", report["blockers"][0])
        self.assertIn("Permission denied", report["blockers"][0])
        self.assertEqual(self.coverage(report, "second")["covered"], 4)
        with unittest.mock.patch.object(tool, "sha256_file", side_effect=PermissionError(13, "Permission denied")):
            code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(len(report["blockers"]), 2)
        self.assertIn("or a table beside it can't be read (", report["blockers"][0])

    def test_the_record_is_the_collectors(self):
        module = (REPO / "crates/usnm-boinc/src/quality/qwen_coverage.rs").read_text()
        self.assertIn(f'pub const FILE: &str = "{tool.COVERAGE_FILE}";', module)
        self.assertIn(f"pub const SCHEMA: u32 = {tool.COVERAGE_SCHEMA};", module)
        for field in ("schema", "qwen_root", "spools", "tables", "units", "listed_at", "workunit", "spool",
                      "accounted", "files", "name", "bytes", "mtime_ns", "shared_pages", "staged_sha256", "doc_id", "staged",
                      "results"):
            self.assertRegex(module, rf"pub {field}: ", field)
        collect = (REPO / "crates/usnm-boinc/src/quality/collect.rs").read_text()
        self.assertIn(f'"{tool.PAGES_TABLE}".into()', collect)
        page_collect = (REPO / "crates/usnm-boinc/src/qwen/page_collect.rs").read_text()
        self.assertIn(f'pub const OCR_OUTPUTS_FILE: &str = "{tool.PAGE_MODE_TABLE}";', page_collect)

    def test_a_unit_with_some_outputs_and_no_give_up_file_is_a_blocker(self):
        # Collect reads a unit's outputs only when all three are there.
        self.quiet_spool()
        self.root("third", [5])
        self.result(5, names=("readings.json", "result.json"))
        self.cover("third")
        _, report = self.run_tool()
        self.assertEqual(report["units"]["partial_without_give_up"],
                         {"count": 1, "sample": [f"usnm_qwen_{job_id(5)}"]})
        self.assertEqual(report["blockers"],
                         ["1 units have some of their 3 outputs and no give-up file; collect reads none of them"])
        self.gave_up(5, marker="_no_output_files")
        self.cover("third")
        _, report = self.run_tool()
        self.assertEqual(report["blockers"], [])

    def test_a_campaign_with_files_needs_its_table(self):
        self.quiet_spool()
        root, table = self.roots["second"]
        first = self.campaigns("first")
        _, report = self.run_tool(campaigns=first + [str(root)])
        self.assertEqual(report["blockers"], [f"{root}: no published table was given, so its last collect is unknown"])
        table.unlink()
        _, report = self.run_tool(campaigns=first + [f"{root}={table}"])
        self.assertEqual(report["blockers"], [f"{root}: {table} is not a file"])

    def test_a_campaign_with_no_file_in_the_spool_needs_no_table(self):
        self.quiet_spool()
        other, _ = self.root("later", [50, 51])
        _, report = self.run_tool(campaigns=self.campaigns("first", "second") + [str(other)])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["campaigns"][str(other)]["staged_without_files"], 2)

    def test_a_campaign_on_hold_is_a_blocker(self):
        self.quiet_spool()
        root = self.roots["first"][0]
        (root / "HOLD").write_text("reopen pending\n")
        _, report = self.run_tool()
        self.assertEqual(report["blockers"], [f"{root} is on hold (HOLD)"])

    def test_an_empty_spool_is_a_blocker(self):
        self.root("first", [1])
        _, report = self.run_tool()
        self.assertEqual(report["blockers"], ["the spool is empty"])

    def test_a_unit_without_a_job_id_is_refused(self):
        self.quiet_spool()
        (self.roots["first"][0] / "units" / job_id(1) / "qwen.json").write_text("[]")
        code, report = self.run_tool()
        self.assertEqual(code, 1)
        self.assertIn("names no job id", report["refused"])

    def test_relative_campaign_paths_are_reported_resolved(self):
        self.quiet_spool()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.base)
        relative = [f"qwen/{name}=tables/{name}/pages.parquet" for name in ("first", "second")]
        _, report = self.run_tool(campaigns=relative)
        self.assertEqual(sorted(report["campaigns"]), sorted(str(root) for root, _ in self.roots.values()))
        self.assertEqual(report["campaigns"][str(self.roots["first"][0])]["table"], str(self.roots["first"][1]))
        self.assertEqual(report["blockers"], [])

    def test_the_tool_has_no_step_that_writes(self):
        self.quiet_spool()
        for extra in (["archive"], ["--apply"], ["--archive-dir", str(self.base / "archive")]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                tool.main(["--spool", str(self.spool), "--campaign", self.campaigns()[0]] + extra)

    # the names this tool shares with the collector

    def test_the_names_are_the_collectors(self):
        module = (REPO / "crates/usnm-boinc/src/qwen/mod.rs").read_text()
        constants = dict(re.findall(r'pub const (\w+): &str = "([^"]+)";', module))
        self.assertEqual(constants["JOB_FILE"], tool.JOB_FILE)
        self.assertEqual(constants["APP"], tool.APP)
        outputs = re.search(r"pub fn outputs\(\) -> \[&'static str; 3\] \{\s*\[([A-Z_, ]+)\]", module)
        self.assertEqual(tuple(constants[name.strip()] for name in outputs[1].split(",")), tool.OUTPUTS)
        self.assertRegex(module, r'pub fn units\(root: &Path\) -> PathBuf \{\s*root\.join\("units"\)')
        contract = (REPO / "crates/usnm-ocr-contract/src/qwen.rs").read_text()
        self.assertIn('format!("usnm_qwen_{}", self.id)', contract)
        self.assertRegex(contract, r"pub const MAX_JOB_JSON: usize = 4 \* 1024 \* 1024;")
        collect = (REPO / "crates/usnm-boinc/src/quality/collect.rs").read_text()
        self.assertIn('spool.join(format!("{workunit}__file_{n}"))', collect)
        for marker in tool.GAVE_UP:
            self.assertIn('format!("{workunit}' + marker + '")', collect)
        self.assertIn('root.join("HOLD")', (REPO / "crates/usnm-boinc/src/assess/mod.rs").read_text())


if __name__ == "__main__":
    unittest.main()
