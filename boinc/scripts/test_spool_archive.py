"""Tests for spool_archive.py (#1864), with a synthetic spool, campaign roots and archive only."""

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
from unittest import mock


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = load("spool_archive")
REPO = Path(__file__).resolve().parents[2]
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

    def run_tool(self, step, *extra, campaigns=None):
        argv = [step, "--spool", str(self.spool)]
        for campaign in self.campaigns() if campaigns is None else campaigns:
            argv += ["--campaign", campaign]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(argv + list(extra))
        lines = [json.loads(line) for line in (out.getvalue() + err.getvalue()).splitlines()]
        self.assertEqual(len(lines), 1, lines)
        return code, lines[0]

    def archive(self, *extra, campaigns=None):
        return self.run_tool("archive", "--archive-dir", str(self.target), *extra, campaigns=campaigns)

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
        code, report = self.run_tool("account")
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
        self.assertTrue(report["archivable"])
        self.assertEqual(report["refusals"], [])

    def test_account_reads_only(self):
        self.quiet_spool()
        before = self.tree(self.base)
        self.run_tool("account")
        self.assertEqual(self.tree(self.base), before)

    def test_a_file_of_no_staged_unit_is_listed_and_blocks_the_archive(self):
        self.quiet_spool()
        self.result(77)
        code, report = self.run_tool("account")
        self.assertEqual(code, 0)
        self.assertEqual(report["unstaged"]["count"], 3)
        self.assertIn(f"usnm_qwen_{job_id(77)}__file_result.json", report["unstaged"]["sample"])
        self.assertFalse(report["archivable"])
        self.assertIn("3 files belong to no staged unit of the campaigns given", report["refusals"])

    def test_an_entry_that_is_not_a_spool_file_blocks_the_archive(self):
        self.quiet_spool()
        (self.spool / "notes.txt").write_text("x")
        (self.spool / f"usnm_qwen_{job_id(1)}__file_other.json").write_text("x")
        (self.spool / "sub").mkdir()
        os.symlink(self.spool / f"usnm_qwen_{job_id(1)}__file_result.json",
                   self.spool / f"usnm_qwen_{job_id(2)}_error")
        _, report = self.run_tool("account")
        self.assertEqual(report["unrecognised"]["count"], 4)
        self.assertIn("4 entries are not usnm_qwen spool files", report["refusals"])

    def test_a_recent_file_blocks_the_archive(self):
        self.quiet_spool()
        self.gave_up(2, days_ago=29, marker="_no_output_files")
        self.age(self.roots["first"][1], 0)
        _, report = self.run_tool("account")
        self.assertEqual(report["quiet_days"], 29.0)
        self.assertEqual(report["refusals"], ["the newest file is 29.0 days old; the rule asks for 30"])

    def test_a_campaign_published_before_its_newest_file_blocks_the_archive(self):
        self.quiet_spool()
        root, table = self.roots["second"]
        self.age(table, 41)
        _, report = self.run_tool("account")
        self.assertFalse(report["campaigns"][str(root)]["published_after_newest"])
        self.assertEqual(len(report["refusals"]), 1)
        self.assertIn(f"{root}: {table} was not written at least 1 day after", report["refusals"][0])

    def test_a_table_written_within_a_day_of_the_newest_file_blocks_the_archive(self):
        # The table's time is when its collect ended: one that ended hours after the last result
        # may have listed the spool before that result arrived.
        self.quiet_spool()
        root, table = self.roots["second"]
        self.age(table, 39.5)
        _, report = self.run_tool("account")
        self.assertFalse(report["campaigns"][str(root)]["published_after_newest"])
        self.assertEqual(len(report["refusals"]), 1)
        self.assertIn("so its collect may have started before that file", report["refusals"][0])
        self.age(table, 39)
        _, report = self.run_tool("account")
        self.assertTrue(report["campaigns"][str(root)]["published_after_newest"])
        self.assertTrue(report["archivable"])

    def test_a_unit_with_some_outputs_and_no_give_up_file_blocks_the_archive(self):
        # Collect reads a unit's outputs only when all three are there.
        self.quiet_spool()
        self.root("third", [5])
        self.result(5, names=("readings.json", "result.json"))
        _, report = self.run_tool("account")
        self.assertEqual(report["units"]["partial_without_give_up"],
                         {"count": 1, "sample": [f"usnm_qwen_{job_id(5)}"]})
        self.assertEqual(report["refusals"],
                         ["1 units have some of their 3 outputs and no give-up file; collect reads none of them"])
        code, report = self.archive("--expect-files", "12", "--apply")
        self.assertEqual((code, report["applied"]), (1, False))
        self.assertFalse(self.target.exists())
        self.gave_up(5, marker="_no_output_files")
        _, report = self.run_tool("account")
        self.assertTrue(report["archivable"])

    def test_a_campaign_with_files_needs_its_table(self):
        self.quiet_spool()
        root, table = self.roots["second"]
        first = self.campaigns("first")
        _, report = self.run_tool("account", campaigns=first + [str(root)])
        self.assertEqual(report["refusals"], [f"{root}: no published table was given, so its last collect is unknown"])
        table.unlink()
        _, report = self.run_tool("account", campaigns=first + [f"{root}={table}"])
        self.assertEqual(report["refusals"], [f"{root}: {table} is not a file"])

    def test_a_campaign_with_no_file_in_the_spool_needs_no_table(self):
        self.quiet_spool()
        other, _ = self.root("later", [50, 51])
        _, report = self.run_tool("account", campaigns=self.campaigns("first", "second") + [str(other)])
        self.assertTrue(report["archivable"])
        self.assertEqual(report["campaigns"][str(other)]["staged_without_files"], 2)

    def test_a_campaign_on_hold_blocks_the_archive(self):
        self.quiet_spool()
        root = self.roots["first"][0]
        (root / "HOLD").write_text("reopen pending\n")
        _, report = self.run_tool("account")
        self.assertEqual(report["refusals"], [f"{root} is on hold (HOLD)"])

    def test_an_empty_spool_is_not_archivable(self):
        self.root("first", [1])
        _, report = self.run_tool("account")
        self.assertEqual(report["refusals"], ["the spool is empty"])

    def test_a_unit_without_a_job_id_is_refused(self):
        self.quiet_spool()
        (self.roots["first"][0] / "units" / job_id(1) / "qwen.json").write_text("[]")
        code, report = self.run_tool("account")
        self.assertEqual(code, 1)
        self.assertIn("names no job id", report["refused"])

    # archive

    def test_the_dry_run_writes_nothing(self):
        self.quiet_spool()
        before = self.tree(self.base)
        code, report = self.archive()
        self.assertEqual(code, 0)
        self.assertEqual((report["event"], report["applied"], report["files"]), ("boinc_spool_archive", False, 10))
        self.assertEqual(self.tree(self.base), before)
        self.assertFalse(self.target.exists())

    def test_apply_moves_every_file_and_keeps_its_name_content_and_time(self):
        self.quiet_spool()
        before = self.tree(self.spool)
        times = {path.name: int(path.stat().st_mtime) for path in self.spool.iterdir()}
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual((report["applied"], report["copied"], report["removed"], report["archived_files"]),
                         (True, 10, 10, 10))
        self.assertEqual(list(self.spool.iterdir()), [])
        files = self.target / "files"
        self.assertEqual(report["collect_spool"], str(files.resolve()))
        self.assertEqual(self.tree(files), before)
        self.assertEqual({path.name: int(path.stat().st_mtime) for path in files.iterdir()}, times)
        manifest = json.loads((self.target / "manifest.json").read_text())
        self.assertEqual(set(manifest["files"]), set(before))
        for name, digest in manifest["files"].items():
            self.assertEqual(digest, tool.sha256_file(files / name))
        receipt = json.loads((self.target / "receipt.json").read_text())
        self.assertEqual(receipt["files"], 10)
        self.assertEqual(receipt["bytes"], sum(len(data) for data in before.values()))

    def test_apply_needs_the_file_count_of_the_dry_run(self):
        self.quiet_spool()
        before = self.tree(self.base)
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("--apply needs --expect-files", report["refused"])
        code, report = self.archive("--expect-files", "9", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("--expect-files 9 is not the 10 files", report["refused"])
        self.assertEqual(self.tree(self.base), before)

    def test_apply_is_refused_while_account_lists_a_reason(self):
        self.quiet_spool()
        self.result(77)
        before = self.tree(self.base)
        code, report = self.archive("--expect-files", "13", "--apply")
        self.assertEqual(code, 1)
        self.assertFalse(report["applied"])
        self.assertFalse(report["archivable"])
        self.assertEqual(self.tree(self.base), before)

    def test_the_archive_may_not_be_inside_the_spool_or_around_it(self):
        self.quiet_spool()
        for target in (self.spool / "archive", self.spool.parent):
            code, report = self.run_tool("archive", "--archive-dir", str(target), "--expect-files", "10", "--apply")
            self.assertEqual(code, 1)
            self.assertIn("must not hold one another", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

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
        # The late files stay refused on the next run: the batch is not quiet.
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(len(list(self.spool.iterdir())), 13)

    def test_a_file_that_changes_after_the_plan_stops_the_run(self):
        self.quiet_spool()
        copy_file, calls = tool.copy_file, []

        def rewritten(source, path, mtime_ns):
            copy_file(source, path, mtime_ns)
            if not calls:
                (self.spool / f"usnm_qwen_{job_id(3)}__file_result.json").write_text("another result\n")
            calls.append(path.name)

        with mock.patch.object(tool, "copy_file", rewritten):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("changed in the spool after the archive was planned", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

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
        unlink, removed = os.unlink, []

        def stopped(path):
            if len(removed) == 4:
                raise KeyboardInterrupt
            removed.append(path)
            unlink(path)

        with mock.patch.object(tool.os, "unlink", stopped), self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        self.assertEqual(len(list(self.spool.iterdir())), 6)
        self.assertFalse((self.target / "receipt.json").exists())
        # The dry run of a resume says so and changes nothing.
        code, report = self.archive()
        self.assertEqual((code, report["applied"], report["resumed"]), (0, False, True))
        self.assertEqual(len(list(self.spool.iterdir())), 6)
        code, report = self.archive("--apply")
        self.assertEqual(code, 0, report)
        self.assertEqual((report["copied"], report["removed"], report["archived_files"]), (0, 6, 10))
        self.assertEqual(list(self.spool.iterdir()), [])
        self.assertEqual(self.tree(self.target / "files"), before)

    def test_a_hold_set_after_the_plan_stops_the_resume_and_its_dry_run(self):
        self.quiet_spool()
        unlink, removed = os.unlink, []

        def stopped(path):
            if len(removed) == 4:
                raise KeyboardInterrupt
            removed.append(path)
            unlink(path)

        with mock.patch.object(tool.os, "unlink", stopped), self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        hold = self.roots["second"][0] / "HOLD"
        hold.write_text("reopen pending\n")
        # The plan's roots are checked, whatever campaigns this run names.
        for extra in ((), ("--apply",)):
            code, report = self.archive(*extra, campaigns=self.campaigns("first"))
            self.assertEqual(code, 1)
            self.assertIn(f"{self.roots['second'][0]} is on hold (HOLD)", report["refused"])
            self.assertEqual(len(list(self.spool.iterdir())), 6)
        self.assertFalse((self.target / "receipt.json").exists())
        hold.unlink()
        code, report = self.archive("--apply")
        self.assertEqual((code, report["removed"]), (0, 6))

    def test_a_relative_campaign_root_is_kept_resolved_so_a_resume_elsewhere_reads_its_hold(self):
        self.quiet_spool()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.base)
        relative = [f"qwen/{name}=tables/{name}/pages.parquet" for name in ("first", "second")]
        _, report = self.run_tool("account", campaigns=relative)
        self.assertEqual(sorted(report["campaigns"]), sorted(str(root) for root, _ in self.roots.values()))
        self.assertEqual(report["campaigns"][str(self.roots["first"][0])]["table"], str(self.roots["first"][1]))
        unlink, removed = os.unlink, []

        def stopped(path):
            if len(removed) == 4:
                raise KeyboardInterrupt
            removed.append(path)
            unlink(path)

        with mock.patch.object(tool.os, "unlink", stopped), self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply", campaigns=relative)
        intent = json.loads((self.target / "intent.json").read_text())
        self.assertEqual(sorted(intent["account"]["campaigns"]), sorted(str(root) for root, _ in self.roots.values()))
        (self.roots["first"][0] / "HOLD").write_text("reopen pending\n")
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        os.chdir(elsewhere)
        for campaigns in (relative, None):
            code, report = self.archive("--apply", campaigns=campaigns)
            self.assertEqual(code, 1)
            self.assertIn(f"{self.roots['first'][0]} is on hold (HOLD)", report["refused"])
            self.assertEqual(len(list(self.spool.iterdir())), 6)

    def test_a_file_that_changes_while_the_spool_is_emptied_is_not_removed(self):
        self.quiet_spool()
        unlink, removed = os.unlink, []
        late = self.spool / f"usnm_qwen_{job_id(3)}__file_result.json"

        def rewritten(path):
            unlink(path)
            if not removed:
                late.write_text("another result\n")
            removed.append(path)

        with mock.patch.object(tool.os, "unlink", rewritten):
            code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn(f"{late.name} changed in the spool while it was being emptied", report["refused"])
        self.assertEqual(late.read_text(), "another result\n")
        self.assertFalse((self.target / "receipt.json").exists())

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
        self.assertIn("3 entries arrived in the spool while it was being emptied", report["refused"])
        self.assertIn("no receipt was written", report["refused"])
        self.assertFalse((self.target / "receipt.json").exists())
        self.assertEqual(len(list(self.spool.iterdir())), 3)
        # The late files are never moved by this plan: the batch was not quiet.
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("3 entries arrived in the spool after the archive was planned", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 3)

    def test_a_resume_refuses_when_an_archived_file_is_gone_from_both_places(self):
        self.quiet_spool()
        unlink, removed = os.unlink, []

        def stopped(path):
            if len(removed) == 2:
                raise KeyboardInterrupt
            removed.append(Path(path))
            unlink(path)

        with mock.patch.object(tool.os, "unlink", stopped), self.assertRaises(KeyboardInterrupt):
            self.archive("--expect-files", "10", "--apply")
        (self.target / "files" / removed[0].name).unlink()
        code, report = self.archive("--apply")
        self.assertEqual(code, 1)
        self.assertIn("is in neither the spool nor the archive", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 8)

    def test_a_finished_archive_is_not_run_again(self):
        self.quiet_spool()
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)
        self.result(1)
        code, report = self.archive("--expect-files", "3", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("this archive is finished", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 3)

    def test_another_spools_intent_is_refused(self):
        self.quiet_spool()
        other = self.base / "results" / "9"
        other.mkdir()
        self.target.mkdir(parents=True)
        (self.target / "intent.json").write_text(json.dumps({"schema": 1, "spool": str(other.resolve()), "files": {}}))
        code, report = self.archive("--expect-files", "10", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("is another spool's", report["refused"])
        self.assertEqual(len(list(self.spool.iterdir())), 10)

    def test_the_archive_reads_as_a_spool_under_the_names_collect_looks_up(self):
        self.quiet_spool()
        self.assertEqual(self.archive("--expect-files", "10", "--apply")[0], 0)
        files = self.target / "files"
        for number in (1, 2, 3):
            for name in tool.OUTPUTS:
                self.assertTrue((files / f"usnm_qwen_{job_id(number)}__file_{name}").is_file())
        self.assertTrue((files / f"usnm_qwen_{job_id(4)}_error").is_file())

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
