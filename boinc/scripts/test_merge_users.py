"""merge_users.py against a real, disposable MySQL database.

USNM_MERGE_MYSQL_PORT opts into a localhost server (root, no password), as the CI MySQL
service provides. No production database is contacted. The tables are the stock BOINC
columns and unique keys the tool reads and writes.
"""
import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_users

PORT = os.environ.get("USNM_MERGE_MYSQL_PORT")
SCHEMA = """
CREATE TABLE user (id int NOT NULL PRIMARY KEY, name varchar(254) NOT NULL, teamid int NOT NULL DEFAULT 0,
  seti_id int NOT NULL DEFAULT 0, total_credit double NOT NULL DEFAULT 0, expavg_credit double NOT NULL DEFAULT 0,
  expavg_time double NOT NULL DEFAULT 0, posts smallint NOT NULL DEFAULT 0) ENGINE=InnoDB;
CREATE TABLE host (id int NOT NULL PRIMARY KEY, userid int NOT NULL, domain_name varchar(254) NOT NULL DEFAULT '',
  rpc_time double NOT NULL DEFAULT 0) ENGINE=InnoDB;
CREATE TABLE result (id int NOT NULL PRIMARY KEY, userid int NOT NULL, server_state int NOT NULL) ENGINE=InnoDB;
CREATE TABLE batch (id int NOT NULL PRIMARY KEY, user_id int NOT NULL) ENGINE=InnoDB;
CREATE TABLE credited_job (userid int NOT NULL, workunitid bigint NOT NULL,
  UNIQUE KEY credited_job_user_wu (userid, workunitid)) ENGINE=InnoDB;
CREATE TABLE team (id int NOT NULL PRIMARY KEY, userid int NOT NULL) ENGINE=InnoDB;
CREATE TABLE thread (id int NOT NULL PRIMARY KEY, owner int NOT NULL) ENGINE=InnoDB;
CREATE TABLE post (id int NOT NULL PRIMARY KEY, user int NOT NULL) ENGINE=InnoDB;
CREATE TABLE post_ratings (post int NOT NULL, user int NOT NULL, rating tinyint NOT NULL,
  PRIMARY KEY (post, user)) ENGINE=InnoDB;
CREATE TABLE subscriptions (userid int NOT NULL, threadid int NOT NULL,
  UNIQUE KEY sub_unique (userid, threadid)) ENGINE=InnoDB;
CREATE TABLE private_messages (id int NOT NULL PRIMARY KEY, userid int NOT NULL, senderid int NOT NULL) ENGINE=InnoDB;
CREATE TABLE notify (id int NOT NULL PRIMARY KEY, userid int NOT NULL, type int NOT NULL, opaque int NOT NULL,
  UNIQUE KEY notify_un (userid, type, opaque)) ENGINE=InnoDB;
CREATE TABLE assignment (id int NOT NULL PRIMARY KEY, target_id int NOT NULL, target_type int NOT NULL) ENGINE=InnoDB;
CREATE TABLE credit_user (userid int NOT NULL, appid int NOT NULL, njobs int NOT NULL, total double NOT NULL,
  expavg double NOT NULL, expavg_time double NOT NULL, credit_type int NOT NULL,
  PRIMARY KEY (userid, appid, credit_type)) ENGINE=InnoDB;
CREATE TABLE profile (userid int NOT NULL PRIMARY KEY) ENGINE=InnoDB;
CREATE TABLE forum_preferences (userid int NOT NULL PRIMARY KEY, posts int NOT NULL DEFAULT 0,
  signature varchar(254) NOT NULL DEFAULT '') ENGINE=InnoDB;
CREATE TABLE team_admin (teamid int NOT NULL, userid int NOT NULL) ENGINE=InnoDB;
"""
DAY = 86400


