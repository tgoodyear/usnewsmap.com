"""usnm_stats_consent.inc against a real, disposable MySQL database.

Production runs MySQL and the full image test runs MariaDB, whose rules on reading an
INSERT's target table differ. USNM_STATS_MYSQL_PORT opts into a localhost server (root, no
password), as the CI MySQL service provides. No production database is contacted.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HTML = Path(__file__).resolve().parents[1] / "project/html"
PORT = os.environ.get("USNM_STATS_MYSQL_PORT")
# The three stock classes the file uses, over mysqli with failures returned as in BoincDb.
STUB = """<?php
mysqli_report(MYSQLI_REPORT_OFF);
class BoincDb {
    static $me;
    static function get() { return self::$me; }
    function __construct($port, $name) { $this->name = $name; $this->c = new mysqli("127.0.0.1", "root", "", "", $port); }
    public $name; public $c;
    function do_query($q) {
        $r = $this->c->query(str_replace("DBNAME", $this->name, $q));
        if (!$r) fwrite(STDERR, $this->c->error."\\n");
        return $r ?: null;
    }
}
class BoincConsentType {
    static function lookup($w) { return BoincDb::get()->do_query("SELECT * FROM DBNAME.consent_type WHERE $w")->fetch_object(); }
    static function update($c) { return BoincDb::get()->do_query("UPDATE DBNAME.consent_type SET $c"); }
}
function get_logged_in_user($must) { return $GLOBALS["viewer"]; }
function error_page($text) { throw new Exception($text); }
"""
RUN = """
require $argv[1];
$db = BoincDb::$me = new BoincDb((int)$argv[2], $argv[3]);
$rows = fn() => $db->do_query("SELECT userid, consent_type_id, consent_time, consent_flag, source FROM DBNAME.consent ORDER BY id")->fetch_all();
$enabled = fn() => $db->do_query("SELECT shortname FROM DBNAME.consent_type WHERE enabled=1 ORDER BY id")->fetch_all();
$out = [];
$GLOBALS["viewer"] = (object)["id"=>1];
usnm_stats_consent_page(); $out["page_before"] = $rows();
$out["ok"] = [usnm_stats_consent_defaults(), usnm_stats_consent_defaults()];
$out["seeded"] = $rows(); $out["enabled"] = $enabled();
$db->do_query("INSERT INTO DBNAME.user VALUES (4, 1000, 'd'), (5, 1000, 'e')");
$GLOBALS["viewer"] = null; usnm_stats_consent_page();
$GLOBALS["viewer"] = (object)["id"=>4]; usnm_stats_consent_page(); usnm_stats_consent_page();
$out["page_after"] = $rows();
$db->do_query("DROP TABLE DBNAME.consent");
try { usnm_stats_consent_page(); $out["stopped"] = false; } catch (Exception $e) { $out["stopped"] = true; }
echo json_encode($out);
"""


@unittest.skipUnless(PORT, "needs USNM_STATS_MYSQL_PORT, PHP with mysqli, and the mysql client")
class StatsConsent(unittest.TestCase):
    def sql(self, statements):
        subprocess.run(["mysql", "--no-defaults", "-h127.0.0.1", f"-P{PORT}", "-uroot"],
                       input=statements, text=True, check=True)

    def test_defaults_on_mysql(self):
        name = f"stats_consent_{os.getpid()}"
        self.addCleanup(self.sql, f"DROP DATABASE IF EXISTS {name}")
        self.sql(f"""CREATE DATABASE {name}; USE {name};
            CREATE TABLE user (id int PRIMARY KEY, create_time int NOT NULL, authenticator varchar(254));
            CREATE TABLE consent_type (id int PRIMARY KEY, shortname varchar(255), enabled int NOT NULL);
            CREATE TABLE consent (id int AUTO_INCREMENT PRIMARY KEY, userid int NOT NULL, consent_type_id int NOT NULL,
              consent_time int NOT NULL, consent_flag tinyint NOT NULL, consent_not_required tinyint NOT NULL,
              source varchar(255) NOT NULL);
            INSERT INTO consent_type VALUES (1, 'ENROLL', 0), (2, 'STATSEXPORT', 0);
            INSERT INTO user VALUES (1, 1000, 'a'), (2, 1000, 'b'), (3, 1000, 'deleted_x');
            INSERT INTO consent VALUES (1, 2, 2, 2000, 0, 0, 'Webform'), (2, 1, 1, 2000, 1, 0, 'Webform');""")
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "inc").mkdir()
            (folder / "project").mkdir()
            (folder / "inc/boinc_db.inc").write_text(STUB)
            (folder / "inc/util.inc").write_text("<?php\n")
            target = folder / "project/usnm_stats_consent.inc"
            shutil.copyfile(HTML / "project/usnm_stats_consent.inc", target)
            done = subprocess.run(["php", "-r", RUN, str(target), PORT, name], text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        out = json.loads(done.stdout)
        kept = [["2", "2", "2000", "0", "Webform"], ["1", "1", "2000", "1", "Webform"]]
        first = ["1", "2", "999", "1", "default"]
        self.assertEqual(out["page_before"], kept)
        self.assertEqual(out["ok"], [True, True], done.stderr)
        self.assertEqual(out["seeded"], [*kept, first])
        self.assertEqual(out["enabled"], [["STATSEXPORT"]])
        self.assertEqual(out["page_after"], [*kept, first, ["4", "2", "999", "1", "default"]])
        self.assertTrue(out["stopped"])


if __name__ == "__main__":
    unittest.main()
