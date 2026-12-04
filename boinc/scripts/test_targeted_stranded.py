import importlib.util
import io
import json
from pathlib import Path
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("targeted_stranded", ROOT / "boinc/scripts/targeted-stranded.py")
S = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(S)

NOW = 1_800_000_000
DAY = 86400
JOB = ["%064x" % n for n in range(1, 6)]


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.sql = []
        self.params = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return (NOW,)


class Db:
    def __init__(self, rows):
        self.cur = Cursor(rows)

    def cursor(self):
        return self.cur


def row(n, results=0, exit_status=None, age=4 * DAY, delay_bound=3 * DAY, hosts="13", app="usnm_ocr",
        name=None):
    return (n, name or "usnm_" + JOB[n - 1], app, NOW - age, delay_bound, hosts, results, exit_status)


class TargetedStrandedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / "jobs" / JOB[0]).mkdir(parents=True)
        (self.dir / "jobs" / JOB[0] / "record.json").write_text(json.dumps({
            "stage": "submitted", "plan": "feed-4",
            "job": {"attempt": 1, "message": {"page": "sn1/1870-09-27/ed-1/seq-1"},
                    "engine": {"image": "sha256:" + "4" * 64, "timeout_secs": 1800}}}))

    def args(self, command, rows, **extra):
        values = dict(command=command, out=str(self.dir / "list.json"), stale_hours=6.0,
                      handoff=str(self.dir), project="/p", config="", db_ca="", db_defaults="",
                      app=None, any_name=False, apply=False, max_units=None, confirm_count=None,
                      journal=None, late_result_wait_secs=5.0)
        values.update(extra)
        return types.SimpleNamespace(**values), (lambda args: Db(rows))

    def test_a_unit_with_no_result_is_stranded_only_after_its_deadline(self):
        stale = 6 * 3600
        self.assertEqual(S.classify(0, 3 * DAY, 3 * DAY, stale), "assigned_no_result")
        self.assertIsNone(S.classify(0, 3 * DAY - 1, 3 * DAY, stale))
        # A delay_bound shorter than --stale-hours doesn't bring the deadline forward.
        self.assertIsNone(S.classify(0, 3600, 60, stale))
        self.assertEqual(S.classify(0, stale, 60, stale), "assigned_no_result")
        # Failed results strand a unit at once: no replacement is ever made.
        self.assertEqual(S.classify(2, 10, 3 * DAY, stale), "result_failed")

    def test_the_query_leaves_native_units_to_the_native_tool_and_needs_a_host_assignment(self):
        db = Db([])
        S.find(db.cur, str(self.dir), NOW, 6 * 3600)
        self.assertIn("p.name <> %(native)s", db.cur.sql[0])
        self.assertIn("t.target_type = %(host_target)s", db.cur.sql[0])
        self.assertEqual((db.cur.params[0]["native"], db.cur.params[0]["host_target"],
                          db.cur.params[0]["flag"]), ("usnm_ocr_native", 1, 2))

    def test_the_plan_counts_by_app_and_reason_and_records_the_original_hosts(self):
        rows = [row(1), row(2, results=1, exit_status=1, age=60, hosts=b"15,16"),
                row(3, age=DAY), row(4, app="usnm_line", name="usnm_gold_host13_7")]
        args, connect = self.args("plan", rows)
        out = io.StringIO()
        self.assertEqual(S.run(args, out, connect), 0)
        report = json.loads(out.getvalue())["candidates"]
        self.assertEqual(report["total"], 3)
        self.assertEqual(report["by_reason"], {"assigned_no_result": 2, "result_failed": 1})
        self.assertEqual(report["by_app"], {"usnm_line": {"assigned_no_result": 1, "result_failed": 0},
                                            "usnm_ocr": {"assigned_no_result": 1, "result_failed": 1}})
        units = json.loads(Path(args.out).read_text())["units"]
        entry = units["usnm_" + JOB[0]]
        self.assertEqual((entry["app"], entry["job"], entry["hosts"], entry["reason"], entry["page"],
                          entry["plan"], entry["image"]),
                         ("usnm_ocr", JOB[0], [13], "assigned_no_result", "sn1/1870-09-27/ed-1/seq-1",
                          "feed-4", "sha256:" + "4" * 64))
        self.assertEqual(units["usnm_" + JOB[1]]["hosts"], [15, 16])
        self.assertEqual(units["usnm_" + JOB[1]]["exit_status"], 1)
        self.assertIsNone(units["usnm_gold_host13_7"]["job"])
        out = io.StringIO()
        S.run(types.SimpleNamespace(command="count", out=args.out), out)
        self.assertEqual(json.loads(out.getvalue())["total"], 3)

    def test_the_list_is_never_shrunk_and_keeps_what_an_earlier_run_read_of_the_journal(self):
        args, connect = self.args("plan", [row(1), row(2)])
        S.run(args, io.StringIO(), connect)
        (self.dir / "jobs" / JOB[0] / "record.json").unlink()
        args, connect = self.args("plan", [row(1)])
        S.run(args, io.StringIO(), connect)
        units = S.load_list(args.out)
        self.assertEqual(len(units), 2)
        self.assertEqual(units["usnm_" + JOB[0]]["page"], "sn1/1870-09-27/ed-1/seq-1")

    def test_apply_needs_the_app_and_the_confirmed_count_and_cancels_only_that_apps_job_units(self):
        rows = [row(1), row(2, results=1, exit_status=1), row(3, app="usnm_line"),
                row(4, name="usnm_gold_host13_7")]
        calls = []

        def canceller(db, name):
            # The unit is already on disk when it is cancelled.
            self.assertIn(name, S.load_list(str(self.dir / "list.json")))
            calls.append(name)
            return name != "usnm_" + JOB[1], "ok"

        journal = str(self.dir / "journal.jsonl")
        full = {"max_units": 5, "confirm_count": 2, "journal": journal}
        for extra in ({"app": "usnm_ocr"}, full, {**full, "app": "usnm_ocr", "confirm_count": 3},
                      {**full, "app": "usnm_ocr_native"}):
            args, connect = self.args("settle", rows, apply=True, **extra)
            with self.assertRaises(SystemExit):
                S.run(args, io.StringIO(), connect, canceller)
        self.assertEqual(calls, [])
        # The preview says how many this run would cancel and how many other names it leaves.
        args, connect = self.args("settle", rows, app="usnm_ocr")
        out = io.StringIO()
        self.assertEqual(S.run(args, out, connect, canceller), 0)
        self.assertEqual(json.loads(out.getvalue())["settle"],
                         {"app": "usnm_ocr", "units": 2, "other_names_left": 1})
        self.assertEqual(calls, [])
        args, connect = self.args("settle", rows, apply=True, app="usnm_ocr", **full)
        out = io.StringIO()
        checked = []

        def none_late(db, names):
            checked.append(list(names))
            return {}

        self.assertEqual(S.run(args, out, connect, canceller, none_late, checked.append), 1)
        self.assertEqual(calls, ["usnm_" + JOB[0], "usnm_" + JOB[1]])
        # After the wait, only the unit that was cancelled is read again.
        self.assertEqual(checked, [5.0, ["usnm_" + JOB[0]]])
        report = json.loads(out.getvalue())
        self.assertEqual((report["cancelled"], report["skipped"], report["late_results"]), (1, 1, 0))
        units = S.load_list(args.out)
        self.assertIn("settled_at", units["usnm_" + JOB[0]])
        self.assertNotIn("settled_at", units["usnm_" + JOB[1]])
        lines = [json.loads(line) for line in Path(journal).read_text().splitlines()]
        self.assertEqual([(e["workunit"], e["hosts"], e["reason"], e["cancelled"]) for e in lines],
                         [("usnm_" + JOB[0], [13], "assigned_no_result", True),
                          ("usnm_" + JOB[1], [13], "result_failed", False)])

    def test_a_unit_with_another_name_is_cancelled_only_with_any_name_and_max_units_bounds_the_run(self):
        rows = [row(1), row(4, name="usnm_gold_host13_7"), row(5)]
        calls = []

        def canceller(db, name):
            calls.append(name)
            return True, "ok"

        args, connect = self.args("settle", rows, apply=True, app="usnm_ocr", any_name=True, max_units=2,
                                  confirm_count=3, journal=str(self.dir / "journal.jsonl"))
        self.assertEqual(S.run(args, io.StringIO(), connect, canceller, lambda db, names: {}, lambda secs: None), 0)
        self.assertEqual(calls, ["usnm_" + JOB[0], "usnm_gold_host13_7"])

    def test_a_result_the_scheduler_created_during_the_cancel_is_reported_and_fails_the_run(self):
        rows = [row(1), row(5)]
        journal = str(self.dir / "journal.jsonl")
        args, connect = self.args("settle", rows, apply=True, app="usnm_ocr", max_units=2, confirm_count=2,
                                  journal=journal, late_result_wait_secs=0.0)
        out = io.StringIO()
        waits = []
        late = lambda db, names: {"usnm_" + JOB[4]: [13]}
        self.assertEqual(S.run(args, out, connect, lambda db, name: (True, "cancelled"), late, waits.append), 1)
        self.assertEqual(waits, [0.0])
        report = json.loads(out.getvalue())
        self.assertEqual((report["cancelled"], report["skipped"], report["late_results"]), (2, 0, 1))
        units = S.load_list(args.out)
        self.assertEqual(units["usnm_" + JOB[4]]["late_result_hosts"], [13])
        self.assertIn("settled_at", units["usnm_" + JOB[4]])
        self.assertNotIn("late_result_hosts", units["usnm_" + JOB[0]])
        last = json.loads(Path(journal).read_text().splitlines()[-1])
        self.assertEqual((last["workunit"], last["late_result_hosts"]), ("usnm_" + JOB[4], [13]))
        # A later plan keeps the note.
        args, connect = self.args("plan", rows)
        self.assertEqual(S.run(args, io.StringIO(), connect), 0)
        self.assertEqual(S.load_list(args.out)["usnm_" + JOB[4]]["late_result_hosts"], [13])
        # Nothing cancelled: no wait and no second read.
        args, connect = self.args("settle", rows, apply=True, app="usnm_ocr", max_units=2, confirm_count=2,
                                  journal=journal)
        self.assertEqual(S.run(args, io.StringIO(), connect, lambda db, name: (False, "left"),
                               lambda db, names: self.fail("read again"), waits.append), 1)
        self.assertEqual(waits, [0.0])

    def test_the_late_result_query_asks_for_unsent_and_in_progress_results_of_the_given_units(self):
        class Conn(Db):
            commits = 0

            def commit(self):
                self.commits += 1

        db = Conn([("usnm_b", 13), ("usnm_b", 14)])
        self.assertEqual(S.late_results(db, ["usnm_a", "usnm_b"]), {"usnm_b": [13, 14]})
        self.assertIn("w.name IN (%s, %s) AND r.server_state IN (%s, %s)", db.cur.sql[0])
        self.assertEqual(db.cur.params[0], ["usnm_a", "usnm_b", S.UNSENT, S.IN_PROGRESS])
        self.assertEqual(db.commits, 1)
        self.assertEqual(S.late_results(db, []), {})

    def test_the_cancel_transaction_leaves_a_unit_with_a_result_alone(self):
        class Cur:
            rowcount = 0

            def __init__(self):
                self.sql = []

            def execute(self, sql, params=None):
                self.sql.append(sql)

            def fetchall(self):
                return ()

        class Conn:
            def __init__(self):
                self.cur, self.events = Cur(), []

            def cursor(self):
                return self.cur

            def begin(self):
                self.events.append("begin")

            def commit(self):
                self.events.append("commit")

            def rollback(self):
                self.events.append("rollback")

        db = Conn()
        self.assertEqual(S.cancel(db, "usnm_x"), (False, "left alone: a result is in progress or successful"))
        self.assertEqual(db.events, ["begin", "commit"])
        self.assertFalse(any("UPDATE result" in sql for sql in db.cur.sql))
        db = Conn()
        db.cur.rowcount = 1
        self.assertEqual(S.cancel(db, "usnm_x")[0], True)
        self.assertTrue(any("UPDATE result" in sql for sql in db.cur.sql))

    def test_the_database_config_follows_the_project_unless_one_is_named(self):
        seen = []
        kept, S.run = S.run, lambda args: seen.append(args.config) or 0
        try:
            S.main(["plan"])
            S.main(["settle", "--project", "/project/other"])
            S.main(["settle", "--project", "/project/other", "--config", "/tmp/c.xml"])
        finally:
            S.run = kept
        self.assertEqual(seen, [f"{S.DEFAULT_PROJECT}/config.xml",
                                "/project/other/config.xml", "/tmp/c.xml"])

    def test_a_file_that_is_not_the_list_is_never_overwritten(self):
        path = self.dir / "list.json"
        path.write_text(json.dumps({"schema": 1, "pages": {}}))
        args, connect = self.args("plan", [row(1)])
        with self.assertRaises(SystemExit):
            S.run(args, io.StringIO(), connect)
        self.assertEqual(json.loads(path.read_text()), {"schema": 1, "pages": {}})


if __name__ == "__main__":
    unittest.main()
