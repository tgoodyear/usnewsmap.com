"""The statements of `usnm-boinc start-failures` on a MySQL server (#2891). The Rust tests cover the
rule itself with a stand-in for the database."""
import os
import subprocess
import time
import unittest
from pathlib import Path

SQL = Path(__file__).resolve().parents[3] / "crates/usnm-boinc/src/start_failures"
HOUR = 3600
NO_GPU_SECS = 4 * HOUR
SUCCESS, FAILED, INVALID = (1, 0), (3, 1), (6, 0)
CRASH = (3, -1073741819)


@unittest.skipUnless(os.environ.get("USNM_WORK_VOLUME_MYSQL_PORT"),
                     "set USNM_WORK_VOLUME_MYSQL_PORT for the isolated MySQL fixture")
class StartFailuresSQLTests(unittest.TestCase):
    DATABASE = f"usnm_start_failures_{os.getpid()}"
    HOST, VERSION = 7, 2

    @staticmethod
    def command(statement, database):
        return ["mysql", "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
                f"--port={os.environ['USNM_WORK_VOLUME_MYSQL_PORT']}", "--user=root",
                f"--database={database}", "--batch", "--skip-column-names", "--execute", statement]

    @classmethod
    def client(cls, statement, database="mysql"):
        out = subprocess.run(cls.command(statement, database),
                             text=True, capture_output=True, check=True).stdout
        return [[int(value) for value in line.split("\t")] for line in out.splitlines() if line]

    def sql(self, statement):
        return self.client(statement, self.DATABASE)

    def setUp(self):
        self.client(f"DROP DATABASE IF EXISTS {self.DATABASE}; CREATE DATABASE {self.DATABASE}")
        self.addCleanup(self.client, f"DROP DATABASE IF EXISTS {self.DATABASE}")
        self.sql(f"""
CREATE TABLE host_app_version (host_id INTEGER NOT NULL, app_version_id INTEGER NOT NULL,
 max_jobs_per_day INTEGER NOT NULL, consecutive_valid INTEGER NOT NULL DEFAULT 0);
CREATE TABLE result (id INTEGER NOT NULL PRIMARY KEY, hostid INTEGER NOT NULL, app_version_id INTEGER NOT NULL,
 server_state INTEGER NOT NULL, outcome INTEGER NOT NULL, exit_status INTEGER NOT NULL,
 received_time INTEGER NOT NULL);
INSERT INTO host_app_version VALUES ({self.HOST},{self.VERSION},50000,0),({self.HOST},3,50000,0),(8,{self.VERSION},50000,0)""")
        self.now = self.sql("SELECT UNIX_TIMESTAMP()")[0][0]

    def report(self, id, ago, kind, host=HOST, version=VERSION, state=5):
        """A result that came back `ago` seconds before the test began."""
        outcome, exit_status = kind
        self.sql(f"INSERT INTO result VALUES ({id},{host},{version},{state},{outcome},{exit_status},{self.now - ago})")

    def text(self, name, **values):
        return (SQL / f"{name}.sql").read_text().format(
            host=self.HOST, version=self.VERSION, within=24 * HOUR, failures=3, **values)

    def failing_for(self):
        """How long before the test began the unbroken run of failures started."""
        return self.now - self.sql(self.text("failing_since"))[0][0]

    def limit_text(self, no_gpu=NO_GPU_SECS):
        rows = [row for row in self.newest if row[:2] == [self.HOST, self.VERSION]]
        times = [row[5] for row in rows]
        return self.text("limit", oldest=min(times), newest=max(times), no_gpu=no_gpu,
                         seen=",".join(str(row[2]) for row in rows),
                         failing_since=self.text("failing_since"))

    def quotas(self):
        return self.sql("SELECT max_jobs_per_day FROM host_app_version ORDER BY host_id, app_version_id")

    def limit(self, no_gpu=NO_GPU_SECS):
        """Sets the limit as the command does, from the newest three results it read before."""
        changed = self.sql(self.limit_text(no_gpu))
        quotas = self.quotas()
        self.assertEqual(quotas[1:], [[50000], [50000]])
        self.assertEqual(quotas[0], [1 if changed == [[1]] else 50000])
        return changed == [[1]]

    def look(self):
        self.newest = self.sql(self.text("newest"))
        return [row[2] for row in self.newest]

    def test_the_run_starts_after_the_last_result_that_breaks_it(self):
        for id, hours in ((1, 9), (2, 7), (3, 3), (4, 2), (5, 1)):
            self.report(id, hours * HOUR, FAILED)
        self.assertEqual(self.failing_for(), 9 * HOUR)
        # Results of another computer, of another version, and in progress break nothing.
        self.report(10, 90 * 60, SUCCESS, host=8)
        self.report(11, 90 * 60, SUCCESS, version=3)
        self.report(12, 90 * 60, SUCCESS, state=4)
        self.assertEqual(self.failing_for(), 9 * HOUR)
        for id, ago, kind, expected in ((20, 8 * HOUR, SUCCESS, 7), (21, 6 * HOUR, CRASH, 3),
                                        (22, 150 * 60, INVALID, 2)):
            with self.subTest(kind=kind):
                self.report(id, ago, kind)
                self.assertEqual(self.failing_for(), expected * HOUR)

    def test_a_failure_in_the_second_of_the_last_break_is_left_out(self):
        for id, hours in ((1, 6), (2, 2), (3, 1)):
            self.report(id, hours * HOUR, FAILED)
        self.report(4, 6 * HOUR, SUCCESS)
        self.assertEqual(self.failing_for(), 2 * HOUR)

    def test_a_run_without_failures_has_lasted_no_time(self):
        self.report(1, HOUR, SUCCESS)
        self.assertLessEqual(self.failing_for(), 0)

    def test_reports_older_than_a_day_do_not_count(self):
        for id, hours in ((1, 26), (2, 25), (3, 5), (4, 1)):
            self.report(id, hours * HOUR, FAILED)
        self.assertEqual(self.failing_for(), 5 * HOUR)
        self.assertEqual(self.look(), [4, 3])

    def test_the_newest_three_and_all_of_their_last_second_are_read(self):
        for id, ago in ((1, 50), (2, 40), (3, 30), (4, 30), (5, 20), (6, 10)):
            self.report(id, ago, FAILED)
        self.assertEqual(self.look(), [6, 5, 4, 3])
        self.sql(f"UPDATE host_app_version SET consecutive_valid=1 WHERE host_id={self.HOST}")
        self.assertEqual(self.look(), [])

    def three_without_a_gpu(self):
        for id, minutes in ((1, 330), (2, 30), (3, 20), (4, 10)):
            self.report(id, minutes * 60, FAILED)
        self.assertEqual(self.look(), [4, 3, 2])

    def test_hours_without_a_gpu_are_limited(self):
        self.three_without_a_gpu()
        self.assertTrue(self.limit())
        self.assertEqual(self.look(), [], "a limited version is not looked at again")

    def test_a_late_report_before_the_newest_three_shortens_the_run(self):
        for kind in (CRASH, SUCCESS):
            with self.subTest(kind=kind):
                self.sql("DELETE FROM result")
                self.three_without_a_gpu()
                self.assertEqual(self.failing_for(), 330 * 60)
                # Stamped before the oldest of the three and saved only now.
                self.report(5, 60 * 60, kind)
                self.assertFalse(self.limit())
        # A blocked program is limited at once, however long it has failed.
        self.assertTrue(self.limit(no_gpu=0))

    def test_a_late_report_among_the_newest_three_leaves_the_quota(self):
        for no_gpu in (0, NO_GPU_SECS):
            self.sql("DELETE FROM result")
            self.three_without_a_gpu()
            self.report(5, 15 * 60, FAILED)
            self.assertFalse(self.limit(no_gpu))

    def connections(self, state=""):
        return self.client("SELECT COUNT(*) FROM information_schema.processlist "
                           f"WHERE db='{self.DATABASE}' {state}")[0][0]

    def wait_for(self, condition, what):
        end = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), end, what)
            time.sleep(0.1)

    def test_an_update_that_outlasts_its_client_is_taken_back(self):
        self.three_without_a_gpu()
        self.sql("CREATE TRIGGER slow AFTER UPDATE ON host_app_version FOR EACH ROW SET @slept=SLEEP(3)")
        client = subprocess.Popen(self.command(self.limit_text(), self.DATABASE),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        self.wait_for(lambda: self.connections("AND state='User sleep'"), "the update never ran")
        client.kill()
        client.wait()
        self.assertTrue(self.connections(), "the server goes on without the client")
        self.wait_for(lambda: not self.connections(), "the server never ended the update")
        self.assertEqual(self.quotas(), [[50000]] * 3)
        # The same slow update is kept when its client waits for it.
        self.assertTrue(self.limit())


if __name__ == "__main__":
    unittest.main()
