"""Tests for single-page-timeouts.py (#2518): three tries for a page that times out alone."""
import binascii
import importlib.util
import io
import json
import tempfile
import os
import subprocess
import unittest
import unittest.mock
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
    """A stand-in for the mysql client: workunits and their results, as the step reads them.

    It keeps the same guards as the statements. `MySQLTests` runs the statements themselves.
    """

    def __init__(self):
        self.workunits = {}
        self.results = []
        self.updates = []
        self.sweeps = []
        self.before_update = None

    def workunit(self, name, max_error_results=3, error_mask=0, canonical=0, app="usnm_ocr"):
        self.workunits[name] = {"max_error_results": max_error_results,
                                "error_mask": error_mask, "canonical": canonical, "app": app}

    def result(self, name, stderr, server_state=5, outcome=3, host=7, exit_status=1):
        self.results.append({"id": len(self.results) + 1, "name": name, "stderr": stderr,
                             "server_state": server_state, "outcome": outcome, "host": host,
                             "exit_status": exit_status})

    def open(self, name):
        unit = self.workunits[name]
        held = any(r["name"] == name and (r["server_state"] == 4 or
                                          (r["server_state"] == 5 and r["outcome"] == 1))
                   for r in self.results)
        return (unit["error_mask"] == 0 and unit["canonical"] == 0
                and unit["max_error_results"] > 0 and not held)

    def __call__(self, statement):
        if "START TRANSACTION" in statement:
            if self.before_update:
                self.before_update()
            self.updates.append(statement)
            assert "SET error_mask" not in statement and "DELETE" not in statement
            rows = []
            for name in MODULE.re.findall(r"WHERE name = '([^']+)' FOR UPDATE", statement):
                closed = name in self.workunits and self.open(name)
                if closed:
                    self.workunits[name]["max_error_results"] = 0
                    for r in self.results:
                        if r["name"] == name and r["server_state"] == 2:
                            r["server_state"], r["outcome"] = 5, 5
                rows.append([name, "1" if closed else "0"])
            return rows
        if statement.lstrip().startswith("UPDATE result r JOIN workunit w"):
            self.sweeps.append(statement)
            for name in set(MODULE.re.findall(r"'(usnm_[0-9a-f]{64})'", statement)):
                if self.workunits[name]["max_error_results"] == 0:
                    for r in self.results:
                        if r["name"] == name and r["server_state"] == 2:
                            r["server_state"], r["outcome"] = 5, 5
            return []
        if statement.startswith("SELECT name FROM workunit WHERE name IN"):
            return [[name] for name in MODULE.re.findall(r"'(usnm_[0-9a-z_]+)'", statement)
                    if self.workunits.get(name, {}).get("max_error_results") == 0]
        after = int(MODULE.re.search(r"r\.id > (\d+)", statement).group(1))
        page = int(MODULE.re.search(r"LIMIT (\d+)", statement).group(1))
        tries = int(MODULE.re.search(r">= (\d+)", statement).group(1))
        rows = []
        for result in self.results:
            name = result["name"]
            unit = self.workunits[name]
            if (unit["app"] != "usnm_ocr" or not MODULE.re.fullmatch(r"usnm_[0-9a-f]{64}", name)
                    or not self.open(name) or result["id"] <= after
                    or result["server_state"] != 5 or result["outcome"] != 3
                    or MODULE.TIMEOUT_TEXT not in result["stderr"]):
                continue
            if result["id"] != max(r["id"] for r in self.results if r["name"] == name
                                   and r["server_state"] == 5 and r["outcome"] == 3):
                continue
            errors = [r for r in reversed(self.results)
                      if r["name"] == name and r["server_state"] == 5 and r["outcome"] == 3]
            if len(errors) < tries:
                continue
            tails = [r["stderr"].encode()[-MODULE.TAIL_BYTES:] for r in errors]
            rows.append([name, str(result["id"]), str(result["host"]),
                         str(result["exit_status"]), ",".join(binascii.hexlify(t).decode().upper() for t in tails),
                         str(len(errors))])
        return rows[:page]