@unittest.skipUnless(PORT, "set USNM_MERGE_MYSQL_PORT to a disposable MySQL server")
class MergeUsers(unittest.TestCase):
    def setUp(self):
        self.database = "merge_" + uuid.uuid4().hex[:12]
        self.dir = Path(tempfile.mkdtemp())
        self.defaults = self.dir / "my.cnf"
        self.defaults.write_text(f"[client]\nhost=127.0.0.1\nport={PORT}\nuser=root\n")
        self.sql(f"CREATE DATABASE {self.database}", database=None)
        self.sql(SCHEMA)
        self.now = time.time()
        old = self.now - 30 * DAY
        self.sql(f"""
INSERT INTO user VALUES (2, 'keep', 7, 0, 100, 10, {self.now}, 1), (3, 'a\\t0', 7, 0, 50, 8, {self.now - 7 * DAY}, 2),
  (5, 'b', 0, 0, 25, 0, 0, 0), (6, 'c', 9, 0, 0, 0, 0, 3), (8, 'other', 0, 0, 1, 1, {self.now}, 0);
INSERT INTO host VALUES (20, 2, 'h2', {self.now}), (30, 3, 'h3', {old}), (31, 3, 'h3b', {old}),
  (50, 5, 'h5', {old}), (80, 8, 'h8', {self.now});
INSERT INTO result VALUES (1, 3, 5), (2, 5, 5), (3, 6, 5), (4, 8, 4), (5, 2, 4);
INSERT INTO batch VALUES (1, 6);
INSERT INTO credited_job VALUES (2, 100), (3, 100), (5, 100), (3, 101);
INSERT INTO team VALUES (9, 6);
INSERT INTO thread VALUES (1, 3);
INSERT INTO post VALUES (1, 3), (2, 6), (3, 8);
INSERT INTO post_ratings VALUES (1, 2, 1), (1, 3, -1), (2, 5, 1), (3, 8, 1);
INSERT INTO subscriptions VALUES (2, 1), (3, 1), (6, 1), (6, 2);
INSERT INTO private_messages VALUES (1, 3, 8), (2, 8, 5);
INSERT INTO notify VALUES (1, 2, 1, 1), (2, 3, 1, 1), (3, 5, 1, 2);
INSERT INTO assignment VALUES (1, 3, 2), (2, 3, 1), (3, 8, 2);
INSERT INTO credit_user VALUES (2, 1, 10, 100, 10, {self.now}, 0), (3, 1, 4, 40, 8, {self.now - 7 * DAY}, 0),
  (3, 2, 1, 10, 0, 0, 0), (8, 1, 1, 1, 1, {self.now}, 0);
INSERT INTO profile VALUES (3);
INSERT INTO forum_preferences VALUES (2, 1, 'sig2'), (3, 5, 'sig3'), (6, 1, ''), (8, 1, '');
""")
        patcher = mock.patch.object(merge_users, "tls_args", lambda args: [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.sql(f"DROP DATABASE {self.database}", database=None)

    def sql(self, statements, database=""):
        argv = ["mysql", f"--defaults-extra-file={self.defaults}", "--batch", "--skip-column-names"]
        if database is not None:
            argv.append(f"--database={database or self.database}")
        done = subprocess.run(argv, input=statements, text=True, capture_output=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def run_tool(self, *extra, defaults=None):
        argv = ["--into", "2", "--from", "3", "--from", "5", "--from", "6",
                "--mysql-defaults-file", str(defaults or self.defaults), "--database", self.database, *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = merge_users.main(argv)
        return code, json.loads(out.getvalue() or err.getvalue().splitlines()[0])

    def snapshot(self):
        return self.sql("SELECT 'u', id, total_credit, posts FROM user; SELECT 'h', id, userid FROM host; "
                        "SELECT 'r', id, userid FROM result; SELECT 's', userid, threadid FROM subscriptions; "
                        "SELECT 'c', userid, appid, total FROM credit_user")

    def test_dry_run_reports_and_changes_nothing(self):
        before = self.snapshot()
        code, report = self.run_tool()
        self.assertEqual(code, 0, report)
        self.assertFalse(report["apply"])
        self.assertEqual(report["move"]["host.userid"], 3)
        self.assertEqual(report["move"]["result.userid"], 3)
        self.assertEqual(report["move"]["subscriptions.userid"], 3)
        self.assertEqual(report["move"]["private_messages.senderid"], 1)
        self.assertEqual(report["move"]["assignment.target_id"], 1)
        self.assertEqual(report["move"]["post_ratings.user"], 2)
        self.assertEqual(report["users"]["3"]["name"], "a\t0")
        self.assertEqual(report["leave_with_old_account"]["profile.userid"], 1)
        self.assertEqual(report["credit_after"]["total_credit"], 175)
        self.assertTrue(any("team 9" in w for w in report["warnings"]))
        self.assertEqual(self.snapshot(), before)

    def test_apply_moves_everything_and_writes_receipt(self):
        receipt = self.dir / "receipt.json"
        code, report = self.run_tool("--apply", "--confirm-project-stopped", "--receipt", str(receipt))
        self.assertEqual(code, 0, report)
        self.assertTrue(report["committed"])
        q = lambda s: self.sql(s).split()
        self.assertEqual(q("SELECT id FROM host WHERE userid = 2 ORDER BY id"), ["20", "30", "31", "50"])
        self.assertEqual(q("SELECT id FROM result WHERE userid = 2 ORDER BY id"), ["1", "2", "3", "5"])
        self.assertEqual(q("SELECT userid FROM result WHERE id = 4"), ["8"])
        self.assertEqual(q("SELECT userid, workunitid FROM credited_job ORDER BY 2"), ["2", "100", "2", "101"])
        self.assertEqual(q("SELECT userid, threadid FROM subscriptions ORDER BY 2"), ["2", "1", "2", "2"])
        self.assertEqual(q("SELECT userid, senderid FROM private_messages ORDER BY id"), ["2", "8", "8", "2"])
        self.assertEqual(q("SELECT userid, opaque FROM notify ORDER BY id"), ["2", "1", "2", "2"])
        self.assertEqual(q("SELECT target_id FROM assignment ORDER BY id"), ["2", "3", "8"])
        self.assertEqual(q("SELECT userid FROM team"), ["2"])
        self.assertEqual(q("SELECT owner FROM thread"), ["2"])
        self.assertEqual(q("SELECT user FROM post ORDER BY id"), ["2", "2", "8"])
        self.assertEqual(q("SELECT userid FROM profile"), ["3"])
        # recounted from post rows, as forum_repair.php does; other preferences are untouched
        self.assertEqual(q("SELECT userid, posts, signature FROM forum_preferences ORDER BY userid"),
                         ["2", "2", "sig2", "3", "0", "sig3", "6", "0", "8", "1"])
        # user 2's own rating of post 1 wins; user 3's is a duplicate and is deleted
        self.assertEqual(q("SELECT post, user, rating FROM post_ratings ORDER BY post"),
                         ["1", "2", "1", "2", "2", "1", "3", "8", "1"])
        total, expavg, posts = map(float, q("SELECT total_credit, expavg_credit, posts FROM user WHERE id = 2"))
        self.assertEqual((total, posts), (175, 6))
        self.assertAlmostEqual(expavg, 10 + 4, delta=0.01)  # user 3's 8 is one half-life old
        self.assertEqual(q("SELECT SUM(total_credit) + SUM(posts) FROM user WHERE id IN (3, 5, 6)"), ["0"])
        rows = q("SELECT appid, njobs, total, ROUND(expavg) FROM credit_user WHERE userid = 2 ORDER BY appid")
        self.assertEqual(rows, ["1", "14", "140", "14", "2", "1", "10", "0"])
        self.assertEqual(q("SELECT COUNT(*) FROM credit_user WHERE userid IN (3, 5, 6)"), ["0"])
        self.assertEqual(q("SELECT total_credit FROM user WHERE id = 8"), ["1"])
        saved = json.loads(receipt.read_text())
        self.assertTrue(saved["committed"])
        self.assertEqual(oct(receipt.stat().st_mode & 0o777), "0o600")
        self.assertEqual({r["id"] for r in saved["moved_rows"]["host.userid"]}, {"30", "31", "50"})
        self.assertEqual(saved["users"]["3"]["total_credit"], "50")
        self.assertEqual(saved["users"]["3"]["name"], "a\t0")
        self.assertEqual(saved["duplicates_deleted"]["post_ratings.user"],
                         [{"post": "1", "user": "3", "rating": "-1"}])
        self.assertEqual(saved["duplicates_deleted"]["notify.userid"],
                         [{"id": "2", "userid": "3", "type": "1", "opaque": "1"}])
        self.assertEqual(saved["into_rows_before"]["subscriptions.userid"], [{"userid": "2", "threadid": "1"}])
        self.assertFalse(receipt.with_name("receipt.json.new").exists())
        self.assertIn({"userid": "3", "posts": "5"}, saved["forum_posts_before"])

    def test_apply_needs_the_project_stopped(self):
        self.assert_refused("--confirm-project-stopped", "--apply", "--receipt", str(self.dir / "r.json"))

    def test_refuses_while_another_connection_is_open(self):
        holder = subprocess.Popen(["mysql", f"--defaults-extra-file={self.defaults}", f"--database={self.database}",
                                   "-e", "SELECT SLEEP(30)"], stdout=subprocess.DEVNULL)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        deadline = time.time() + 10
        while "SLEEP" not in self.sql("SHOW PROCESSLIST") and time.time() < deadline:
            time.sleep(0.1)
        self.assert_refused("other connection", "--apply", "--confirm-project-stopped",
                            "--receipt", str(self.dir / "r.json"))

    def test_refuses_a_leftover_staging_file(self):
        (self.dir / "r.json.new").write_text("")
        self.assert_refused(".new", "--apply", "--confirm-project-stopped", "--receipt", str(self.dir / "r.json"))

    def assert_refused(self, fragment, *extra):
        before = self.snapshot()
        code, report = self.run_tool(*extra)
        self.assertEqual(code, 2, report)
        self.assertIn(fragment, report["refused"])
        self.assertEqual(self.snapshot(), before)

    def test_refuses_a_computer_still_attached_with_an_old_key(self):
        self.sql(f"UPDATE host SET rpc_time = {self.now - 3600} WHERE id = 50")
        self.assert_refused("host 50", "--apply", "--confirm-project-stopped", "--receipt", str(self.dir / "r.json"))

    def test_refuses_results_in_progress(self):
        self.sql("UPDATE result SET server_state = 4 WHERE id = 2")
        self.assert_refused("in progress", "--apply", "--confirm-project-stopped", "--receipt", str(self.dir / "r.json"))

    def test_refuses_the_assignment_only_account(self):
        self.sql("UPDATE user SET seti_id = 1 WHERE id = 5")
        self.assert_refused("assignment-only")

    def test_refuses_an_unknown_table_referring_to_a_source(self):
        self.sql("CREATE TABLE usnm_custom (userid int NOT NULL); INSERT INTO usnm_custom VALUES (6)")
        self.assert_refused("usnm_custom.userid", "--apply", "--confirm-project-stopped", "--receipt", str(self.dir / "r.json"))

    def test_refuses_an_unknown_tinyint_user_column(self):
        self.sql("CREATE TABLE usnm_tiny (userid TINYINT UNSIGNED NOT NULL); INSERT INTO usnm_tiny VALUES (6)")
        self.assert_refused("usnm_tiny.userid", "--apply", "--confirm-project-stopped",
                            "--receipt", str(self.dir / "r.json"))

    def restricted_account(self):
        """An account like the project's admin: every privilege on the BOINC database only."""
        # No password: the server is a disposable localhost test database, like root here.
        name = "m" + uuid.uuid4().hex[:10]
        self.sql(f"CREATE USER '{name}'@'%'; "
                 f"GRANT ALL PRIVILEGES ON {self.database}.* TO '{name}'@'%'", database=None)
        self.addCleanup(self.sql, f"DROP USER '{name}'@'%'", None)
        defaults = self.dir / f"{name}.cnf"
        defaults.write_text(f"[client]\nhost=127.0.0.1\nport={PORT}\nuser={name}\n")
        return defaults

    def test_refuses_an_account_that_cannot_see_other_connections(self):
        restricted = self.restricted_account()
        before = self.snapshot()
        code, report = self.run_tool("--apply", "--confirm-project-stopped", "--receipt", str(self.dir / "r.json"),
                                     defaults=restricted)
        self.assertEqual(code, 2, report)
        self.assertIn("PROCESS", report["refused"])
        self.assertEqual(self.snapshot(), before)
        code, report = self.run_tool(defaults=restricted)
        self.assertEqual(code, 0, report)
        self.assertTrue(any("PROCESS" in w for w in report["warnings"]))

    def test_sees_a_daemon_connected_as_another_account(self):
        restricted = self.restricted_account()
        holder = subprocess.Popen(["mysql", f"--defaults-extra-file={restricted}", f"--database={self.database}",
                                   "-e", "SELECT SLEEP(30)"], stdout=subprocess.DEVNULL)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        deadline = time.time() + 10
        while "SLEEP" not in self.sql("SHOW PROCESSLIST") and time.time() < deadline:
            time.sleep(0.1)
        self.assert_refused("other connection", "--apply", "--confirm-project-stopped",
                            "--receipt", str(self.dir / "r.json"))

    def test_apply_needs_a_receipt(self):
        self.assert_refused("--receipt", "--apply")

    def test_failed_statement_rolls_everything_back(self):
        receipt = self.dir / "r.json"
        real = merge_users.MysqlSession.write
        calls = []

        def failing(session, sql):
            calls.append(sql)
            if sql.startswith("UPDATE user SET total_credit"):
                return real(session, "UPDATE no_such_table SET x = 1")
            return real(session, sql)

        before = self.snapshot()
        with mock.patch.object(merge_users.MysqlSession, "write", failing):
            code, report = self.run_tool("--apply", "--confirm-project-stopped", "--receipt", str(receipt))
        self.assertEqual(code, 2, report)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(receipt.exists())


class Unescape(unittest.TestCase):
    def test_batch_escapes(self):
        self.assertEqual(merge_users.unescape("a\\tb\\\\c\\n"), "a\tb\\c\n")
        with self.assertRaises(merge_users.Refused):
            merge_users.unescape("a\\x")


class Decay(unittest.TestCase):
    def test_one_half_life_halves(self):
        self.assertAlmostEqual(merge_users.decayed(8, 1000, 1000 + 7 * DAY), 4)
        self.assertEqual(merge_users.decayed(5, 0, 1e9), 5)
        self.assertTrue(math.isclose(merge_users.decayed(5, 2000, 1000), 5))


if __name__ == "__main__":
    unittest.main()
