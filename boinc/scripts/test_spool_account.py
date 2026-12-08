"""Tests for spool_account.py (#1864), with a synthetic spool and campaign roots only."""

import contextlib
import importlib.util
import io
import json
import os
import re
import tempfile
import time
import unittest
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
        table.write_bytes(b"PAR1")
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

    def campaigns(self, *names, table=True):
        return [f"{self.roots[name][0]}={self.roots[name][1]}" if table else str(self.roots[name][0])
                for name in names or self.roots]

    def run_tool(self, campaigns=None):
        argv = ["--spool", str(self.spool)]
        for campaign in self.campaigns() if campaigns is None else campaigns:
            argv += ["--campaign", campaign]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(argv)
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

    # account

    def test_account_counts_the_files_by_unit_and_campaign(self):
        self.quiet_spool()
        self.result(5, names=tool.OUTPUTS[:2])
        self.gave_up(5)
        self.root("third", [5])
        code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(report["event"], "boinc_spool_account")
        self.assertEqual((report["entries"], report["files"]), (13, 13))
        self.assertEqual(report["units"], {"total": 5, "with_result": 3, "gave_up": 2, "partial": 1,
                                           "partial_without_give_up": {"count": 0, "sample": []}})
        first = report["campaigns"][str(self.roots["first"][0])]
        self.assertEqual((first["staged_units"], first["units_in_spool"], first["files"],
                          first["staged_without_files"]), (3, 2, 6, 1))
        self.assertTrue(first["published_after_newest"])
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
        self.age(self.roots["first"][1], 0)
        _, report = self.run_tool()
        self.assertEqual(report["quiet_days"], 29.0)
        self.assertEqual(report["blockers"], ["the newest file is 29.0 days old; the rule asks for 30"])

    def test_a_campaign_published_before_its_newest_file_is_a_blocker(self):
        self.quiet_spool()
        root, table = self.roots["second"]
        self.age(table, 41)
        _, report = self.run_tool()
        self.assertFalse(report["campaigns"][str(root)]["published_after_newest"])
        self.assertEqual(len(report["blockers"]), 1)
        self.assertIn(f"{root}: {table} was not written at least 1 day after", report["blockers"][0])

    def test_a_table_written_within_a_day_of_the_newest_file_is_a_blocker(self):
        # The table's time is when its collect ended: one that ended hours after the last result
        # may have listed the spool before that result arrived.
        self.quiet_spool()
        root, table = self.roots["second"]
        self.age(table, 39.5)
        _, report = self.run_tool()
        self.assertFalse(report["campaigns"][str(root)]["published_after_newest"])
        self.assertEqual(len(report["blockers"]), 1)
        self.assertIn("so its collect may have started before that file", report["blockers"][0])
        self.age(table, 39)
        _, report = self.run_tool()
        self.assertTrue(report["campaigns"][str(root)]["published_after_newest"])
        self.assertEqual(report["blockers"], [])

    def test_a_unit_with_some_outputs_and_no_give_up_file_is_a_blocker(self):
        # Collect reads a unit's outputs only when all three are there.
        self.quiet_spool()
        self.root("third", [5])
        self.result(5, names=("readings.json", "result.json"))
        _, report = self.run_tool()
        self.assertEqual(report["units"]["partial_without_give_up"],
                         {"count": 1, "sample": [f"usnm_qwen_{job_id(5)}"]})
        self.assertEqual(report["blockers"],
                         ["1 units have some of their 3 outputs and no give-up file; collect reads none of them"])
        self.gave_up(5, marker="_no_output_files")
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
        self.assertRegex(contract, r"pub const MAX_JOB_JSON: usize = 512 \* 1024;")
        collect = (REPO / "crates/usnm-boinc/src/quality/collect.rs").read_text()
        self.assertIn('spool.join(format!("{workunit}__file_{n}"))', collect)
        for marker in tool.GAVE_UP:
            self.assertIn('format!("{workunit}' + marker + '")', collect)
        self.assertIn('root.join("HOLD")', (REPO / "crates/usnm-boinc/src/assess/mod.rs").read_text())


if __name__ == "__main__":
    unittest.main()