class SinglePageTimeouts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.journal = str(Path(self.dir.name) / "maintenance" / "single-page-timeouts.jsonl")
        self.handoff = Path(self.dir.name) / "handoff"
        self.db = Database()

    def settle(self, *extra, tries=1):
        # One timeout is enough in most tests, which are about how a page is set aside. None
        # leaves the number of tries at the step's own default.
        if tries is not None:
            extra = ("--tries", str(tries), *extra)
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
        self.assertIn("w.transition_time = UNIX_TIMESTAMP()", self.db.updates[0])
        # The unsent replacement is ended as not needed, so no host can be sent it.
        self.assertEqual([(r["server_state"], r["outcome"]) for r in self.db.results],
                         [(5, 3), (5, 5)])
        listed = self.listed()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["reason"], "single-page tesseract timeout")
        self.assertEqual(listed[0]["state"], "set_aside")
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

    def test_a_replacement_that_came_back_or_was_sent_meanwhile_finishes(self):
        # A success that waits for the validator has no canonical result yet.
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.db.result(f"usnm_{JOB}", "", server_state=5, outcome=1)
        self.assertEqual(self.settle("--apply")["found"], 0)
        # The replacement is sent between the search and the update: the unit is checked
        # again under its locks and left open.
        self.db.workunit(f"usnm_{OTHER}")
        self.db.result(f"usnm_{OTHER}", TIMEOUT)
        self.db.result(f"usnm_{OTHER}", "", server_state=2, outcome=0)

        def sent():
            self.db.results[-1]["server_state"] = 4
        self.db.before_update = sent
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"]), (1, 0))
        self.assertEqual(self.db.workunits[f"usnm_{OTHER}"]["max_error_results"], 3)
        self.assertEqual(self.listed(), [])
        states = [json.loads(line)["state"] for line in Path(self.journal).read_text().splitlines()]
        self.assertEqual(states, ["planned", "left_open"])

    def test_a_run_that_stopped_after_its_update_is_finished_by_the_next(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.db.workunit(f"usnm_{OTHER}")
        self.db.result(f"usnm_{OTHER}", TIMEOUT)
        real = self.db.__call__
        state = {"fail": True}

        class Stop(Exception):
            pass

        def stops_after_update(statement):
            rows = real(statement)
            if "START TRANSACTION" in statement and state["fail"]:
                raise Stop()
            return rows
        with self.assertRaises(Stop):
            MODULE.settle(stops_after_update, self.journal, "", 10, True, "t0", tries=1)
        # Both units are closed and neither is listed yet: only the planned lines exist.
        self.assertEqual(self.listed(), [])
        state["fail"] = False
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"], summary["recovered"]), (0, 2, 2))
        self.assertEqual(sorted(line["workunit"] for line in self.listed()),
                         [f"usnm_{JOB}", f"usnm_{OTHER}"])
        # A planned line whose update never ran is closed as left open, and found again.
        third = "usnm_" + "e" * 64
        with open(self.journal, "a") as journal:
            journal.write(json.dumps({"workunit": third, "job": "e" * 64, "state": "planned"}) + "\n")
        self.db.workunit(third)
        self.db.result(third, TIMEOUT)
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"], summary["recovered"]), (1, 1, 0))
        self.assertEqual(len(self.listed()), 3)
        self.assertEqual(self.settle("--apply")["set_aside"], 0)

    def test_the_failure_line_is_read_as_the_server_reads_it(self):
        timed_out = MODULE.timed_out
        took = "Error: tesseract took over 1800s\n"
        # A wrapper's prefix before the marker, and text after the JSON.
        self.assertTrue(timed_out(took + 'wrapper: usnm_engine_failure {"class":"timeout"}</stderr_txt>\n'))
        self.assertFalse(timed_out(took + 'wrapper: usnm_engine_failure {"class":"memory"}</stderr_txt>\n'))
        # The last line with the marker counts.
        self.assertFalse(timed_out(took + 'usnm_engine_failure {"class":"timeout"}\n'
                                   'usnm_engine_failure {"class":"exit"}\n'))
        # A line that cannot be read is no line.
        self.assertTrue(timed_out(took + 'usnm_engine_failure {"class":"tim'))
        self.assertTrue(timed_out(took + "usnm_engine_failure [1]\n"))
        self.assertFalse(timed_out('usnm_engine_failure {"class":"timeout"}\n'))

    def test_rejected_results_do_not_use_up_the_limit(self):
        # An older result of another class that quotes the message comes first on every run.
        self.db.workunit(f"usnm_{OTHER}")
        self.db.result(f"usnm_{OTHER}", "note: tesseract took over 5s to start\n"
                                        'usnm_engine_failure {"class":"memory"}\n')
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        third = "usnm_" + "e" * 64
        self.db.workunit(third)
        self.db.result(third, TIMEOUT)
        with unittest.mock.patch.object(MODULE, "PAGE", 1):
            summary = self.settle("--apply", "--limit", "1")
        self.assertEqual(summary["workunits"], [f"usnm_{JOB}"])
        self.assertEqual(summary["set_aside"], 1)
        self.assertEqual(self.db.workunits[third]["max_error_results"], 3)

    def test_a_later_failure_of_another_kind_keeps_the_retries(self):
        # The page's record takes the newest client error (#1869). If that is not the time
        # limit, the unit is not set aside for it.
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.db.result(f"usnm_{JOB}", "Error: download failed\n")
        self.assertEqual(self.settle("--apply")["found"], 0)
        self.assertEqual(self.db.updates, [])

    def test_a_result_the_transitioner_adds_after_the_fact_is_ended_on_the_next_run(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.assertEqual(self.settle("--apply")["set_aside"], 1)
        # The transitioner had read the unit before it was closed, and adds a replacement.
        self.db.result(f"usnm_{JOB}", "", server_state=2, outcome=0)
        summary = self.settle("--apply")
        self.assertEqual((summary["found"], summary["set_aside"]), (0, 0))
        self.assertEqual((self.db.results[-1]["server_state"], self.db.results[-1]["outcome"]), (5, 5))
        self.assertIn("transition_time = UNIX_TIMESTAMP()", self.db.sweeps[-1])
        self.assertEqual(len(self.listed()), 1)

    def test_a_line_cut_short_is_removed_and_an_unreadable_earlier_line_stops_the_run(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.assertEqual(self.settle("--apply")["set_aside"], 1)
        whole = Path(self.journal).read_bytes()
        self.db.workunit(f"usnm_{OTHER}")
        self.db.result(f"usnm_{OTHER}", TIMEOUT)
        with open(self.journal, "ab") as journal:
            journal.write(b'{"workunit": "usnm_' + OTHER.encode() + b'", "state": "plan')
        # The list passes over the cut line. The next run cuts it off and carries on.
        self.assertEqual(len(self.listed()), 1)
        self.assertEqual(self.settle("--apply")["set_aside"], 1)
        text = Path(self.journal).read_bytes()
        self.assertTrue(text.startswith(whole) and text.endswith(b"\n"))
        self.assertEqual([json.loads(line)["state"] for line in text.decode().splitlines()],
                         ["planned", "set_aside", "planned", "set_aside"])
        # A damaged line that is not the last is an error, and nothing is written.
        Path(self.journal).write_bytes(b"{not json\n" + text)
        updates = len(self.db.updates)
        with self.assertRaises(ValueError):
            self.settle("--apply")
        self.assertEqual(len(self.db.updates), updates)
        self.assertEqual(Path(self.journal).read_bytes(), b"{not json\n" + text)

    def test_a_run_out_of_time_starts_nothing_more(self):
        class Over:
            def over(self):
                return True
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.assertEqual(MODULE.settle(self.db, self.journal, "", 10, True, "t0", Over(), 1), ([], []))
        self.assertEqual(self.db.updates, [])
        with self.assertRaises(TimeoutError):
            MODULE.mysql("unused", "usnm", Over())("SELECT 1")
        with self.assertRaises(SystemExit):
            self.settle("--deadline-secs", "0")

    def test_a_run_that_finds_the_journal_held_is_skipped_and_says_so(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        Path(self.journal).parent.mkdir(parents=True, exist_ok=True)
        with open(self.journal, "a", encoding="utf-8") as held:
            MODULE.fcntl.flock(held, MODULE.fcntl.LOCK_EX)
            summary = self.settle("--apply")
        self.assertEqual(summary, {"reason": MODULE.REASON, "applied": False,
                                   "skipped": "another run holds the journal"})
        self.assertEqual((self.db.updates, Path(self.journal).read_bytes()), ([], b""))
        self.assertEqual(self.settle("--apply")["set_aside"], 1)

    def test_each_statement_carries_the_servers_own_limits(self):
        self.assertEqual(MODULE.session_limits(42.7),
                         "SET SESSION max_execution_time = 42700, innodb_lock_wait_timeout = 42;\n")
        self.assertEqual(MODULE.session_limits(0.0001),
                         "SET SESSION max_execution_time = 1, innodb_lock_wait_timeout = 1;\n")

    def test_two_timeouts_on_one_workunit_make_one_line(self):
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=3)
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=4)
        self.assertEqual(self.settle("--apply")["set_aside"], 1)
        listed = self.listed()
        self.assertEqual(len(listed), 1)
        self.assertEqual((listed[0]["host"], listed[0]["error_results"]), (4, 2))
        self.assertIsNone(listed[0]["page"])

    def test_a_row_with_an_odd_name_is_never_written_into_a_statement(self):
        rows = [["usnm_x' OR 1=1 --", "1", "1", "1",
                 binascii.hexlify(TIMEOUT.encode()).decode(), "1"]]
        self.assertEqual(MODULE.find(lambda _statement: rows, 10, tries=1), [])

    def test_the_limits_are_bounded(self):
        with self.assertRaises(SystemExit):
            self.settle("--limit", "0")
        for tries in (0, 4):
            with self.assertRaises(SystemExit):
                self.settle(tries=tries)

    def test_a_page_is_set_aside_after_its_third_timeout(self):
        self.db.workunit(f"usnm_{JOB}")
        for host in (3, 4):
            self.db.result(f"usnm_{JOB}", TIMEOUT, host=host)
            self.assertEqual(self.settle("--apply", tries=None)["found"], 0)
            self.assertEqual(self.db.workunits[f"usnm_{JOB}"]["max_error_results"], 3)
        self.db.result(f"usnm_{JOB}", TIMEOUT, host=5)
        self.assertEqual(self.settle("--apply", tries=None)["set_aside"], 1)
        self.assertEqual(self.db.workunits[f"usnm_{JOB}"]["max_error_results"], 0)
        listed = self.listed()[0]
        self.assertEqual((listed["host"], listed["error_results"], listed["timeouts"]), (5, 3, 3))

    def test_only_timeouts_count_as_tries(self):
        # Two timeouts and another failure that quotes the message: a try is left.
        self.db.workunit(f"usnm_{JOB}")
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.db.result(f"usnm_{JOB}", "note: tesseract took over 5s to start\n"
                                      'usnm_engine_failure {"class":"memory"}\n')
        self.db.result(f"usnm_{JOB}", TIMEOUT)
        self.assertEqual(self.settle("--apply", tries=None)["found"], 0)
        self.assertEqual(self.db.updates, [])
        self.assertEqual(self.settle("--apply", tries=2)["set_aside"], 1)
        self.assertEqual((self.listed()[0]["error_results"], self.listed()[0]["timeouts"]), (3, 2))


@unittest.skipUnless(os.environ.get("USNM_WORK_VOLUME_MYSQL_PORT"),
                     "set USNM_WORK_VOLUME_MYSQL_PORT for the isolated MySQL fixture")
class MySQLTests(unittest.TestCase):
    """The statements themselves, against a MySQL server, in a database of their own."""

    DATABASE = f"usnm_single_page_timeouts_{os.getpid()}"

    @classmethod
    def client(cls, statement, database="mysql"):
        out = subprocess.run(
            ["mysql", "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
             f"--port={os.environ['USNM_WORK_VOLUME_MYSQL_PORT']}", "--user=root",
             f"--database={database}", "--batch", "--skip-column-names", "--execute", statement],
            text=True, capture_output=True, check=True).stdout
        return [line.split("\t") for line in out.splitlines() if line]

    def sql(self, statement):
        return self.client(statement, self.DATABASE)

    def setUp(self):
        self.client(f"DROP DATABASE IF EXISTS {self.DATABASE}; CREATE DATABASE {self.DATABASE}")
        self.addCleanup(self.client, f"DROP DATABASE IF EXISTS {self.DATABASE}")
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.journal = str(Path(self.dir.name) / "single-page-timeouts.jsonl")
        timeout = binascii.hexlify(TIMEOUT.encode()).decode()
        other = binascii.hexlify(b'Error: tesseract exited 1\nusnm_engine_failure {"class":"exit"}\n').decode()
        quoted = binascii.hexlify(b'tesseract took over 5s to start\nusnm_engine_failure {"class":"memory"}\n').decode()
        name = lambda letter: "usnm_" + letter * 64  # noqa: E731
        self.name = name
        # 1 a timeout and an unsent replacement. 2 a replacement in progress. 3 a replacement
        # back as a success, not validated yet. 4 a bundle. 5 failed already. 6 has a canonical
        # result. 7 another error. 8 the native app. 9 another class that quotes the message.
        # 10 closed already. 11 a timeout and nothing else. 12 a timeout, then another error.
        self.sql(f"""
CREATE TABLE app (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(254) NOT NULL);
CREATE TABLE workunit (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(254) NOT NULL, appid INTEGER NOT NULL,
 error_mask INTEGER NOT NULL DEFAULT 0, canonical_resultid INTEGER NOT NULL DEFAULT 0,
 max_error_results INTEGER NOT NULL DEFAULT 3, transition_time INTEGER NOT NULL DEFAULT 0);
CREATE TABLE result (id INTEGER NOT NULL PRIMARY KEY, workunitid INTEGER NOT NULL, server_state INTEGER NOT NULL,
 outcome INTEGER NOT NULL, hostid INTEGER NOT NULL DEFAULT 0, exit_status INTEGER NOT NULL DEFAULT 0, stderr_out BLOB);
INSERT INTO app VALUES (1,'usnm_ocr'),(2,'usnm_ocr_native');
INSERT INTO workunit (id, name, appid) VALUES (1,'{name("1")}',1),(2,'{name("2")}',1),(3,'{name("3")}',1),
 (4,'usnm_ocrb_{"4" * 64}',1),(5,'{name("5")}',1),(6,'{name("6")}',1),(7,'{name("7")}',1),(8,'{name("8")}',2),
 (9,'{name("9")}',1),(10,'{name("a")}',1),(11,'{name("b")}',1),(12,'{name("c")}',1);
UPDATE workunit SET error_mask = 2 WHERE id = 5;
UPDATE workunit SET canonical_resultid = 99 WHERE id = 6;
UPDATE workunit SET max_error_results = 0 WHERE id = 10;
INSERT INTO result VALUES (9,9,5,3,19,1,UNHEX('{quoted}')),
 (10,1,5,3,12,1,UNHEX('{timeout}')),(11,1,2,0,0,0,''),
 (20,2,5,3,12,1,UNHEX('{timeout}')),(21,2,4,0,13,0,''),
 (30,3,5,3,12,1,UNHEX('{timeout}')),(31,3,5,1,13,0,''),
 (40,4,5,3,12,1,UNHEX('{timeout}')),(50,5,5,3,12,1,UNHEX('{timeout}')),
 (60,6,5,3,12,1,UNHEX('{timeout}')),(70,7,5,3,12,1,UNHEX('{other}')),
 (80,8,5,3,12,1,UNHEX('{timeout}')),(100,10,5,3,12,1,UNHEX('{timeout}')),
 (110,11,5,3,14,137,UNHEX('{timeout}')),
 (120,12,5,3,12,1,UNHEX('{timeout}')),(121,12,5,3,13,1,UNHEX('{other}'))""")

    def units(self):
        return {int(row[0]): (int(row[1]), int(row[2]) > 0) for row in self.sql(
            "SELECT id, max_error_results, transition_time FROM workunit ORDER BY id")}

    def test_only_an_open_single_page_unit_with_a_timeout_and_nothing_pending_is_closed(self):
        with unittest.mock.patch.object(MODULE, "PAGE", 2):
            found = MODULE.find(self.sql, 10, tries=1)
        self.assertEqual([(e["workunit"], e["result"], e["host"], e["exit_status"], e["error_results"])
                          for e in found],
                         [(self.name("1"), 10, 12, 1, 1), (self.name("b"), 110, 14, 137, 1)])
        before = self.units()
        found, done = MODULE.settle(self.sql, self.journal, "", 10, True, "t0", tries=1)
        self.assertEqual([line["workunit"] for line in done], [self.name("1"), self.name("b")])
        after = self.units()
        self.assertEqual((after[1], after[11]), ((0, True), (0, True)))
        for unit in (2, 3, 4, 5, 6, 7, 8, 9, 10, 12):
            self.assertEqual(after[unit], before[unit], unit)
        # The unsent replacement ended as not needed. No other result changed, none is gone.
        self.assertEqual(self.sql("SELECT id, server_state, outcome FROM result WHERE id IN (11, 21, 31)"
                                  " ORDER BY id"),
                         [["11", "5", "5"], ["21", "4", "0"], ["31", "5", "1"]])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM result"), [["16"]])
        # The transitioner adds a result to unit 1 after the fact, and unit 2 is not ours.
        self.sql("INSERT INTO result VALUES (12,1,2,0,0,0,''),(22,2,2,0,0,0,'');"
                 "UPDATE workunit SET transition_time = 1 WHERE id IN (1, 2)")
        self.assertEqual(MODULE.settle(self.sql, self.journal, "", 10, True, "t1", tries=1), ([], []))
        self.assertEqual(len(MODULE.read_list(self.journal)), 2)
        self.assertEqual(self.sql("SELECT id, server_state, outcome FROM result WHERE id IN (12, 22) ORDER BY id"),
                         [["12", "5", "5"], ["22", "2", "0"]])
        self.assertEqual(self.sql("SELECT id, transition_time > 1 FROM workunit WHERE id IN (1, 2) ORDER BY id"),
                         [["1", "1"], ["2", "0"]])

    def test_the_timeouts_of_a_unit_are_counted(self):
        # Unit 11 has one timeout. Two more come back, with more output than the 1,024 bytes
        # GROUP_CONCAT returns by default, and the page is found at the third only.
        long = binascii.hexlify(b"x" * 5000 + TIMEOUT.encode()).decode()
        self.assertEqual(MODULE.find(self.sql, 10), [])
        self.sql(f"INSERT INTO result VALUES (111,11,5,3,15,1,UNHEX('{long}'))")
        self.assertEqual(MODULE.find(self.sql, 10), [])
        self.sql(f"INSERT INTO result VALUES (112,11,5,3,16,1,UNHEX('{long}'))")
        # Unit 1 has three errors too, but one of them has no output and is no timeout.
        self.sql(f"INSERT INTO result VALUES (12,1,5,3,15,1,NULL),(13,1,5,3,16,1,UNHEX('{long}'))")
        found = MODULE.find(self.sql, 10)
        self.assertEqual([(e["workunit"], e["result"], e["error_results"], e["timeouts"])
                          for e in found], [(self.name("b"), 112, 3, 3)])

    def test_the_server_ends_a_read_or_a_lock_wait_past_the_limits(self):
        limits = MODULE.session_limits(1)
        self.assertEqual(self.sql(limits + "SELECT @@max_execution_time, @@innodb_lock_wait_timeout"),
                         [["1000", "1"]])
        with self.assertRaises(subprocess.CalledProcessError) as ended:
            self.sql(MODULE.session_limits(0.001) + "SELECT COUNT(*) FROM information_schema.columns a,"
                     " information_schema.columns b, information_schema.columns c")
        self.assertIn("3024", ended.exception.stderr)
        # Another session holds unit 1's row. The step's transaction gives up and changes nothing.
        holder = subprocess.Popen(
            ["mysql", "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
             f"--port={os.environ['USNM_WORK_VOLUME_MYSQL_PORT']}", "--user=root",
             f"--database={self.DATABASE}", "--execute",
             "START TRANSACTION; SELECT id FROM workunit WHERE id = 1 FOR UPDATE; SELECT SLEEP(4)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            MODULE.time.sleep(1)
            with self.assertRaises(subprocess.CalledProcessError):
                self.sql(limits + MODULE.SET_ASIDE.format(
                    name=self.name("1"), in_progress=4, over=5, success=1, didnt_need=5, unsent=2))
        finally:
            holder.wait()
        self.assertEqual(self.sql("SELECT max_error_results FROM workunit WHERE id = 1"), [["3"]])

    def test_a_replacement_sent_after_the_search_keeps_the_unit_open(self):
        def sent_meanwhile(statement):
            if "START TRANSACTION" in statement:
                self.sql("UPDATE result SET server_state = 4, hostid = 15 WHERE id = 11")
            return self.sql(statement)
        found, done = MODULE.settle(sent_meanwhile, self.journal, "", 10, True, "t0", tries=1)
        self.assertEqual(len(found), 2)
        self.assertEqual([line["workunit"] for line in done], [self.name("b")])
        self.assertEqual(self.units()[1], (3, False))
        self.assertEqual(self.sql("SELECT server_state, outcome FROM result WHERE id = 11"), [["4", "0"]])
        # A run that stopped after its update is finished by the next one.
        Path(self.journal).write_text(json.dumps(
            {"workunit": self.name("b"), "job": "b" * 64, "state": "planned"}) + "\n")
        found, done = MODULE.settle(self.sql, self.journal, "", 10, True, "t1", tries=1)
        self.assertEqual([(line["workunit"], line["recovered"]) for line in done], [(self.name("b"), True)])


if __name__ == "__main__":
    unittest.main()
