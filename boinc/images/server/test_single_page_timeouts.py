"""Tests for single-page-timeouts.py (#2518): one attempt for a page that times out alone."""
import binascii
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "single_page_timeouts", Path(__file__).with_name("single-page-timeouts.py"))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

JOB = "a" * 64
OTHER = "b" * 64
TIMEOUT = ("Error: engine_timeout: tesseract took over 1800s\n"
           'usnm_engine_failure {"class":"timeout"}\n')


class Database:
    """A stand-in for the mysql client: workunits and their results, as the step reads them."""

    def __init__(self):
        self.workunits = {}
        self.results = []
        self.updates = []

    def workunit(self, name, max_error_results=3, error_mask=0, canonical=0, app="usnm_ocr"):
        self.workunits[name] = {"max_error_results": max_error_results,
                                "error_mask": error_mask, "canonical": canonical, "app": app}

    def result(self, name, stderr, server_state=5, outcome=3, host=7, exit_status=1):
        self.results.append({"id": len(self.results) + 1, "name": name, "stderr": stderr,
                             "server_state": server_state, "outcome": outcome, "host": host,
                             "exit_status": exit_status})

    def open(self, name):
        unit = self.workunits[name]
        return (unit["error_mask"] == 0 and unit["canonical"] == 0
                and unit["max_error_results"] > 0)

    def __call__(self, statement):
        names = MODULE.re.findall(r"'(usnm_[0-9a-z_]+)'", statement)
        if statement.lstrip().startswith("UPDATE"):
            self.updates.append(statement)
            assert "error_mask = 0" in statement and "DELETE" not in statement
            for name in names:
                if name in self.workunits and self.open(name):
                    self.workunits[name]["max_error_results"] = 0
            return []
        if "max_error_results = 0" in statement:
            return [[name] for name in names
                    if self.workunits.get(name, {}).get("max_error_results") == 0]
        rows = []
        for result in self.results:
            name = result["name"]
            unit = self.workunits[name]
            busy = any(r["name"] == name and r["server_state"] == 4 for r in self.results)
            if (unit["app"] != "usnm_ocr" or not MODULE.re.fullmatch(r"usnm_[0-9a-f]{64}", name)
                    or not self.open(name) or busy or result["server_state"] != 5
                    or result["outcome"] != 3 or MODULE.TIMEOUT_TEXT not in result["stderr"]):
                continue
            errors = sum(1 for r in self.results
                         if r["name"] == name and r["server_state"] == 5 and r["outcome"] == 3)
            tail = result["stderr"].encode()[-MODULE.TAIL_BYTES:]
            rows.append([name, str(result["id"]), str(result["host"]),
                         str(result["exit_status"]), binascii.hexlify(tail).decode().upper(),
                         str(errors)])
        return rows


