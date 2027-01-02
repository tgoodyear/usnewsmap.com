"""register-apps.php: a new app gets its project.xml weight, which BOINC's xadd leaves at 1."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "register-apps.php"
PROJECT_XML = HERE.parents[1] / "project/project.xml"

# BoincApp as boinc_db.inc has it, over a JSON file. STUB_IGNORE_UPDATE drops updates, as a
# failed UPDATE would.
BOINC_DB = r"""<?php
class BoincApp {
    static function rows() { return json_decode(file_get_contents(getenv("STUB_DB")), true); }
    static function lookup($clause) {
        preg_match("/^name='([a-z0-9_]+)'$/", $clause, $m) or die("bad clause $clause\n");
        foreach (self::rows() as $row) {
            if ($row["name"] === $m[1]) { $app = new BoincApp; foreach ($row as $k => $v) $app->$k = $v; return $app; }
        }
        return null;
    }
    static function insert($name) {
        $rows = self::rows();
        $rows[] = ["id" => count($rows) + 1, "name" => $name, "weight" => "1", "deprecated" => "0", "versions" => 0];
        file_put_contents(getenv("STUB_DB"), json_encode($rows));
    }
    function update($clause) {
        if (getenv("STUB_IGNORE_UPDATE")) return true;
        if (preg_match("/^min_version = ([0-9]+)$/", $clause, $mv)) {
            $rows = self::rows();
            foreach ($rows as &$row) if ($row["name"] === $this->name) $row["min_version"] = $mv[1];
            file_put_contents(getenv("STUB_DB"), json_encode($rows));
            return true;
        }
        if (preg_match("/^deprecated=1$/", $clause)) {
            $rows = self::rows();
            foreach ($rows as &$row) if ($row["name"] === $this->name) $row["deprecated"] = "1";
            file_put_contents(getenv("STUB_DB"), json_encode($rows));
            return true;
        }
        preg_match("/^weight=([0-9]+)$/", $clause, $m) or die("bad update $clause\n");
        $rows = self::rows();
        foreach ($rows as &$row) if ($row["name"] === $this->name) $row["weight"] = $m[1];
        file_put_contents(getenv("STUB_DB"), json_encode($rows));
        return true;
    }
}
class BoincAppVersion {
    static function lookup($clause) {
        preg_match("/^appid=([0-9]+)$/", $clause, $m) or die("bad clause $clause\n");
        foreach (BoincApp::rows() as $row) if ($row["id"] == $m[1] && $row["versions"] > 0) return (object)["appid" => $row["id"]];
        return null;
    }
}
"""

# tools/xadd's app half at BOINC 22bbebe: an app it lacks gets only a name, so weight 1.
XADD = r"""<?php
chdir("html/inc"); require_once("boinc_db.inc"); chdir("../..");
if (getenv("STUB_XADD_STATUS")) exit((int)getenv("STUB_XADD_STATUS"));
foreach (simplexml_load_file("project.xml")->app as $app) {
    $n = (string)$app->name;
    $a = BoincApp::lookup("name='$n'");
    // As tools/xadd: an existing app takes project.xml's min_version.
    if ($a && (int)($a->min_version ?? 0) != (int)$app->min_version) { $a->update("min_version = " . (int)$app->min_version); echo "updated min_version of app $n\n"; }
    elseif ($a) { echo "app $n already in DB\n"; } else { BoincApp::insert($n); echo "added app: $n\n"; }
}
"""


@unittest.skipUnless(shutil.which("php"), "PHP unavailable")
class RegisterApps(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name)
        (self.project / "html/inc").mkdir(parents=True)
        (self.project / "bin").mkdir()
        (self.project / "html/inc/boinc_db.inc").write_text(BOINC_DB)
        xadd = self.project / "bin/xadd"
        xadd.write_text(f"#!{shutil.which('php')}\n" + XADD)
        xadd.chmod(0o755)
        shutil.copy(PROJECT_XML, self.project / "project.xml")
        self.db = self.project / "db.json"

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self, rows, **env):
        self.db.write_text(json.dumps(rows))
        result = subprocess.run(["php", str(SCRIPT)], cwd=self.project, capture_output=True, text=True,
                                env={**os.environ, "STUB_DB": str(self.db), **env})
        return result, {row["name"]: row["weight"] for row in json.loads(self.db.read_text())}

    def live(self):
        # The registered apps as on 11 November: every app but usnm_ocr_native (#1780), weights as
        # declared. usnm_gold_native has had a version since 6 November (#1607).
        rows = []
        for name, weight in self.declared().items():
            if name != "usnm_ocr_native":
                # usnm_assess has no app version on the live server.
                rows.append({"id": len(rows) + 1, "name": name, "weight": str(weight), "deprecated": "0",
                             "versions": 0 if name == "usnm_assess" else 1})
        return rows

    def declared(self):
        return {app.findtext("name"): int(app.findtext("weight"))
                for app in ET.parse(PROJECT_XML).findall("app")}

    def test_a_new_app_gets_its_declared_weight_and_the_rest_are_unchanged(self):
        result, weights = self.run_script(self.live())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("added app: usnm_ocr_native", result.stdout)
        self.assertIn("set weight of app usnm_ocr_native, which has no app version, to 0", result.stdout)
        self.assertEqual(weights["usnm_ocr_native"], "0")
        self.assertEqual(weights, {name: str(weight) for name, weight in self.declared().items()})

    def test_a_new_project_gets_only_the_live_apps_project_xml_declares(self):
        # #1780: xadd inserts every app live, and the feeder holds at most MAX_APPS (10) live apps.
        result, _ = self.run_script([])
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row["name"]: row["deprecated"] for row in json.loads(self.db.read_text())}
        declared = {app.findtext("name"): app.findtext("deprecated")
                    for app in ET.parse(PROJECT_XML).findall("app")}
        self.assertEqual(rows, declared)
        self.assertLessEqual(sum(value == "0" for value in rows.values()), 10)
        for name in ("usnm_assess", "usnm_iris"):
            self.assertIn(f"deprecated app {name}, which has no app version", result.stdout)

    def test_an_app_with_versions_or_retired_by_hand_keeps_its_state(self):
        rows = self.live()
        for row in rows:
            if row["name"] == "usnm_iris":
                row["deprecated"], row["versions"] = "0", 1
            if row["name"] == "usnm_surya":
                row["deprecated"] = "1"
        result, _ = self.run_script(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        after = {row["name"]: row["deprecated"] for row in json.loads(self.db.read_text())}
        self.assertEqual((after["usnm_iris"], after["usnm_surya"]), ("0", "1"))
        self.assertIn("app usnm_iris is live in the database and deprecated in project.xml; not changed",
                      result.stdout)

    def test_an_operator_set_min_version_survives_registration(self):
        # #1687: app-version-hold.php --action min-version keeps 106 loaded beside 107; xadd
        # would set it back to project.xml's 0 on the next publication.
        rows = self.live()
        for row in rows:
            row["min_version"] = "106" if row["name"] == "usnm_ocr" else "0"
        result, _ = self.run_script(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("app usnm_ocr keeps min_version 106 from the database (project.xml says 0)", result.stdout)
        self.assertNotIn("updated min_version of app usnm_ocr", result.stdout)
        after = {row["name"]: row.get("min_version") for row in json.loads(self.db.read_text())}
        self.assertEqual(after["usnm_ocr"], "106")
        self.assertEqual(ET.parse(self.project / "project.xml").find("app[name='usnm_ocr']").findtext("min_version"), "106")
        self.assertEqual(list(self.project.glob("project.xml.register-apps.*")), [])
        # Without the preserving step, the stub xadd (as BOINC's) would have reset it.
        shutil.copy(PROJECT_XML, self.project / "project.xml")
        self.db.write_text(json.dumps(rows))
        subprocess.run([str(self.project / "bin/xadd")], cwd=self.project, capture_output=True, text=True,
                       env={**os.environ, "STUB_DB": str(self.db)}, check=True)
        reset = {row["name"]: row.get("min_version") for row in json.loads(self.db.read_text())}
        self.assertEqual(reset["usnm_ocr"], "0")

    def test_a_rerun_changes_nothing(self):
        rows = self.live() + [{"id": 99, "name": "usnm_ocr_native", "weight": "0", "deprecated": "0", "versions": 0}]
        result, weights = self.run_script(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("set weight", result.stdout)
        self.assertEqual(weights, {row["name"]: row["weight"] for row in rows})

    def test_a_registered_apps_differing_weight_is_reported_and_kept(self):
        rows = self.live()
        for row in rows:
            if row["name"] == "usnm_qwen":
                row["weight"] = "8"
        result, weights = self.run_script(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("app usnm_qwen has weight 8 in the database and 16 in project.xml; not changed, "
                      "it has app versions", result.stdout)
        self.assertEqual(weights["usnm_qwen"], "8")
        self.assertEqual(weights["usnm_ocr_native"], "0")

    def test_a_retry_after_a_failed_run_still_sets_the_weight(self):
        # xadd added the app at weight 1 and the run stopped before setting it: the app has no
        # version yet, so a rerun sets it.
        rows = self.live() + [{"id": 99, "name": "usnm_ocr_native", "weight": "1", "deprecated": "0", "versions": 0}]
        result, weights = self.run_script(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("app usnm_ocr_native already in DB", result.stdout)
        self.assertEqual(weights["usnm_ocr_native"], "0")

    def test_a_weight_that_does_not_hold_fails(self):
        result, weights = self.run_script(self.live(), STUB_IGNORE_UPDATE="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("app usnm_ocr_native has no app version, but its weight isn't 0", result.stderr)

    def test_an_xadd_failure_fails_before_any_weight_is_set(self):
        result, weights = self.run_script(self.live(), STUB_XADD_STATUS="3")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bin/xadd exited 3", result.stderr)
        self.assertNotIn("usnm_ocr_native", weights)

    def test_the_step_and_a_new_project_register_through_it(self):
        bridge = (HERE / "bridge-job.sh").read_text()
        self.assertIn('exec php "$TEMPLATES/register-apps.php" ;;', bridge)
        self.assertNotIn("exec bin/xadd", bridge)
        self.assertIn('(cd "$PROJ" && php "$TEMPLATES/register-apps.php")', (HERE / "entrypoint.sh").read_text())
        self.assertIn("boinc/images/server/register-apps.php", (HERE / "Containerfile").read_text())

    def test_an_app_without_a_weight_is_refused_before_xadd_runs(self):
        xml = (self.project / "project.xml").read_text()
        (self.project / "project.xml").write_text(xml.replace("<weight>0</weight>", "", 1))
        result, weights = self.run_script(self.live())
        self.assertEqual(result.returncode, 1)
        self.assertIn("app usnm_ocr_native needs a <weight>", result.stderr)
        self.assertNotIn("usnm_ocr_native", weights)



class GoldOnboardShare(unittest.TestCase):
    """bridge-job.sh's gold-onboard tail: share_readable walks the whole download tree, so a pass
    that issued no unit skips it (10 Nov: ~11 minutes over NFS each hourly gold tick)."""

    def tail(self):
        text = (HERE / "bridge-job.sh").read_text()
        start = text.index('    stamp="$(mktemp)"\n    rc=0\n    issued=')
        end = text.index('    exit "$rc" ;;', start)
        return text[start:end]

    def run_tail(self, output, status):
        with tempfile.TemporaryDirectory(prefix="gold-onboard-") as directory:
            directory = Path(directory)
            log = directory / "log"
            stub = directory / "usnm-boinc"
            stub.write_text(f"#!/bin/sh\necho '{output}'\nexit {status}\n")
            stub.chmod(0o755)
            script = ("set -eu\n"
                      f"share_readable() {{ echo walked >> '{log}'; }}\n"
                      f"PROJ='{directory}'\ncontroller='{directory}/c.json'\n" + self.tail() + 'echo "rc=$rc"\n')
            done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True,
                                  env={**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"})
            return done.stdout.splitlines(), log.exists()

    def test_no_unit_issued_skips_the_walk(self):
        self.assertEqual(self.run_tail("[]", 0), (["[]", "rc=0"], False))

    def test_issued_units_or_a_failure_walk(self):
        self.assertEqual(self.run_tail("[4,9]", 0), (["[4,9]", "rc=0"], True))
        self.assertEqual(self.run_tail("[]", 3), (["[]", "rc=3"], True))


class QwenSubmit(unittest.TestCase):
    """bridge-job.sh's two Qwen submission steps, with a usnm-boinc that prints its arguments."""

    def arm(self, step):
        text = (HERE / "bridge-job.sh").read_text()
        start = text.index(f"\n  {step})\n") + 1
        return text[start:text.index(" ;;\n  ", text.index("usnm-boinc qwen submit", start)) + 3]

    def run_step(self, step, status=0, config_link=True, **env):
        with tempfile.TemporaryDirectory(prefix="qwen-submit-") as directory:
            directory = Path(directory)
            stub = directory / "usnm-boinc"
            # As dir_hier_path does for the model files, --models-only needs a config.xml.
            stub.write_text("#!/bin/sh\n"
                            "case $* in *--models-only) grep -q '<uldl_dir_fanout>1024<' \"$PROJ/config.xml\" || exit 9 ;; esac\n"
                            f"echo \"$*\"\nexit {status}\n")
            stub.chmod(0o755)
            # A fresh container: the project's link leads to a file that is not there yet.
            project, secrets, templates = (directory / name for name in ("p", "secrets", "templates"))
            project.mkdir()
            templates.mkdir()
            if config_link:
                (project / "config.xml").symlink_to(secrets / "config.xml")
            for source in (HERE / "gold-mirror-config.py", PROJECT_XML.with_name("config.xml.template")):
                shutil.copy(source, templates)
            script = ("set -euo pipefail\n"
                      'log() { echo "$*" >&2; }\n'
                      'fail() { echo "$*" >&2; exit 64; }\n'
                      'share_readable() { shift; echo "walked $*"; }\n'
                      f"export PROJ='{project}'\nSECRETS='{secrets}'\nTEMPLATES='{templates}'\n"
                      f"QWEN=/q\ncase {step} in\n" + self.arm(step) + "\nesac\n")
            base = {k: v for k, v in os.environ.items() if not k.startswith("QWEN_")}
            done = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                  env={**base, **env, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"})
            return done.returncode, done.stdout.replace(str(project), "/p").splitlines(), done.stderr

    def test_the_model_step_submits_nothing(self):
        self.assertEqual(self.run_step("qwen-models", QWEN_TARGET="native-xiaomi")[:2],
                         (0, ["qwen submit --root /q --project /p --target native-xiaomi --models-only"]))

    def test_a_failed_model_check_is_told_apart_from_a_refused_step(self):
        # onprem-step.sh takes 1, which fail() ends with, for an image that has no such step.
        for status in (1, 2, 101):
            with self.subTest(status=status):
                code, _, err = self.run_step("qwen-models", status=status)
                self.assertEqual(code, 65)
                self.assertIn(f"the model check failed with status {status}", err)

    def test_a_model_check_without_its_configuration_is_a_failed_check(self):
        code, out, err = self.run_step("qwen-models", config_link=False)
        self.assertEqual((code, out), (65, []))
        self.assertIn("could not set up config.xml", err)

    def test_submission_skips_the_model_hashing_only_when_told_they_were_checked(self):
        submit = "qwen submit --root /q --project /p --target native-xiaomi --max-units 250"
        for env, extra in (({}, ""), ({"QWEN_MODELS_PRECHECKED": "0"}, ""),
                           ({"QWEN_MODELS_PRECHECKED": "1"}, " --models-prechecked")):
            with self.subTest(env=env):
                code, out, _ = self.run_step("qwen-submit", QWEN_TARGET="native-xiaomi", QWEN_MAX="250", **env)
                # The templates are made readable afterwards; the download tree is not walked.
                self.assertEqual((code, out), (0, [submit + extra, "walked /p/templates"]))
        code, out, err = self.run_step("qwen-submit", QWEN_MODELS_PRECHECKED="yes")
        self.assertEqual((code, out), (64, []))
        self.assertIn("must be 0 or 1", err)

    def test_submission_before_the_opening_only_when_asked(self):
        submit = "qwen submit --root /q --project /p --target container --max-units 20"
        for value, extra in (("0", ""), ("1", " --before-opening")):
            with self.subTest(value=value):
                code, out, _ = self.run_step("qwen-submit", QWEN_BEFORE_OPENING=value)
                self.assertEqual((code, out), (0, [submit + extra, "walked /p/templates"]))
        code, out, err = self.run_step("qwen-submit", QWEN_BEFORE_OPENING="yes")
        self.assertEqual((code, out), (64, []))
        self.assertIn("QWEN_BEFORE_OPENING must be 0 or 1", err)

    def test_units_too_large_for_released_versions_are_submitted_only_when_asked(self):
        submit = "qwen submit --root /q --project /p --target native-xiaomi --max-units 20"
        for env, extra in (({}, ""), ({"QWEN_LARGE_UNITS": "0"}, ""),
                           ({"QWEN_LARGE_UNITS": "1"}, " --large-units"),
                           ({"QWEN_LARGE_UNITS": "1", "QWEN_MODELS_PRECHECKED": "1"},
                            " --models-prechecked --large-units")):
            with self.subTest(env=env):
                code, out, _ = self.run_step("qwen-submit", QWEN_TARGET="native-xiaomi", **env)
                self.assertEqual((code, out[0]), (0, submit + extra))
        code, out, err = self.run_step("qwen-submit", QWEN_LARGE_UNITS="yes")
        self.assertEqual((code, out), (64, []))
        self.assertIn("QWEN_LARGE_UNITS must be 0 or 1", err)

    def test_a_failed_submission_still_shares_the_templates_and_fails(self):
        code, out, _ = self.run_step("qwen-submit", status=3)
        self.assertEqual((code, out[-1]), (3, "walked /p/templates"))


class ShareReadable(unittest.TestCase):
    """bridge-job.sh's share_readable (#2387): it opens up what a step created since the stamp.
    The download tree is searched from its top level only; other trees are walked whole."""

    def function(self):
        text = (HERE / "bridge-job.sh").read_text()
        start = text.index("share_readable() {\n")
        return text[start:text.index("\n}\n", start) + 3]

    def run_on(self, directory, tree, old, created, new_dirs):
        """Builds `tree` with `old` files from before the stamp and `created` ones after it, runs
        the function, and returns (mode of a name, the paths chgrp was given, find's command lines)."""
        stamp, log, finds = directory / "stamp", directory / "chgrp.log", directory / "find.log"
        for name in old:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text("x")
            (tree / name).chmod(0o600)
        stamp.write_text("")
        now = stamp.stat().st_mtime
        for path in sorted(tree.rglob("*"), reverse=True) + [tree]:
            os.utime(path, (now - 200, now - 200))
        os.utime(stamp, (now - 100, now - 100))
        for name in new_dirs:
            (tree / name).mkdir()
            (tree / name).chmod(0o700)
        for name in created:
            (tree / name).write_text("x")
            (tree / name).chmod(0o600)
        stubs = directory / "bin"
        stubs.mkdir()
        (stubs / "chgrp").write_text(f"#!/bin/sh\nshift\nprintf '%s\\n' \"$@\" >> '{log}'\n")
        real = shutil.which("find")
        (stubs / "find").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{finds}'\nexec '{real}' \"$@\"\n")
        for stub in stubs.iterdir():
            stub.chmod(0o755)
        script = f"PROJ='{directory}'\n" + self.function() + f"share_readable '{stamp}' '{tree}' '{directory}/absent'\n"
        subprocess.run(["bash", "-c", script], check=True,
                       env={**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})
        mode = lambda name: (tree / name).stat().st_mode & 0o777
        named = set(log.read_text().splitlines()) if log.exists() else set()
        return mode, named, finds.read_text().splitlines()

    def test_download_is_searched_from_its_top_level(self):
        with tempfile.TemporaryDirectory(prefix="share-readable-") as directory:
            directory = Path(directory)
            tree = directory / "download"
            created = ["top", "old/after", "new/file", "new/deep/file"]
            mode, named, finds = self.run_on(directory, tree, ["old/before", "quiet/before", "app"],
                                             created, ["new", "new/deep"])
            for name in created:
                self.assertEqual(mode(name), 0o644, name)
            self.assertEqual((mode("new"), mode("new/deep")), (0o755, 0o755))
            self.assertEqual((mode("old/before"), mode("quiet/before"), mode("app")), (0o600, 0o600, 0o600))
            self.assertLessEqual({str(tree / name) for name in created + ["new", "new/deep"]}, named)
            self.assertFalse({str(tree / "old" / "before"), str(tree / "quiet"),
                              str(tree / "quiet" / "before"), str(tree / "app")} & named)
            # No search starts in the unchanged directory, and none walks the whole tree.
            self.assertFalse([line for line in finds if line.startswith(str(tree / "quiet"))])
            for line in finds:
                if line.split()[0] == str(tree):
                    self.assertIn("-maxdepth", line)

    def test_another_tree_is_walked_whole(self):
        with tempfile.TemporaryDirectory(prefix="share-readable-") as directory:
            directory = Path(directory)
            tree = directory / "gold"
            # two directories down, in directories that were there before
            mode, named, finds = self.run_on(directory, tree, ["a/b/before"], ["a/b/after"], [])
            self.assertEqual((mode("a/b/after"), mode("a/b/before")), (0o644, 0o600))
            self.assertIn(str(tree / "a" / "b" / "after"), named)
            self.assertNotIn(str(tree / "a" / "b" / "before"), named)


if __name__ == "__main__":
    unittest.main()
