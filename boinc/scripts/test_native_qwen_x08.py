"""native-qwen-cohort.php --plan-class x08 and x08-cpu: Xiaomi-OCR-0 range admission scoped by root (#1867, #1776)."""
import contextlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "boinc/scripts/native-qwen-cohort.php"
CLASSES = ("apple_gpu_x08", "nvidia_vulkan_x08", "intel_vulkan_x08", "amd_vulkan_x08")

DB = """<?php
$GLOBALS['wus'] = json_decode(file_get_contents(__DIR__.'/../../workunits.json'));
class BoincApp {static function lookup($w){return (object)['id'=>6];}}
class BoincDb {
 static function get(){return new self();}
 function do_query($sql){
  // The report of unsent work, read in a process of its own.
  if (str_starts_with($sql, 'SELECT /*+ MAX_EXECUTION_TIME')) {
   $set = json_decode(@file_get_contents(__DIR__.'/../../unsent.json') ?: 'null', true);
   if ($set === null) exit(1); // as BOINC's own code can end PHP when the database is down
   if (str_contains($sql, 'r.id>')) {
    // The second look, under the locks: what it finds, and whether the policy lock was held.
    $policy = fopen(__DIR__.'/../../.native-qwen-cohort.lock', 'c');
    file_put_contents(__DIR__.'/../../second.json', json_encode(
     [(bool)strpos($sql, 'r.id>1000 '), !flock($policy, LOCK_EX | LOCK_NB)]));
    if (($set['later'] ?? null) === 'slow') sleep(60);
    $set['units'] = $set['later'] ?? [];
   } elseif (str_contains($sql, 'app_version av') && isset($set['later_versions'])) {
    // The first look reads the versions once; every look after it finds these.
    if (file_exists(__DIR__.'/../../looked')) $set['versions'] = $set['later_versions'];
    touch(__DIR__.'/../../looked');
   } elseif (str_contains($sql, 'app_version av')) {
    file_put_contents(__DIR__.'/../../versions.sql', $sql);
   } elseif (str_contains($sql, 'w.id,w.batch')) {
    $policy = fopen(__DIR__.'/../../.native-qwen-cohort.lock', 'c');
    file_put_contents(__DIR__.'/../../first.json', json_encode(!flock($policy, LOCK_EX | LOCK_NB)));
   }
   $rows = str_contains($sql, 'MAX(id)') ? [['last' => '1000']]
    : $set[str_contains($sql, 'app_version av') ? 'versions' : 'units'];
   return new class($rows) {
    function __construct(private $rows) {}
    function fetch_assoc() { return array_shift($this->rows); }
   };
  }
  file_put_contents(__DIR__.'/../../queries.jsonl',json_encode($sql)."\n",FILE_APPEND);return true;}
}
class BoincWorkunit {
 static function enum($where) {
  $out = [];
  if (preg_match("/name IN \\\\(([^)]*)\\\\)/", $where, $m)) {
   $names = array_map(fn($n) => trim($n, "'"), explode(',', $m[1]));
   foreach ($GLOBALS['wus'] as $w) if (in_array($w->name, $names, true)) $out[] = $w;
   return $out;
  }
  preg_match('/batch=(\\d+) AND id>=(\\d+) AND id<=(\\d+)/', $where, $m);
  foreach ($GLOBALS['wus'] as $w)
   if ($w->batch == $m[1] && $w->id >= $m[2] && $w->id <= $m[3]) $out[] = $w;
  return $out;
 }
}
"""