class SinglePageTimeouts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.journal = str(Path(self.dir.name) / "maintenance" / "single-page-timeouts.jsonl")
        self.handoff = Path(self.dir.name) / "handoff"
        self.db = Database()

    def settle(self, *extra):
        out = io.StringIO()
        code = MODULE.main(["settle", "--mysql-defaults-file", "unused", "--database", "usnm",
                            "--journal", self.journal, "--handoff", str(self.handoff), *extra],
                           sql=self.db, out=out)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def listed(self):
        out = io.StringIO()
        self.assertEqual(MODULE.main(["list", "--journal", self.journal], out=out), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_a_single_page_that_times_out_is_set_aside_once_and_not_sent_again(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=12, exit_status=1)
        # The replacement result the transitioner made, not yet sent.
        self.db.result(f"usnm_{JOB}", "", server_state=2, outcome=0)
        record = self.handoff / "jobs" / JOB
        record.mkdir(parents=True)
        (record / "record.json").write_text(json.dumps(
            {"job": {"message": {"page": "sn1/1900-01-01/ed-1/seq-1"}}}))
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"]), (1, 1))
        # No further result can be made: the workunit allows no error result at all.
        self.assertEqual(self.db.workunits[f"usnm_{JOB}"]["max_error_results"], 0)
        self.assertEqual(len(self.db.updates), 1)
        self.assertIn("transition_time = UNIX_TIMESTAMP()", self.db.updates[0])
        self.assertNotIn("SET error_mask", self.db.updates[0])
        listed = self.listed()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["reason"], "single-page tesseract timeout")
        self.assertEqual(listed[0]["workunit"], f"usnm_{JOB}")
        self.assertEqual(listed[0]["job"], JOB)
        self.assertEqual(listed[0]["page"], "sn1/1900-01-01/ed-1/seq-1")
        self.assertEqual((listed[0]["host"], listed[0]["result"], listed[0]["error_results"]),
                         (12, 1, 1))
        # The next run finds nothing: one line, one update.
        again = self.settle("--apply")
        self.assertEqual((again["found"], again["set_aside"]), (0, 0))
        self.assertEqual(len(self.db.updates), 1)
        self.assertEqual(len(self.listed()), 1)

    def test_another_error_keeps_its_retries(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", "Error: tesseract exited 1\n"
                                      'usnm_engine_failure {"class":"exit"}\n')
        self.db.workunit(f"usnm_{OTHER}")
        # Another class that only quotes the message is not a timeout.
        self.db.result(f"usnm_{OTHER}", "note: tesseract took over 5s to start\n"
                                        'usnm_engine_failure {"class":"memory"}\n')
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"]), (0, 0))
        self.assertEqual(self.db.updates, [])
        self.assertEqual(self.db.workunits[f"usnm_{JOB}"]["max_error_results"], 3)
        self.assertEqual(self.db.workunits[f"usnm_{OTHER}"]["max_error_results"], 3)
        self.assertEqual(self.listed(), [])

    def test_a_timeout_without_the_failure_line_still_counts(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", "Error: tesseract took over 1800s\n")
        self.assertEqual(self.settle("--apply")["set_aside"], 1)

    def test_the_preview_writes_nothing(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        summary = self.settle()
        self.assertEqual((summary["found"], summary["set_aside"], summary["applied"]),
                         (1, 0, False))
        self.assertEqual(summary["workunits"], [f"usnm_{JOB}"])
        self.assertEqual(self.db.updates, [])
        self.assertFalse(Path(self.journal).exists())

    def test_a_bundle_a_running_unit_and_a_finished_unit_are_left_alone(self):
        bundle = "usnm_ocrb_" + "c" * 64
        self.db.workunit(bundle)
        self.db.result(bundle, TIMEOUT)
        # A replacement is already on a host: wait for it to end.
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.db.result(f"usnm_{JOB}", "", server_state=4, outcome=0)
        # Already failed for good, and one with a canonical result.
        self.db.workunit(f"usnm_{OTHER}", error_mask=2)
        self.db.result(f"usnm_{OTHER}", TIMEOUT)
        done = "usnm_" + "d" * 64
        self.db.workunit(done, canonical=9)
        self.db.result(done, TIMEOUT)
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"]), (0, 0))
        self.assertEqual(self.db.updates, [])

    def test_two_timeouts_on_one_workunit_make_one_line(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=3)
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=4)
        self.assertEqual(self.settle("--apply")["set_aside"], 1)
        listed = self.listed()
        self.assertEqual(len(listed), 1)
        self.assertEqual((listed[0]["host"], listed[0]["error_results"]), (3, 2))
        self.assertIsNone(listed[0]["page"])

    def test_a_row_with_an_odd_name_is_never_written_into_a_statement(self):
        rows = [["usnm_x' OR 1=1 --", "1", "1", "1",
                 binascii.hexlify(TIMEOUT.encode()).decode(), "1"]]
        self.assertEqual(MODULE.find(lambda _statement: rows, 10), [])

    def test_the_limit_is_bounded(self):
        with self.assertRaises(SystemExit):
            self.settle("--limit", "0")


if __name__ == "__main__":
    unittest.main()