@unittest.skipUnless(shutil.which("php"), "PHP unavailable")
class X08AdmissionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.share = Path(tmp.name)
        self.project = self.share / "usnmocr"
        (self.project / "html/inc").mkdir(parents=True)
        (self.project / "config.xml").write_text("<boinc><config/></boinc>")
        (self.project / "html/inc/boinc_db.inc").write_text(DB)
        self.policy = self.project / "plan_class_spec.xml"
        self.policy.write_bytes((ROOT / "boinc/project/plan_class_spec.xml").read_bytes())
        self.wus = []
        self.unsent([])
        self.recheck_limit(60)  # a busy runner can't reach it

    def recheck_limit(self, seconds):
        limit, text = "const STRANDED_RECHECK_SECONDS = 2;", HELPER.read_text()
        self.assertEqual(text.count(limit), 1)
        self.helper = self.share / "helper.php"
        self.helper.write_text(text.replace(limit, limit.replace("2", str(seconds))))

    def unsent(self, units, versions=None, minimum=0, later=()):
        """The unsent work the helper reads: (workunit id, batch, pinned version number) each.
        `later` is what its second look, under the locks, finds."""
        as_rows = lambda found: [{"id": str(wu), "batch": str(batch), "app_version_num": str(pin), "unsent": "2"}
                                 for wu, batch, pin in found]
        rows = [{"version_num": str(number), "plan_class": name, "platformid": "1", "min_version": str(minimum)}
                for name, number in versions or [(name, 120) for name in (*CLASSES, "mt_x08")]]
        (self.project / "unsent.json").write_text(json.dumps({
            "versions": rows, "units": as_rows(units), "later": later if later == "slow" else as_rows(later)}))

    def unit(self, root, number, wu_id, batch=108, model="xiaomi-ocr-0-q8", version=5):
        job_id = f"{number:064x}"
        unit = self.share / "qwen" / root / "units" / f"bundle-{number:05d}-x"
        unit.mkdir(parents=True)
        (unit / "qwen.json").write_text(json.dumps({"id": job_id, "model": model, "prompt_version": version}))
        (unit / "submitted").write_text("usnm_qwen_" + job_id)
        self.wus.append({"id": wu_id, "name": "usnm_qwen_" + job_id, "batch": batch, "min_quorum": 2,
                         "target_nresults": 2, "rsc_disk_bound": 12884901888})

    def run_helper(self, *args, group="x08"):
        (self.project / "workunits.json").write_text(json.dumps(self.wus))
        return subprocess.run(["php", str(self.helper), "--project", str(self.project), "--plan-class", group,
                               *args], capture_output=True, text=True)

    def windows(self, classes=CLASSES):
        root = ET.fromstring(self.policy.read_bytes())
        return {name: (root.find(f"plan_class[name='{name}']").findtext("min_wu_id"),
                       root.find(f"plan_class[name='{name}']").findtext("max_wu_id")) for name in classes}

    def test_benchmark_roots_open_together_over_their_own_range(self):
        for n, wu in ((1, 500), (2, 503)):
            self.unit("bench-968-x08-en-op", n, wu)
        self.unit("bench-968-x08-fr-52", 3, 507)
        # Another app's workunit (batch 0) inside the range is no batch-108 work, so it is fine.
        self.wus.append({"id": 504, "name": "usnm_quality_x", "batch": 0})
        before = self.policy.read_bytes()
        proc = self.run_helper("--root", "bench-968-x08-en-op", "--root", "bench-968-x08-fr-52")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proof = json.loads(proc.stdout)
        self.assertEqual((proof["workunit_id"], proof["last_workunit_id"], proof["workunits"], proof["apply"]),
                         (500, 507, 3, False))
        self.assertEqual(self.policy.read_bytes(), before)
        proc = self.run_helper("--root", "bench-968-x08-en-op", "--root", "bench-968-x08-fr-52", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.windows().values()), {("500", "507")})
        # Every other class is untouched.
        root, old = ET.fromstring(self.policy.read_bytes()), ET.fromstring(before)
        for node in old.findall("plan_class"):
            name = node.findtext("name")
            if name not in CLASSES:
                self.assertEqual(ET.tostring(root.find(f"plan_class[name='{name}']")), ET.tostring(node), name)
        proc = self.run_helper("--stop", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.windows().values()), {("2", "1")})

    def test_the_cpu_class_opens_alone_over_batch_110_roots(self):
        cpu = ("mt_x08",)
        self.unit("cpu-pilot-x08", 1, 800, batch=110)
        self.unit("cpu-pilot-x08", 2, 804, batch=110)
        self.unit("rulecheck-v1a0-x08", 3, 802)  # GPU work between them is another batch
        proc = self.run_helper("--root", "cpu-pilot-x08", "--apply", group="x08-cpu")
        self.assertIn("needs --study", proc.stderr)
        proc = self.run_helper("--root", "cpu-pilot-x08", "--study", "--apply", group="x08-cpu")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.windows(cpu), {"mt_x08": ("800", "804")})
        self.assertEqual(set(self.windows().values()), {("2", "1")})
        # The GPU window opens and closes without touching the CPU's.
        proc = self.run_helper("--root", "rulecheck-v1a0-x08", "--study", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((set(self.windows().values()), self.windows(cpu)["mt_x08"]),
                         ({("802", "802")}, ("800", "804")))
        self.assertEqual(self.run_helper("--stop", "--apply").returncode, 0)
        self.assertEqual(self.windows(cpu), {"mt_x08": ("800", "804")})
        proc = self.run_helper("--stop", "--apply", group="x08-cpu")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.windows(cpu), {"mt_x08": ("2", "1")})

    def test_neither_group_opens_the_others_units(self):
        self.unit("cpu-pilot-x08", 1, 800, batch=110)
        self.unit("gpu-pilot-x08", 2, 801)
        before = self.policy.read_bytes()
        for root, group in (("cpu-pilot-x08", "x08"), ("gpu-pilot-x08", "x08-cpu")):
            proc = self.run_helper("--root", root, "--study", "--apply", group=group)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Xiaomi-OCR-0 unit of the named roots", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)

    def test_production_roots_stay_closed_without_the_switch(self):
        self.unit("x08-fre-wf1415", 1, 600)
        before = self.policy.read_bytes()
        proc = self.run_helper("--root", "x08-fre-wf1415", "--apply")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("needs --production", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)
        proc = self.run_helper("--root", "x08-fre-wf1415", "--production", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.windows().values()), {("600", "600")})

    def test_study_roots_need_their_own_switch(self):
        self.unit("rulecheck-v1a0-x08", 1, 700)
        before = self.policy.read_bytes()
        for extra in ((), ("--production",)):
            proc = self.run_helper("--root", "rulecheck-v1a0-x08", *extra, "--apply")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("needs --study", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)
        proc = self.run_helper("--root", "rulecheck-v1a0-x08", "--study", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.windows().values()), {("700", "700")})
        # The switch opens no production root.
        self.unit("x08-eng-x08", 2, 701)
        proc = self.run_helper("--root", "x08-eng-x08", "--study", "--apply")
        self.assertIn("needs --production", proc.stderr)

    def test_a_foreign_batch_108_unit_inside_the_range_refuses_it(self):
        self.unit("bench-968-x08-en-op", 1, 500)
        self.unit("bench-968-x08-en-op", 2, 510)
        self.unit("x08-eng-pilot", 3, 505)  # a production unit between them, not named
        before = self.policy.read_bytes()
        proc = self.run_helper("--root", "bench-968-x08-en-op", "--apply")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("lies inside the range and is not from a named root", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)

    def test_only_xiaomi_roots_and_jobs_are_admitted(self):
        self.unit("qwen-bundle-v3-20261113", 1, 500)
        proc = self.run_helper("--root", "qwen-bundle-v3-20261113", "--apply")
        self.assertIn("is not a Xiaomi-OCR-0 benchmark", proc.stderr)
        self.unit("bench-968-x08-sv-52", 2, 501, model="qwen3-vl-8b-q4km", version=3)
        proc = self.run_helper("--root", "bench-968-x08-sv-52", "--apply")
        self.assertIn("is not a Xiaomi-OCR-0 request-version-5 job", proc.stderr)
        for extra in (("--workunit", "500"), ("--general",)):
            proc = self.run_helper("--root", "bench-968-x08-sv-52", *extra)
            self.assertNotEqual(proc.returncode, 0)
        proc = subprocess.run(["php", str(HELPER), "--project", str(self.project), "--plan-class", "nvidia_vulkan_8b",
                               "--general", "--root", "bench-968-x08-sv-52"], capture_output=True, text=True)
        self.assertIn("--root, --production and --study are for --plan-class x08 and x08-cpu only", proc.stderr)
        self.assertEqual(set(self.windows().values()), {("2", "1")})

    def test_the_apply_holds_database_read_locks_and_roots_come_from_the_live_project(self):
        self.unit("bench-968-x08-en-op", 1, 500)
        # A private database context (credentials elsewhere) still finds the live project's roots.
        private = self.share / "private"
        (private / "html/inc").mkdir(parents=True)
        (private / "config.xml").write_text("<boinc><config/></boinc>")
        (private / "html/inc/boinc_db.inc").write_text(DB.replace("/../../workunits.json", "/../../../usnmocr/workunits.json")
                                                       .replace("/../../queries.jsonl", "/../../../usnmocr/queries.jsonl")
                                                       .replace("/../../unsent.json", "/../../../usnmocr/unsent.json"))
        proc = self.run_helper("--db-project", str(private), "--root", "bench-968-x08-en-op", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        queries = [json.loads(line) for line in (self.project / "queries.jsonl").read_text().splitlines()]
        self.assertTrue(queries[1].startswith("LOCK TABLES"), queries)
        self.assertEqual(queries[-1], "UNLOCK TABLES")

    def test_a_submitted_marker_must_name_its_job(self):
        self.unit("bench-968-x08-en-op", 1, 500)
        marker = next((self.share / "qwen/bench-968-x08-en-op/units").glob("*/submitted"))
        marker.write_text("usnm_qwen_" + "f" * 64)
        proc = self.run_helper("--root", "bench-968-x08-en-op", "--apply")
        self.assertIn("does not name usnm_qwen_", proc.stderr)

    def test_a_unit_without_its_workunit_refuses_the_range(self):
        self.unit("bench-968-x08-en-op", 1, 500)
        self.unit("bench-968-x08-en-op", 2, 501)
        self.wus.pop()
        proc = self.run_helper("--root", "bench-968-x08-en-op", "--apply")
        self.assertIn("has no workunit", proc.stderr)

    def set_windows(self, low, high, names=CLASSES):
        text = self.policy.read_text()
        for name in names:
            head, tail = text.split(f"<name>{name}</name>", 1)
            tail = re.sub(r"<min_wu_id>\d+</min_wu_id>", f"<min_wu_id>{low}</min_wu_id>", tail, count=1)
            tail = re.sub(r"<max_wu_id>\d+</max_wu_id>", f"<max_wu_id>{high}</max_wu_id>", tail, count=1)
            text = head + f"<name>{name}</name>" + tail
        self.policy.write_text(text)
        self.assertEqual(set(self.windows(names).values()), {(str(low), str(high))})

    def test_a_window_moved_past_unsent_work_is_refused_without_the_switch(self):
        # What left seven workunits of one root below the next root's window.
        self.set_windows(500, 510)
        self.unit("x08-eng-two", 1, 600)
        self.unsent([(505, 108, 0), (507, 108, 0), (600, 108, 0), (700, 110, 0), (701, 8, 0)])
        before = self.policy.read_bytes()
        report = {"status": "ok", "workunits": 2, "results": 4, "ids": [505, 507]}
        args = ("--root", "x08-eng-two", "--production")
        proc = self.run_helper(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["stranded_unsent_workunits"], report)
        proc = self.run_helper(*args, "--apply")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("2 unsent workunits (505, 507)", proc.stderr)
        self.assertIn("--accept-stranded", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertFalse((self.project / "ops-issue-559").exists())
        proc = self.run_helper(*args, "--accept-stranded", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(Path(json.loads(proc.stdout)["journal"]).read_text())["stranded_unsent_workunits"],
                         report)
        self.assertEqual(set(self.windows().values()), {("600", "600")})

    def test_a_retry_made_after_the_first_read_is_refused_under_the_locks(self):
        self.set_windows(500, 510)
        self.unit("x08-eng-two", 1, 600)
        before = self.policy.read_bytes()
        args = ("--root", "x08-eng-two", "--production")
        seen = lambda name: json.loads((self.project / name).read_text())
        # Nothing is stranded at the first read; then a retry of an older unit is made.
        self.unsent([(600, 108, 0)], later=[(505, 108, 0)])
        self.assertEqual(self.run_helper(*args).returncode, 0)
        self.assertFalse((self.project / "second.json").exists())  # a preview doesn't look twice
        proc = self.run_helper(*args, "--apply")
        self.assertIn("1 unsent workunits (505)", proc.stderr)
        # The long read holds no policy lock; the short one asks only for newer results, under it.
        self.assertEqual((seen("first.json"), seen("second.json")), (False, [True, True]))
        queries = [json.loads(line) for line in (self.project / "queries.jsonl").read_text().splitlines()]
        self.assertEqual(queries[-1], "UNLOCK TABLES")
        # A second look that doesn't answer in time refuses too, and soon.
        self.unsent([(600, 108, 0)], later="slow")
        self.recheck_limit(1)
        self.assertIn("Cannot read the unsent work", self.run_helper(*args, "--apply").stderr)
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertFalse((self.project / "ops-issue-559").exists())
        proc = self.run_helper(*args, "--accept-stranded", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.windows().values()), {("600", "600")})

    def test_a_version_withdrawn_after_the_first_read_is_seen_under_the_locks(self):
        self.set_windows(500, 510)
        self.unit("x08-eng-two", 1, 600)
        before = self.policy.read_bytes()
        # Only a version without a class still takes 505 once the window moves; then it is withdrawn.
        windowed = [(name, 120) for name in CLASSES]
        self.unsent([(505, 108, 0)], versions=[*windowed, ("", 120)])
        found = json.loads((self.project / "unsent.json").read_text())
        found["later_versions"] = [row for row in found["versions"] if row["plan_class"]]
        (self.project / "unsent.json").write_text(json.dumps(found))
        proc = self.run_helper("--root", "x08-eng-two", "--production", "--apply")
        self.assertIn("1 unsent workunits (505)", proc.stderr)
        self.assertEqual(self.policy.read_bytes(), before)

    def test_work_submitted_while_closed_is_reported_when_another_root_opens(self):
        self.unit("x08-eng-two", 1, 600)
        args = ("--root", "x08-eng-two", "--production", "--apply")
        self.unsent([(505, 108, 0), (601, 108, 0), (600, 108, 0)])
        self.assertIn("2 unsent workunits (505, 601)", self.run_helper(*args).stderr)
        # A pin that no loaded version has is a different fault, not this change's.
        self.unsent([(505, 108, 119), (600, 108, 0)])
        self.assertEqual(self.run_helper(*args).returncode, 0)

    def test_work_another_open_class_or_loaded_version_takes_is_not_stranded(self):
        self.set_windows(500, 510)
        self.unit("x08-eng-two", 1, 600)
        args = ("--root", "x08-eng-two", "--production")
        found = lambda: json.loads(self.run_helper(*args).stdout)["stranded_unsent_workunits"]["ids"]
        versions = [("apple_gpu_x08", 119), ("apple_gpu_x08", 120)]
        self.unsent([(505, 108, 119), (506, 108, 120)], versions)
        self.assertEqual(found(), [506])  # without min_version only the newest version is loaded
        self.unsent([(505, 108, 119), (506, 108, 120)], versions, minimum=119)
        self.assertEqual(found(), [505, 506])
        self.unsent([(505, 108, 0)], versions + [("", 7)])
        self.assertEqual(found(), [])

    def test_a_class_without_batch_bounds_takes_only_the_schedulers_own_batch(self):
        table = json.loads((ROOT / "boinc/scripts/batch-rule-cases.json").read_text())
        spec = ("<plan_classes><plan_class><name>{name}</name>{docker}<min_batch>{min_batch}</min_batch>"
                "<max_batch>{max_batch}</max_batch></plan_class></plan_classes>").format
        script = """require $argv[1];
foreach (json_decode(stream_get_contents(STDIN), true) as [$original, $updated, $versions, $units]) {
 $out[] = native_qwen_stranded($original, $updated, [], ["versions" => $versions, "units" => $units])["ids"];
}
echo json_encode($out);"""
        # Under the first spec every batch is taken, so what the case's own doesn't take is stranded.
        units = [{"id": batch + 1, "batch": batch, "app_version_num": 0, "unsent": 1} for batch in table["batches"]]
        sets = []
        for case in table["cases"]:
            fields = case | {"docker": "<docker/>" if case["docker"] else ""}
            sets.append([spec(**fields | {"min_batch": 0, "max_batch": 99999}), spec(**fields), [
                {"version_num": 120, "plan_class": case["name"], "platformid": 1, "min_version": 0}], units])
        proc = subprocess.run(["php", "-r", script, "--", str(HELPER)], input=json.dumps(sets),
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for case, stranded in zip(table["cases"], json.loads(proc.stdout), strict=True):
            with self.subTest(case=case):
                self.assertEqual([b for b in table["batches"] if b + 1 not in stranded], case["takes"])

    def test_versions_of_a_deprecated_app_or_platform_are_not_read(self):
        self.assertEqual(self.run_helper("--stop").returncode, 0)
        query = (self.project / "versions.sql").read_text().replace("DBNAME.", "")
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE app (id INT, name TEXT, deprecated INT, min_version INT);
                CREATE TABLE platform (id INT, deprecated INT);
                CREATE TABLE app_version (appid INT, version_num INT, platformid INT, plan_class TEXT, deprecated INT);
                INSERT INTO app VALUES (6,'usnm_qwen',0,0);
                INSERT INTO platform VALUES (1,0),(2,1);
                INSERT INTO app_version VALUES (6,120,1,'',0),(6,121,1,'',1),(6,122,2,'',0);
            """)
            self.assertEqual([row[0] for row in db.execute(query)], [120])
            db.execute("UPDATE app SET deprecated=1")
            self.assertEqual(db.execute(query).fetchall(), [])

    def test_a_long_list_is_bounded(self):
        self.unit("x08-eng-two", 1, 600)
        self.unsent([(number, 108, 0) for number in range(100, 200)])
        report = json.loads(self.run_helper("--root", "x08-eng-two", "--production").stdout)["stranded_unsent_workunits"]
        self.assertEqual((report["workunits"], report["ids"]), (100, list(range(100, 120))))

    def test_stop_reports_and_is_never_refused(self):
        self.set_windows(500, 510)
        self.unsent([(505, 108, 0)])
        proc = self.run_helper("--stop", "--apply")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["stranded_unsent_workunits"]["ids"], [505])
        self.assertEqual(set(self.windows().values()), {("2", "1")})
        # With no database at all it still closes.
        for broken in ("unsent.json", "html/inc/boinc_db.inc"):
            with self.subTest(broken=broken):
                self.set_windows(500, 510)
                (self.project / broken).unlink()
                proc = self.run_helper("--stop", "--apply")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["stranded_unsent_workunits"]["status"], "unknown")
                self.assertEqual(set(self.windows().values()), {("2", "1")})

    def test_an_opening_that_cannot_read_unsent_work_needs_the_switch(self):
        self.unit("x08-eng-two", 1, 600)
        (self.project / "unsent.json").unlink()
        args = ("--root", "x08-eng-two", "--production")
        self.assertEqual(json.loads(self.run_helper(*args).stdout)["stranded_unsent_workunits"]["status"], "unknown")
        self.assertIn("Cannot read the unsent work", self.run_helper(*args, "--apply").stderr)
        self.assertEqual(self.run_helper(*args, "--accept-stranded", "--apply").returncode, 0)


if __name__ == "__main__":
    unittest.main()
