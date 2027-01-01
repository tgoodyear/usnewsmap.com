import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "prepare_prefs", ROOT / "boinc/images/server/prepare-prefs.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
REFRESH_SPEC = importlib.util.spec_from_file_location(
    "refresh_scheduler", ROOT / "boinc/images/server/refresh-scheduler.py"
)
REFRESH = importlib.util.module_from_spec(REFRESH_SPEC)
REFRESH_SPEC.loader.exec_module(REFRESH)
POLICY_SPEC = importlib.util.spec_from_file_location(
    "refresh_plan_policy", ROOT / "boinc/images/server/refresh-plan-policy.py"
)
POLICY = importlib.util.module_from_spec(POLICY_SPEC)
POLICY_SPEC.loader.exec_module(POLICY)


class PlanPolicyRefresh(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix=".qwen-policy-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.source = ROOT / "boinc/project/plan_class_spec.xml"
        self.target = self.root / "plan_class_spec.xml"
        self.target.write_bytes(self.source.read_bytes())

    def test_restart_preserves_shared_window_and_closed_container_with_reviewed_resources(self):
        tree = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in tree.findall("plan_class")}
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            nodes[name].find("min_wu_id").text = "16899"
            nodes[name].find("max_wu_id").text = "16908"
            nodes[name].find("min_core_client_version").text = "1"
            nodes[name].find("min_gpu_ram_mb").text = "1"
        for tag, value in (("min_wu_id", "2"), ("max_wu_id", "1")):
            ET.SubElement(nodes["docker_nvidia_cuda_8b"], tag).text = value
        tree.write(self.target)
        self.assertTrue(POLICY.refresh(self.source, self.target))
        updated = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in updated.findall("plan_class")}
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            self.assertEqual(nodes[name].findtext("min_wu_id"), "16899")
            self.assertEqual(nodes[name].findtext("max_wu_id"), "16908")
            self.assertEqual(nodes[name].findtext("min_core_client_version"),
                             {"intel_vulkan_8b": "80211", "nvidia_vulkan_8b": "80204"}[name])
            self.assertEqual(nodes[name].findtext("min_gpu_ram_mb"), "7000")
            self.assertEqual(nodes[name].findtext("min_batch"), "8")
        self.assertEqual(nodes["docker_nvidia_cuda_8b"].findtext("min_wu_id"), "2")
        self.assertEqual(nodes["docker_nvidia_cuda_8b"].findtext("max_wu_id"), "1")
        self.assertEqual(nodes["docker_nvidia_cuda_8b"].findtext("min_batch"), "18")
        self.assertFalse(POLICY.refresh(self.source, self.target))

    def test_unchanged_production_policy_round_trips_byte_for_byte(self):
        # The first refresh normalises the fixture's formatting; after that, the policy
        # the server holds must come back byte-identical and unlogged.
        source = self.source.read_bytes()
        held = POLICY.merge_policy(source, source)
        self.assertEqual(POLICY.merge_policy(source, held), held)
        self.target.write_bytes(held)
        lines = []
        self.assertFalse(POLICY.refresh(self.source, self.target, log=lines.append))
        self.assertEqual(self.target.read_bytes(), held)
        self.assertEqual(lines, [])

    def test_unknown_admission_marker_is_a_hard_error_naming_it_and_leaves_config_alone(self):
        root = ET.fromstring(self.source.read_bytes())
        node = root.find("plan_class[name='intel_vulkan_8b']")
        for tag in ("min_wu_id", "max_wu_id"):
            node.remove(node.find(tag))
        node.append(ET.Comment("usnm-future-admission-v2"))
        payload = ET.tostring(root)
        self.target.write_bytes(payload)
        with self.assertRaisesRegex(ValueError, "usnm-future-admission-v2"):
            POLICY.refresh(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), payload)
        result = subprocess.run(
            ["python3", str(ROOT / "boinc/images/server/refresh-plan-policy.py"),
             "--source", str(self.source), "--target", str(self.target)],
            text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usnm-future-admission-v2", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.target.read_bytes(), payload)

    def test_unknown_admission_marker_outside_a_plan_class_is_also_refused(self):
        root = ET.fromstring(self.source.read_bytes())
        root.append(ET.Comment(" usnm-other-admission-v1 "))
        self.target.write_bytes(ET.tostring(root))
        with self.assertRaisesRegex(ValueError, "usnm-other-admission-v1"):
            POLICY.refresh(self.source, self.target)

    def test_unknown_admission_marker_before_or_after_the_root_is_also_refused(self):
        original = self.source.read_bytes()
        declaration, _, body = original.partition(b"?>\n")
        for name, payload in (("prolog", declaration + b"?>\n<!-- usnm-prolog-admission-v1 -->\n" + body),
                              ("epilog", original.rstrip() + b"\n<!-- usnm-epilog-admission-v1 -->\n")):
            with self.subTest(position=name):
                self.target.write_bytes(payload)
                with self.assertRaisesRegex(ValueError, f"usnm-{name}-admission-v1"):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), payload)

    def test_unknown_marker_extending_a_known_name_is_refused(self):
        for extra in ("-v1", "_x", ".1", "-beta"):
            with self.subTest(extra=extra):
                marker = POLICY.INTEL_GENERAL_MARKER + extra
                root = ET.fromstring(self.source.read_bytes())
                root.append(ET.Comment(marker))
                payload = ET.tostring(root)
                self.target.write_bytes(payload)
                with self.assertRaisesRegex(ValueError, "Unknown admission marker " + marker.replace(".", r"\.")):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), payload)

    def test_known_markers_and_the_amd_first_marker_are_not_unknown(self):
        for marker in sorted(POLICY.KNOWN_ADMISSION_MARKERS):
            self.assertTrue(POLICY.ADMISSION_MARKER.fullmatch(marker), marker)
        self.assertIsNone(POLICY.ADMISSION_MARKER.search(POLICY.AMD_FIRST_MARKER))

    def test_refresh_logs_the_classes_whose_admission_it_changed(self):
        root = ET.fromstring(self.source.read_bytes())
        node = root.find("plan_class[name='intel_vulkan_8b']")
        for tag in ("min_wu_id", "max_wu_id"):
            node.remove(node.find(tag))
        node.append(ET.Comment(POLICY.INTEL_GENERAL_MARKER))
        self.target.write_bytes(ET.tostring(root))
        lines = []
        # Intel general without NVIDIA general closes on refresh, which the log must name.
        self.assertTrue(POLICY.refresh(self.source, self.target, log=lines.append))
        self.assertEqual(len(lines), 1)
        self.assertIn("intel_vulkan_8b", lines[0])
        self.assertIn(POLICY.INTEL_GENERAL_MARKER, lines[0])
        self.assertIn("closed", lines[0])

    def test_refresh_logs_a_class_the_image_policy_no_longer_has(self):
        removed = "apple_gpu_8b"
        root = ET.fromstring(self.source.read_bytes())
        root.remove(root.find(f"plan_class[name='{removed}']"))
        source = self.root / "older_plan_class_spec.xml"
        source.write_bytes(ET.tostring(root))
        lines = []
        self.assertTrue(POLICY.refresh(source, self.target, log=lines.append))
        self.assertEqual(lines, [f"{removed}: admission no workunit bounds -> class absent"])

    def test_xiaomi_classes_ship_closed_and_a_restart_keeps_their_window(self):
        classes = POLICY.XIAOMI_CLASSES
        self.assertEqual(len(classes), 5)
        source = self.source.read_bytes()
        _, shipped = POLICY.parse_policy(source)
        for name in classes:
            self.assertEqual((shipped[name].findtext("min_wu_id"), shipped[name].findtext("max_wu_id")), ("2", "1"))
        # The server's held copy of an unchanged policy re-renders byte for byte.
        held = POLICY.merge_policy(source, source)
        self.assertEqual(POLICY.merge_policy(source, held), held)
        # A restart keeps one operator-opened workunit and leaves the others closed.
        root = ET.fromstring(held)
        for tag, value in (("min_wu_id", "700"), ("max_wu_id", "700")):
            root.find("plan_class[name='nvidia_vulkan_x08']").find(tag).text = value
        opened = ET.tostring(root)
        _, kept = POLICY.parse_policy(POLICY.merge_policy(source, opened))
        self.assertEqual((kept["nvidia_vulkan_x08"].findtext("min_wu_id"),
                          kept["nvidia_vulkan_x08"].findtext("max_wu_id")), ("700", "700"))
        for name in classes:
            if name != "nvidia_vulkan_x08":
                self.assertEqual((kept[name].findtext("min_wu_id"), kept[name].findtext("max_wu_id")), ("2", "1"))
        # A range of any length is kept too: --plan-class x08 opens a root's units at once (#1867).
        for name in classes:
            root.find(f"plan_class[name='{name}']").find("min_wu_id").text = "700"
            root.find(f"plan_class[name='{name}']").find("max_wu_id").text = "758"
        _, kept = POLICY.parse_policy(POLICY.merge_policy(source, ET.tostring(root)))
        for name in classes:
            self.assertEqual((kept[name].findtext("min_wu_id"), kept[name].findtext("max_wu_id")), ("700", "758"))
        # A backward range is refused and nothing is replaced.
        root.find("plan_class[name='mt_x08']").find("min_wu_id").text = "760"
        with self.assertRaisesRegex(ValueError, "Invalid bounded cohort for mt_x08"):
            POLICY.merge_policy(source, ET.tostring(root))
        self.assertEqual(self.target.read_bytes(), source)
        # The Xiaomi classes are not in the general-admission table, so no marker is known for them.
        for name in classes:
            self.assertNotIn(name, POLICY.GENERAL_MARKERS)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_cohort_helper_opens_and_closes_xiaomi_classes_one_workunit_at_a_time(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def php(expr):
            code = "$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; echo " + expr + ";"
            return subprocess.run(["php", "-r", code], text=True, capture_output=True)
        source = json.dumps(self.source.read_text())
        def windows(xml):
            return {n.findtext("name"): (n.findtext("min_wu_id"), n.findtext("max_wu_id"))
                    for n in ET.fromstring(xml).findall("plan_class")}
        before = windows(self.source.read_text())
        for name in POLICY.XIAOMI_CLASSES:
            with self.subTest(plan=name):
                result = php(f"native_qwen_cohort_xml({source}, {json.dumps(name)}, 700)")
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                after = windows(result.stdout)
                self.assertEqual(after[name], ("700", "700"))
                # Only that class changes: not the 8B classes, not the other Xiaomi classes.
                self.assertEqual({k: v for k, v in after.items() if k != name},
                                 {k: v for k, v in before.items() if k != name})
                self.assertEqual(php(f"native_qwen_other_closed({json.dumps(result.stdout)}, {json.dumps(name)})").stdout, "1")
                # Its own stop closes it again.
                closed = php(f"native_qwen_cohort_xml({json.dumps(result.stdout)}, {json.dumps(name)}, 0)")
                self.assertEqual(windows(closed.stdout), before)
                # A range, or general admission, is not available.
                ranged = php(f"native_qwen_cohort_xml({source}, {json.dumps(name)}, 700, 702)")
                self.assertIn("Unsupported native cohort", ranged.stderr + ranged.stdout)
                general = php(f"native_qwen_general_xml({source}, {json.dumps(name)})")
                self.assertIn("No general admission", general.stderr + general.stdout)
        # The shared stop and the shared window leave the Xiaomi classes alone.
        shared = php(f"native_qwen_cohort_xml({source}, 'shared_8b', 200, 209)")
        self.assertEqual({k: v for k, v in windows(shared.stdout).items() if k.endswith("_x08")},
                         {k: v for k, v in before.items() if k.endswith("_x08")})

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_cohort_helper_accepts_only_its_own_batch_for_each_xiaomi_class(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def validate(plan, batch, disk):
            code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                    "$wu = (object)['batch' => %d, 'rsc_disk_bound' => %d, 'min_quorum' => 2, "
                    "'target_nresults' => 2, 'canonical_resultid' => 0, 'error_mask' => 0]; "
                    "$r = (object)['server_state' => 2, 'sent_time' => 0]; "
                    "native_qwen_cohort_validate($wu, [$r, $r], %s); echo 'ok';") % (batch, disk, json.dumps(plan))
            return subprocess.run(["php", "-r", code], text=True, capture_output=True)
        for name in POLICY.XIAOMI_CLASSES:
            with self.subTest(plan=name):
                own, other = (110, 108) if name == "mt_x08" else (108, 110)
                self.assertEqual(validate(name, own, 12884901888).stdout, "ok")
                self.assertNotEqual(validate(name, other, 12884901888).returncode, 0)
                self.assertNotEqual(validate(name, 8, 12884901888).returncode, 0)
                self.assertNotEqual(validate(name, 2, 12884901888).returncode, 0)
        self.assertNotEqual(validate("nvidia_vulkan_8b", 108, 12884901888).returncode, 0)

    def test_new_project_refresh_is_idempotent(self):
        self.target.unlink()
        self.assertTrue(POLICY.refresh(self.source, self.target))
        self.assertFalse(POLICY.refresh(self.source, self.target))

    def test_amd_upgrade_and_restart_preserve_independent_windows(self):
        tree = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in tree.findall("plan_class")}
        tree.getroot().remove(nodes["amd_vulkan_8b"])
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            nodes[name].find("min_wu_id").text = "200"
            nodes[name].find("max_wu_id").text = "209"
        tree.write(self.target)
        self.assertTrue(POLICY.refresh(self.source, self.target))
        tree = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in tree.findall("plan_class")}
        self.assertEqual(nodes["amd_vulkan_8b"].findtext("min_wu_id"), "2")
        self.assertEqual(nodes["amd_vulkan_8b"].findtext("max_wu_id"), "1")
        nodes["amd_vulkan_8b"].find("min_wu_id").text = "300"
        nodes["amd_vulkan_8b"].find("max_wu_id").text = "300"
        tree.write(self.target)
        POLICY.refresh(self.source, self.target)
        nodes = {node.findtext("name"): node for node in ET.parse(self.target).findall("plan_class")}
        self.assertEqual(nodes["amd_vulkan_8b"].findtext("min_wu_id"), "300")
        self.assertEqual(nodes["amd_vulkan_8b"].findtext("max_wu_id"), "300")
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            self.assertEqual(nodes[name].findtext("min_wu_id"), "200")
            self.assertEqual(nodes[name].findtext("max_wu_id"), "209")
        self.assertFalse(POLICY.refresh(self.source, self.target))

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_explicit_amd_general_promotion_survives_restart_and_stop_stays_closed(self):
        tree = ET.parse(self.target)
        for node in tree.findall("plan_class"):
            if node.findtext("name") in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
                node.find("min_wu_id").text = "17099"
                node.find("max_wu_id").text = "17100"
        tree.write(self.target)
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        command = ["php", str(helper), "--project", str(self.root),
                   "--plan-class", "amd_vulkan_8b", "--general"]
        before = self.target.read_bytes()
        result = subprocess.run(command, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)["admission_mode"], "general")
        self.assertEqual(self.target.read_bytes(), before)
        self.assertFalse((self.root / "ops-issue-559").exists())
        subprocess.run(command + ["--apply"], text=True, capture_output=True, check=True)
        promoted = self.target.read_bytes()
        _, old = POLICY.parse_policy(before)
        _, new = POLICY.parse_policy(promoted)
        def fields(node):
            return [(c.tag, (c.text or "").strip(), dict(c.attrib))
                    for c in node if isinstance(c.tag, str)]
        for name, node in old.items():
            if name != "amd_vulkan_8b":
                self.assertEqual(fields(node), fields(new[name]))
        amd = new["amd_vulkan_8b"]
        self.assertEqual(fields(amd), [f for f in fields(old["amd_vulkan_8b"])
                                      if f[0] not in ("min_wu_id", "max_wu_id")])
        self.assertEqual(amd.findtext("gpu_type"), "ati")
        self.assertIsNotNone(amd.find("opencl"))
        # Batches 8 and 9: capped full-resolution work (#2168) with usnm_qwen 1.22 on Linux and Windows.
        self.assertEqual((amd.findtext("min_batch"), amd.findtext("max_batch")), ("8", "9"))
        self.assertEqual(amd.findtext("min_gpu_ram_mb"), "7000")
        self.assertEqual(amd.findtext("ngpus"), "1")
        self.assertNotIn("project_prefs_tag", [f[0] for f in fields(amd)])
        subprocess.run(command + ["--apply"], text=True, capture_output=True, check=True)
        self.assertEqual(self.target.read_bytes(), promoted)
        self.assertEqual(len(list((self.root / "ops-issue-559/native-cohort").glob("*.json"))), 1)
        POLICY.refresh(self.source, self.target)
        self.assertFalse(POLICY.refresh(self.source, self.target))
        _, restarted = POLICY.parse_policy(self.target.read_bytes())
        self.assertIsNone(restarted["amd_vulkan_8b"].find("min_wu_id"))
        self.assertIn(POLICY.AMD_GENERAL_MARKER, self.target.read_text())
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            self.assertEqual(fields(restarted[name]), fields(old[name]))
        subprocess.run(command[:-1] + ["--stop", "--apply"],
                       text=True, capture_output=True, check=True)
        POLICY.refresh(self.source, self.target)
        stopped = ET.parse(self.target).find("plan_class[name='amd_vulkan_8b']")
        self.assertEqual((stopped.findtext("min_wu_id"), stopped.findtext("max_wu_id")), ("2", "1"))
        self.assertNotIn(POLICY.AMD_GENERAL_MARKER, self.target.read_text())
        self.assertFalse(POLICY.refresh(self.source, self.target))

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_nvidia_vulkan_general_admission_survives_restart_and_operator_stop_closes_it(self):
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        command = ["php", str(helper), "--project", str(self.root),
                   "--plan-class", "nvidia_vulkan_8b", "--general"]
        before = self.target.read_bytes()
        result = subprocess.run(command, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)["admission_mode"], "general")
        self.assertEqual(self.target.read_bytes(), before)
        subprocess.run(command + ["--apply"], text=True, capture_output=True, check=True)
        _, old = POLICY.parse_policy(before)
        _, new = POLICY.parse_policy(self.target.read_bytes())
        def fields(node):
            return [(c.tag, (c.text or "").strip()) for c in node if isinstance(c.tag, str)]
        nvidia = new["nvidia_vulkan_8b"]
        self.assertIsNone(nvidia.find("min_wu_id"))
        self.assertIsNone(nvidia.find("max_wu_id"))
        self.assertEqual(nvidia.findtext("gpu_type"), "nvidia")
        self.assertEqual(fields(nvidia), [f for f in fields(old["nvidia_vulkan_8b"])
                                         if f[0] not in ("min_wu_id", "max_wu_id")])
        for name, node in old.items():
            if name != "nvidia_vulkan_8b":
                self.assertEqual(fields(node), fields(new[name]))
        # A restart keeps it, and AMD's admission is untouched.
        POLICY.refresh(self.source, self.target)
        self.assertFalse(POLICY.refresh(self.source, self.target))
        self.assertIn(POLICY.NVIDIA_GENERAL_MARKER, self.target.read_text())
        self.assertNotIn(POLICY.AMD_GENERAL_MARKER, self.target.read_text())
        # The operator stop (default class) closes both NVIDIA classes, general admission included.
        subprocess.run(["php", str(helper), "--project", str(self.root), "--stop", "--apply"],
                       text=True, capture_output=True, check=True)
        POLICY.refresh(self.source, self.target)
        stopped = ET.parse(self.target).find("plan_class[name='nvidia_vulkan_8b']")
        self.assertEqual((stopped.findtext("min_wu_id"), stopped.findtext("max_wu_id")), ("2", "1"))
        self.assertNotIn(POLICY.NVIDIA_GENERAL_MARKER, self.target.read_text())

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_intel_general_admission_without_nvidia_is_refused_again_and_closed_on_restart(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def php(expr):
            code = "$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; echo " + expr + ";"
            return subprocess.run(["php", "-r", code], text=True, capture_output=True)
        both = php("native_qwen_general_xml(native_qwen_general_xml(" + json.dumps(self.source.read_text())
                   + ", 'nvidia_vulkan_8b'), 'intel_vulkan_8b')").stdout
        self.assertIn(POLICY.INTEL_GENERAL_MARKER, both)
        # A hand-edited policy that keeps Intel's marker and has lost NVIDIA's.
        root = ET.fromstring(both.encode(), parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
        nvidia = root.find("plan_class[name='nvidia_vulkan_8b']")
        for node in list(nvidia):
            if node.tag is ET.Comment:
                nvidia.remove(node)
        ET.SubElement(nvidia, "min_wu_id").text = "2"
        ET.SubElement(nvidia, "max_wu_id").text = "1"
        orphan = ET.tostring(root, encoding="unicode")
        self.assertIn(POLICY.INTEL_GENERAL_MARKER, orphan)
        self.assertNotIn(POLICY.NVIDIA_GENERAL_MARKER, orphan)
        again = php("native_qwen_general_xml(" + json.dumps(orphan) + ", 'intel_vulkan_8b')")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("needs NVIDIA general admission first", again.stderr + again.stdout)
        merged = POLICY.merge_policy(self.source.read_bytes(), orphan.encode())
        self.assertNotIn(POLICY.INTEL_GENERAL_MARKER, merged.decode())
        intel = ET.fromstring(merged).find("plan_class[name='intel_vulkan_8b']")
        self.assertEqual((intel.findtext("min_wu_id"), intel.findtext("max_wu_id")), ("2", "1"))

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_intel_general_admission_follows_nvidia_survives_restart_and_stop_closes_it(self):
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        base = ["php", str(helper), "--project", str(self.root)]
        intel = base + ["--plan-class", "intel_vulkan_8b", "--general", "--apply"]
        refused = subprocess.run(intel, text=True, capture_output=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("needs NVIDIA general admission first", refused.stderr + refused.stdout)
        subprocess.run(base + ["--plan-class", "nvidia_vulkan_8b", "--general", "--apply"],
                       text=True, capture_output=True, check=True)
        result = subprocess.run(intel, text=True, capture_output=True, check=True)
        self.assertEqual(sorted(json.loads(result.stdout)["general_admission"]),
                         ["intel_vulkan_8b", "nvidia_vulkan_8b"])
        node = ET.parse(self.target).find("plan_class[name='intel_vulkan_8b']")
        self.assertIsNone(node.find("min_wu_id"))
        self.assertIsNone(node.find("max_wu_id"))
        # An NVIDIA-only window would end NVIDIA's admission under Intel's, so it is refused.
        code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                "native_qwen_cohort_xml(" + json.dumps(self.target.read_text()) + ", 'nvidia_vulkan_8b', 17300);")
        narrowed = subprocess.run(["php", "-r", code], text=True, capture_output=True)
        self.assertNotEqual(narrowed.returncode, 0)
        self.assertIn("Intel general admission needs NVIDIA's", narrowed.stderr + narrowed.stdout)
        # A restart keeps both; --stop --keep-general keeps both; --stop closes both.
        POLICY.refresh(self.source, self.target)
        self.assertFalse(POLICY.refresh(self.source, self.target))
        self.assertIn(POLICY.INTEL_GENERAL_MARKER, self.target.read_text())
        subprocess.run(base + ["--stop", "--keep-general", "--apply"], text=True, capture_output=True, check=True)
        self.assertIn(POLICY.INTEL_GENERAL_MARKER, self.target.read_text())
        self.assertIn(POLICY.NVIDIA_GENERAL_MARKER, self.target.read_text())
        subprocess.run(base + ["--stop", "--apply"], text=True, capture_output=True, check=True)
        POLICY.refresh(self.source, self.target)
        stopped = ET.parse(self.target).find("plan_class[name='intel_vulkan_8b']")
        self.assertEqual((stopped.findtext("min_wu_id"), stopped.findtext("max_wu_id")), ("2", "1"))
        self.assertNotIn(POLICY.INTEL_GENERAL_MARKER, self.target.read_text())

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_journal_intent_keeps_an_unjournalled_closure_through_an_unrelated_window(self):
        # #1715: a record's general_admission is the policy its change left, so the first
        # unrelated window after a refresh closed Intel no longer listed Intel at all.
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        base = ["php", str(helper), "--project", str(self.root)]
        both = ["intel_vulkan_8b", "nvidia_vulkan_8b"]

        def records():
            found = (self.root / "ops-issue-559/native-cohort").glob("*.json")
            return sorted(found, key=lambda path: (path.stat().st_mtime_ns, path.name))

        def general(plan_class):
            subprocess.run(base + ["--plan-class", plan_class, "--general", "--apply"],
                           text=True, capture_output=True, check=True)
            return json.loads(records()[-1].read_text())

        self.assertEqual(general("nvidia_vulkan_8b")["general_intent"], ["nvidia_vulkan_8b"])
        nvidia_only = self.target.read_text()
        self.assertEqual(general("intel_vulkan_8b")["general_intent"], both)
        self.target.write_text(nvidia_only)  # Intel closed, and no record says so
        code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                "native_qwen_cohort_write(" + json.dumps(str(self.root)) + ", 'amd_vulkan_8b', 17300, true);")
        subprocess.run(["php", "-r", code], text=True, capture_output=True, check=True)
        window = json.loads(records()[-1].read_text())
        self.assertEqual(window["plan_class"], "amd_vulkan_8b")
        self.assertEqual(window["general_admission"], ["nvidia_vulkan_8b"])
        self.assertEqual(window["general_intent"], both)
        # Records written within one second still have one newest record.
        self.assertEqual(len({int(path.stat().st_mtime) for path in records()}), 3)
        # Reopening the class and then stopping it is a journalled closure.
        self.assertEqual(general("intel_vulkan_8b")["general_intent"], both)
        subprocess.run(base + ["--stop", "--apply"], text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(records()[-1].read_text())["general_intent"], [])
        self.assertEqual(len(records()), 5)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_journal_intent_orders_older_records_that_share_a_second_by_their_hashes(self):
        # Records from before general_intent can share a whole second, which is all PHP reads of a
        # modification time. The collector orders them by nanoseconds; the tool by the hash chain.
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        require = "$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
        nvidia_only = subprocess.run(
            ["php", "-r", require + "echo native_qwen_general_xml(" + json.dumps(self.source.read_text())
             + ", 'nvidia_vulkan_8b');"], text=True, capture_output=True, check=True).stdout
        journal = self.root / "ops-issue-559/native-cohort"
        both, nvidia = ["nvidia_vulkan_8b", "intel_vulkan_8b"], ["nvidia_vulkan_8b"]
        first, second, third = "1" * 64, "2" * 64, "3" * 64
        # (the older record's list, the newer record's list, whether they carry hashes, the intent)
        for older, newer, hashed, intent in ((nvidia, both, True, sorted(both)), (both, nvidia, True, nvidia),
                                             (nvidia, both, False, sorted(both)), (both, nvidia, False, sorted(both))):
            with self.subTest(older=older, newer=newer, hashed=hashed):
                shutil.rmtree(self.root / "ops-issue-559", ignore_errors=True)
                journal.mkdir(parents=True)
                self.target.write_text(nvidia_only)  # Intel is closed, whatever the records say
                # The older record's name sorts last, so the name can't stand in for the order.
                for name, admitted, hashes, nanoseconds in (("z.json", older, (first, second), 1),
                                                            ("a.json", newer, (second, third), 2)):
                    record = {"plan_class": "intel_vulkan_8b", "general_admission": admitted}
                    if hashed:
                        record |= {"before_sha256": hashes[0], "after_sha256": hashes[1]}
                    (journal / name).write_text(json.dumps(record))
                    os.utime(journal / name, ns=(10**18 + nanoseconds, 10**18 + nanoseconds))
                code = require + "native_qwen_cohort_write(" + json.dumps(str(self.root)) + ", 'amd_vulkan_8b', 17300, true);"
                subprocess.run(["php", "-r", code], text=True, capture_output=True, check=True)
                written = max(journal.glob("*.json"), key=lambda path: path.stat().st_mtime_ns)
                self.assertNotIn(written.name, ("a.json", "z.json"))
                self.assertEqual(json.loads(written.read_text())["general_intent"], intent)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_other_windows_keep_nvidia_general_admission_and_its_own_window_replaces_it(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def run(xml_fn):
            code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                    "echo " + xml_fn + ";")
            return subprocess.run(["php", "-r", code], text=True, capture_output=True, check=True).stdout
        source = json.dumps(self.source.read_text())
        general = run("native_qwen_general_xml(" + source + ", 'nvidia_vulkan_8b')")
        self.assertIn(POLICY.NVIDIA_GENERAL_MARKER, general)
        literal = json.dumps(general)
        intel = ET.fromstring(run("native_qwen_cohort_xml(" + literal + ", 'intel_vulkan_8b', 17300)").encode())
        self.assertEqual(intel.findtext("plan_class[name='intel_vulkan_8b']/min_wu_id"), "17300")
        self.assertIsNone(intel.find("plan_class[name='nvidia_vulkan_8b']/min_wu_id"))
        shared = ET.fromstring(run("native_qwen_cohort_xml(" + literal + ", 'shared_8b', 17300, 17305)").encode())
        self.assertEqual(shared.findtext("plan_class[name='nvidia_vulkan_8b']/min_wu_id"), "17300")
        self.assertEqual(shared.findtext("plan_class[name='nvidia_vulkan_8b']/max_wu_id"), "17305")

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_nvidia_general_promotes_from_a_shared_range_and_amd_stays_singleton(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def run(expr, check=True):
            code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                    "echo " + expr + ";")
            return subprocess.run(["php", "-r", code], text=True, capture_output=True, check=check)
        source = json.dumps(self.source.read_text())
        shared = run("native_qwen_cohort_xml(" + source + ", 'shared_8b', 17300, 17305)").stdout
        promoted = run("native_qwen_general_xml(" + json.dumps(shared) + ", 'nvidia_vulkan_8b')").stdout
        self.assertIn(POLICY.NVIDIA_GENERAL_MARKER, promoted)
        self.assertIsNone(ET.fromstring(promoted.encode()).find("plan_class[name='nvidia_vulkan_8b']/min_wu_id"))
        # AMD's own window is still one workunit.
        amd_range = ET.fromstring(shared.encode())
        node = amd_range.find("plan_class[name='amd_vulkan_8b']")
        node.find("min_wu_id").text, node.find("max_wu_id").text = "17300", "17305"
        refused = run("native_qwen_general_xml(" + json.dumps(ET.tostring(amd_range, encoding="unicode"))
                      + ", 'amd_vulkan_8b')", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Invalid amd_vulkan_8b admission state", refused.stdout + refused.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_proof_reports_preserved_nvidia_general_admission_as_open(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def run(expr):
            code = ("$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper)) + "; "
                    "echo json_encode(" + expr + ");")
            return json.loads(subprocess.run(["php", "-r", code], text=True, capture_output=True, check=True).stdout)
        source = json.dumps(self.source.read_text())
        general = json.dumps(subprocess.run(
            ["php", "-r", "$_SERVER['SCRIPT_FILENAME'] = ''; require " + json.dumps(str(helper))
             + "; echo native_qwen_general_xml(" + source + ", 'nvidia_vulkan_8b');"],
            text=True, capture_output=True, check=True).stdout)
        intel = "native_qwen_cohort_xml(" + general + ", 'intel_vulkan_8b', 17300)"
        self.assertFalse(run("native_qwen_other_closed(" + intel + ", 'intel_vulkan_8b')"))
        closed = "native_qwen_cohort_xml(" + source + ", 'intel_vulkan_8b', 17300)"
        self.assertTrue(run("native_qwen_other_closed(" + closed + ", 'intel_vulkan_8b')"))
        self.assertTrue(run("native_qwen_other_closed(" + source + ", 'amd_vulkan_8b')"))

    def test_nvidia_general_marker_malformed_states_fail_closed(self):
        for count, bounds in ((1, ("2", "1")), (2, None)):
            with self.subTest(markers=count, bounds=bounds):
                root = ET.fromstring(self.source.read_bytes())
                node = root.find("plan_class[name='nvidia_vulkan_8b']")
                for tag in ("min_wu_id", "max_wu_id"):
                    node.remove(node.find(tag))
                for _ in range(count):
                    node.append(ET.Comment(POLICY.NVIDIA_GENERAL_MARKER))
                if bounds:
                    for tag, value in zip(("min_wu_id", "max_wu_id"), bounds):
                        ET.SubElement(node, tag).text = value
                self.target.write_bytes(ET.tostring(root))
                before = self.target.read_bytes()
                with self.assertRaisesRegex(ValueError, "explicit NVIDIA general"):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), before)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_general_rejects_other_vendors_and_fixture_arguments_before_mutations(self):
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        for arguments in (
            ["--plan-class", "nvidia_cuda_2b", "--general"],
            ["--plan-class", "nvidia_cuda_8b", "--general", "--workunit", "300"],
            ["--plan-class", "nvidia_vulkan_8b", "--general", "--workunit", "300"],
            ["--plan-class", "shared_8b", "--general"],
            ["--plan-class", "amd_vulkan_8b", "--general", "--workunit", "300"],
            ["--plan-class", "amd_vulkan_8b", "--general", "--workunit-end", "300"],
            ["--plan-class", "amd_vulkan_8b", "--general", "--stop"],
        ):
            with self.subTest(arguments=arguments):
                before = self.target.read_bytes()
                result = subprocess.run(["php", str(helper), "--project", str(self.root),
                                         *arguments, "--apply"], text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.target.read_bytes(), before)
                self.assertFalse((self.root / ".native-qwen-cohort.lock").exists())
                self.assertFalse((self.root / "ops-issue-559").exists())

    def test_amd_general_marker_is_explicit_and_malformed_states_fail_closed(self):
        tree = ET.parse(self.target)
        amd = tree.find("plan_class[name='amd_vulkan_8b']")
        for tag in ("min_wu_id", "max_wu_id"):
            amd.remove(amd.find(tag))
        tree.write(self.target)
        POLICY.refresh(self.source, self.target)
        self.assertEqual(ET.parse(self.target).findtext("plan_class[name='amd_vulkan_8b']/min_wu_id"), "2")
        for count, bounds in ((1, ("2", "1")), (2, None), (1, ("2", None))):
            with self.subTest(markers=count, bounds=bounds):
                root = ET.fromstring(self.source.read_bytes())
                amd = root.find("plan_class[name='amd_vulkan_8b']")
                for tag in ("min_wu_id", "max_wu_id"):
                    amd.remove(amd.find(tag))
                for _ in range(count):
                    amd.append(ET.Comment(POLICY.AMD_GENERAL_MARKER))
                if bounds:
                    for tag, value in zip(("min_wu_id", "max_wu_id"), bounds):
                        if value is not None:
                            ET.SubElement(amd, tag).text = value
                self.target.write_bytes(ET.tostring(root))
                before = self.target.read_bytes()
                with self.assertRaisesRegex(ValueError, "explicit AMD general"):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), before)

    def test_upgrade_restores_missing_vulkan_classes_without_resetting_admission(self):
        tree = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in tree.findall("plan_class")}
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            tree.getroot().remove(nodes[name])
        nodes["nvidia_cuda_2b"].find("min_wu_id").text = "100"
        nodes["nvidia_cuda_2b"].find("max_wu_id").text = "100"
        for tag, value in (("min_wu_id", "2"), ("max_wu_id", "1")):
            ET.SubElement(nodes["docker_nvidia_cuda_8b"], tag).text = value
        tree.write(self.target)
        self.assertTrue(POLICY.refresh(self.source, self.target))
        updated = ET.parse(self.target)
        nodes = {node.findtext("name"): node for node in updated.findall("plan_class")}
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b",
                     "nvidia_cuda_8b", "docker_nvidia_cuda_8b"):
            with self.subTest(plan_class=name):
                self.assertEqual(nodes[name].findtext("min_wu_id"), "2")
                self.assertEqual(nodes[name].findtext("max_wu_id"), "1")
        self.assertEqual(nodes["nvidia_cuda_2b"].findtext("min_wu_id"), "100")
        self.assertEqual(nodes["nvidia_cuda_2b"].findtext("max_wu_id"), "100")
        self.assertFalse(POLICY.refresh(self.source, self.target))

    def test_invalid_existing_windows_fail_without_replacing_policy(self):
        original = self.source.read_bytes()
        for low, high in (("0", "0"), ("5", "4"), ("10", "20"), ("bad", "20")):
            with self.subTest(bounds=(low, high)):
                tree = ET.fromstring(original)
                node = next(node for node in tree.findall("plan_class") if node.findtext("name") == "nvidia_vulkan_8b")
                node.find("min_wu_id").text = low
                node.find("max_wu_id").text = high
                payload = ET.tostring(tree)
                self.target.write_bytes(payload)
                with self.assertRaises(ValueError):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), payload)

    def test_independent_refresh_refuses_a_range_without_replacing_existing_policy(self):
        for name in ("amd_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            with self.subTest(plan_class=name):
                tree = ET.parse(self.source)
                node = tree.find(f"plan_class[name='{name}']")
                node.find("min_wu_id").text = "300"
                node.find("max_wu_id").text = "301"
                tree.write(self.target)
                before = self.target.read_bytes()
                with self.assertRaisesRegex(ValueError, "exactly one workunit"):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), before)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_six_gb_pilot_survives_shared_refills_and_stops_without_touching_peers(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def change(plan, first, last=None):
            source = json.dumps(self.target.read_text())
            args = f"{json.dumps(plan)}, {first}, {last if last is not None else 'null'}"
            result = subprocess.run(
                ["php", "-r", f"require {json.dumps(str(helper))}; echo native_qwen_cohort_xml({source}, {args});"],
                text=True, capture_output=True, check=True)
            self.target.write_text(result.stdout)
            POLICY.refresh(self.source, self.target)
            return {n.findtext("name"): n for n in ET.parse(self.target).findall("plan_class")}
        change("amd_vulkan_8b", 400)
        change("nvidia_vulkan_6gb_8b", 300)
        nodes = change("shared_8b", 200, 209)
        low = nodes["nvidia_vulkan_6gb_8b"]
        self.assertEqual((low.findtext("min_wu_id"), low.findtext("max_wu_id")), ("300", "300"))
        for name in ("intel_vulkan_8b", "nvidia_vulkan_8b"):
            self.assertEqual((nodes[name].findtext("min_wu_id"), nodes[name].findtext("max_wu_id")), ("200", "209"))
        before = {name: ET.tostring(node) for name, node in nodes.items()}
        nodes = change("nvidia_vulkan_6gb_8b", 0)
        for name, node in nodes.items():
            if name != "nvidia_vulkan_6gb_8b":
                self.assertEqual(ET.tostring(node), before[name])
        self.assertEqual((nodes["nvidia_vulkan_6gb_8b"].findtext("min_wu_id"),
                          nodes["nvidia_vulkan_6gb_8b"].findtext("max_wu_id")), ("2", "1"))

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_two_b_profile_has_its_own_window_and_admits_only_two_b_work(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def change(plan, first, last=None):
            source = json.dumps(self.target.read_text())
            args = f"{json.dumps(plan)}, {first}, {last if last is not None else 'null'}"
            result = subprocess.run(
                ["php", "-r", f"require {json.dumps(str(helper))}; echo native_qwen_cohort_xml({source}, {args});"],
                text=True, capture_output=True, check=True)
            self.target.write_text(result.stdout)
            POLICY.refresh(self.source, self.target)
            return {n.findtext("name"): n for n in ET.parse(self.target).findall("plan_class")}
        bounds = lambda node: (node.findtext("min_wu_id"), node.findtext("max_wu_id"))
        before = {n.findtext("name"): ET.tostring(n) for n in ET.parse(self.target).findall("plan_class")}
        nodes = change("nvidia_vulkan_2b", 500)
        self.assertEqual(bounds(nodes["nvidia_vulkan_2b"]), ("500", "500"))
        for name, node in nodes.items():
            if name != "nvidia_vulkan_2b":
                self.assertEqual(ET.tostring(node), before[name], name)
        # The shared refill and the CUDA 2B stop leave the Vulkan 2B window alone.
        change("shared_8b", 200, 209)
        nodes = change("nvidia_cuda_2b", 0)
        self.assertEqual(bounds(nodes["nvidia_vulkan_2b"]), ("500", "500"))
        before = {name: ET.tostring(node) for name, node in nodes.items()}
        nodes = change("nvidia_vulkan_2b", 0)
        self.assertEqual(bounds(nodes["nvidia_vulkan_2b"]), ("2", "1"))
        for name, node in nodes.items():
            if name != "nvidia_vulkan_2b":
                self.assertEqual(ET.tostring(node), before[name], name)
        result = subprocess.run(["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", r"""
require $argv[1];
$xml = file_get_contents($argv[2]);
foreach ([["nvidia_vulkan_2b", 500, 501], ["nvidia_vulkan_2b", 1, 1]] as $bad) {
    $refused = false;
    try { native_qwen_cohort_xml($xml, ...$bad); } catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
$wu = (object)["batch"=>2,"rsc_disk_bound"=>12884901888,"min_quorum"=>2,
    "target_nresults"=>2,"canonical_resultid"=>0,"error_mask"=>0];
$results = [(object)["server_state"=>2,"sent_time"=>0],(object)["server_state"=>2,"sent_time"=>0]];
native_qwen_cohort_validate($wu, $results, "nvidia_vulkan_2b");
foreach ([["batch"=>8,"rsc_disk_bound"=>19327352832], ["batch"=>8], ["rsc_disk_bound"=>19327352832]] as $change) {
    $bad = clone $wu;
    foreach ($change as $key => $value) $bad->$key = $value;
    $refused = false;
    try { native_qwen_cohort_validate($bad, $results, "nvidia_vulkan_2b"); } catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
""", str(helper), str(self.source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_six_gb_cli_requires_fresh_pair_and_admission_deadline(self):
        (self.root / "config.xml").write_text("<boinc><config><one_result_per_host_per_wu/></config></boinc>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        base = ["php", str(helper), "--project", str(self.root),
                "--plan-class", "nvidia_vulkan_6gb_8b", "--workunit", "300", "--apply"]
        original = self.target.read_bytes()
        for extra in ([], ["--fresh-pair"], ["--admit-until", "2147483647"],
                      ["--fresh-pair", "--admit-until", "2147483647", "--workunit-end", "301"],
                      ["--general"]):
            with self.subTest(extra=extra):
                result = subprocess.run(base + extra, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.target.read_bytes(), original)
                self.assertFalse((self.root / ".native-qwen-cohort.lock").exists())

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_six_gb_general_admission_needs_capped_scheduler_survives_restart_and_stop_closes_it(self):
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        base = ["php", str(helper), "--project", str(self.root)]
        command = base + ["--plan-class", "nvidia_vulkan_6gb_8b", "--general"]
        bounds = lambda node: (node.findtext("min_wu_id"), node.findtext("max_wu_id"))
        original = self.target.read_bytes()
        # Stock BOINC skips <max_gpu_ram_mb>: without the patched scheduler binary nothing opens.
        (self.root / "cgi-bin").mkdir()
        for scheduler in (None, b"stock scheduler without the cap"):
            with self.subTest(scheduler=scheduler):
                if scheduler is not None:
                    (self.root / "cgi-bin/cgi").write_bytes(scheduler)
                refused = subprocess.run(command + ["--apply"], text=True, capture_output=True)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("max_gpu_ram_mb", refused.stderr)
                self.assertEqual(self.target.read_bytes(), original)
                self.assertFalse((self.root / "ops-issue-559").exists())
        (self.root / "cgi-bin/cgi").write_bytes(b"\0parse_double max_gpu_ram_mb\0")
        # A patched scheduler with a policy not yet refreshed (no ceiling, or another value):
        # opening would make every 7 GB card eligible, so nothing opens.
        for ceiling in (None, "8000"):
            with self.subTest(ceiling=ceiling):
                text = original.decode()
                start = text.index("<name>nvidia_vulkan_6gb_8b</name>")
                cap = text.index("<max_gpu_ram_mb>6999</max_gpu_ram_mb>", start)
                replacement = "" if ceiling is None else f"<max_gpu_ram_mb>{ceiling}</max_gpu_ram_mb>"
                self.target.write_text(text[:cap] + replacement
                                       + text[cap + len("<max_gpu_ram_mb>6999</max_gpu_ram_mb>"):])
                stale_policy = self.target.read_bytes()
                refused = subprocess.run(command + ["--apply"], text=True, capture_output=True)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("exactly one max_gpu_ram_mb of 6999", refused.stderr)
                self.assertEqual(self.target.read_bytes(), stale_policy)
        self.target.write_bytes(original)
        # Preview first; its digest guards the apply.
        preview = json.loads(subprocess.run(command, text=True, capture_output=True, check=True).stdout)
        self.assertEqual(preview["admission_mode"], "general")
        self.assertEqual(preview["general_admission"], ["nvidia_vulkan_6gb_8b"])
        self.assertEqual(self.target.read_bytes(), original)
        stale = subprocess.run(command + ["--expected-policy-sha256", "0" * 64, "--apply"],
                               text=True, capture_output=True)
        self.assertIn("Policy changed since reviewed preview", stale.stderr)
        subprocess.run(command + ["--expected-policy-sha256", preview["before_sha256"], "--apply"],
                       text=True, capture_output=True, check=True)
        opened = self.target.read_bytes()
        self.assertEqual(hashlib.sha256(opened).hexdigest(), preview["after_sha256"])
        _, old = POLICY.parse_policy(original)
        _, new = POLICY.parse_policy(opened)
        def fields(node):
            return [(c.tag, (c.text or "").strip()) for c in node if isinstance(c.tag, str)]
        for name, node in old.items():
            if name != "nvidia_vulkan_6gb_8b":
                self.assertEqual(fields(node), fields(new[name]), name)
        small = new["nvidia_vulkan_6gb_8b"]
        self.assertEqual(fields(small), [f for f in fields(old["nvidia_vulkan_6gb_8b"])
                                         if f[0] not in ("min_wu_id", "max_wu_id")])
        self.assertEqual((small.findtext("min_gpu_ram_mb"), small.findtext("max_gpu_ram_mb")), ("5500", "6999"))
        self.assertIn(POLICY.NVIDIA_6GB_GENERAL_MARKER, opened.decode())
        # Idempotent, and a restart keeps it exactly as it keeps the other general admissions.
        subprocess.run(command + ["--apply"], text=True, capture_output=True, check=True)
        self.assertEqual(self.target.read_bytes(), opened)
        POLICY.refresh(self.source, self.target)
        self.assertFalse(POLICY.refresh(self.source, self.target))
        _, restarted = POLICY.parse_policy(self.target.read_bytes())
        self.assertEqual(bounds(restarted["nvidia_vulkan_6gb_8b"]), (None, None))
        self.assertEqual(fields(restarted["nvidia_vulkan_6gb_8b"]), fields(small))
        self.assertIn(POLICY.NVIDIA_6GB_GENERAL_MARKER, self.target.read_text())
        # Independent of NVIDIA's: other classes' windows, NVIDIA general admission and the default
        # operator stop all leave it open.
        for step in (["--plan-class", "shared_8b", "--workunit", "200", "--workunit-end", "209"],
                     ["--plan-class", "nvidia_vulkan_8b", "--general"], ["--stop"],
                     ["--plan-class", "nvidia_vulkan_8b", "--stop"]):
            with self.subTest(step=step):
                xml = self.target.read_text()
                php = f"require {json.dumps(str(helper))}; echo " + (
                    f"native_qwen_general_xml({json.dumps(xml)}, 'nvidia_vulkan_8b');" if "--general" in step
                    else f"native_qwen_cohort_xml({json.dumps(xml)}, "
                         + (f"'shared_8b', 200, 209);" if "shared_8b" in step
                            else f"{json.dumps(step[1]) if len(step) > 1 else json.dumps('nvidia_cuda_2b')}, 0);"))
                self.target.write_text(subprocess.run(["php", "-r", php], text=True, capture_output=True,
                                                      check=True).stdout)
                POLICY.refresh(self.source, self.target)
                node = ET.parse(self.target).find("plan_class[name='nvidia_vulkan_6gb_8b']")
                self.assertEqual(bounds(node), (None, None))
                self.assertIn(POLICY.NVIDIA_6GB_GENERAL_MARKER, self.target.read_text())
        # Its own stop closes it, and a restart keeps it closed.
        subprocess.run(base + ["--plan-class", "nvidia_vulkan_6gb_8b", "--stop", "--apply"],
                       text=True, capture_output=True, check=True)
        POLICY.refresh(self.source, self.target)
        node = ET.parse(self.target).find("plan_class[name='nvidia_vulkan_6gb_8b']")
        self.assertEqual(bounds(node), ("2", "1"))
        self.assertNotIn(POLICY.NVIDIA_6GB_GENERAL_MARKER, self.target.read_text())
        self.assertFalse(POLICY.refresh(self.source, self.target))
        # --keep-general stays NVIDIA/Intel-only.
        refused = subprocess.run(base + ["--plan-class", "nvidia_vulkan_6gb_8b", "--stop", "--keep-general"],
                                 text=True, capture_output=True)
        self.assertIn("usage:", refused.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_six_gb_general_promotes_only_from_closed_or_one_workunit(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        def general(low, high):
            root = ET.fromstring(self.source.read_bytes())
            node = root.find("plan_class[name='nvidia_vulkan_6gb_8b']")
            node.find("min_wu_id").text, node.find("max_wu_id").text = low, high
            return subprocess.run(["php", "-r", f"require {json.dumps(str(helper))}; echo native_qwen_general_xml("
                                   + json.dumps(ET.tostring(root, encoding="unicode"))
                                   + ", 'nvidia_vulkan_6gb_8b');"], text=True, capture_output=True)
        for low, high in (("2", "1"), ("300", "300")):
            with self.subTest(bounds=(low, high)):
                result = general(low, high)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(POLICY.NVIDIA_6GB_GENERAL_MARKER, result.stdout)
        for low, high in (("300", "301"), ("1", "1"), ("0", "0")):
            with self.subTest(bounds=(low, high)):
                self.assertIn("Invalid nvidia_vulkan_6gb_8b admission state", general(low, high).stdout
                              + general(low, high).stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_cuda_general_admission_opens_from_a_range_survives_restart_and_has_its_own_stop(self):
        (self.root / "config.xml").write_text("<boinc/>")
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        base = ["php", str(helper), "--project", str(self.root)]
        def run(*arguments):
            return subprocess.run([*base, *arguments, "--apply"], text=True, capture_output=True, check=True)
        def bounds(name):
            node = ET.parse(self.target).find(f"plan_class[name='{name}']")
            return node.findtext("min_wu_id"), node.findtext("max_wu_id")
        run("--plan-class", "nvidia_vulkan_8b", "--general")
        # Keep comments: Vulkan's marker is one.
        root = ET.parse(self.target, ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
        node = root.find("plan_class[name='nvidia_cuda_8b']")
        node.find("min_wu_id").text, node.find("max_wu_id").text = "300", "309"
        root.write(self.target)
        # A restart keeps the ten-workunit window of the first volunteer units.
        POLICY.refresh(self.source, self.target)
        self.assertEqual(bounds("nvidia_cuda_8b"), ("300", "309"))
        opened = json.loads(run("--plan-class", "nvidia_cuda_8b", "--general").stdout)
        self.assertEqual(sorted(opened["general_admission"]), ["nvidia_cuda_8b", "nvidia_vulkan_8b"])
        self.assertEqual(bounds("nvidia_vulkan_8b"), (None, None))
        POLICY.refresh(self.source, self.target)
        self.assertEqual(bounds("nvidia_cuda_8b"), (None, None))
        self.assertIn(POLICY.NVIDIA_CUDA_GENERAL_MARKER, self.target.read_text())
        # The shared stop closes Vulkan and leaves CUDA; CUDA's own stop leaves Vulkan.
        run("--stop")
        self.assertEqual(bounds("nvidia_vulkan_8b"), ("2", "1"))
        self.assertEqual(bounds("nvidia_cuda_8b"), (None, None))
        run("--plan-class", "nvidia_vulkan_8b", "--general")
        run("--plan-class", "nvidia_cuda_8b", "--stop")
        POLICY.refresh(self.source, self.target)
        self.assertEqual(bounds("nvidia_cuda_8b"), ("2", "1"))
        self.assertEqual(bounds("nvidia_vulkan_8b"), (None, None))
        self.assertNotIn(POLICY.NVIDIA_CUDA_GENERAL_MARKER, self.target.read_text())

    def test_every_general_marker_matches_between_the_tool_and_the_refresh(self):
        helper = (ROOT / "boinc/scripts/native-qwen-cohort.php").read_text()
        for name, marker in POLICY.GENERAL_MARKERS.items():
            self.assertIn(f'= "{marker}";', helper)
            self.assertIn(name, POLICY.COHORT_CLASSES)
            self.assertIn(name, POLICY.GENERAL_LABELS)

    def test_six_gb_general_marker_malformed_states_fail_closed(self):
        for count, bounds in ((1, ("2", "1")), (2, None), (1, ("300", None))):
            with self.subTest(markers=count, bounds=bounds):
                root = ET.fromstring(self.source.read_bytes())
                node = root.find("plan_class[name='nvidia_vulkan_6gb_8b']")
                for tag in ("min_wu_id", "max_wu_id"):
                    node.remove(node.find(tag))
                for _ in range(count):
                    node.append(ET.Comment(POLICY.NVIDIA_6GB_GENERAL_MARKER))
                if bounds:
                    for tag, value in zip(("min_wu_id", "max_wu_id"), bounds):
                        if value is not None:
                            ET.SubElement(node, tag).text = value
                self.target.write_bytes(ET.tostring(root))
                before = self.target.read_bytes()
                with self.assertRaisesRegex(ValueError, "explicit NVIDIA 6 GB general"):
                    POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), before)

    def test_failed_replace_retains_original_and_cleans_only_owned_staging(self):
        before = self.target.read_bytes()
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with patch.object(POLICY.os, operation, side_effect=OSError("operation rejected")):
                    with self.assertRaises(OSError):
                        POLICY.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), before)
                self.assertEqual(list(self.root.glob(".usnm-plan-policy-*")), [])

    def test_symlinked_policy_or_lock_is_rejected(self):
        other = self.root / "other"
        other.write_bytes(b"not ours")
        self.target.unlink()
        self.target.symlink_to(other)
        with self.assertRaises(ValueError):
            POLICY.refresh(self.source, self.target)
        self.target.unlink()
        self.target.write_bytes(self.source.read_bytes())
        (self.root / ".native-qwen-cohort.lock").symlink_to(other)
        with self.assertRaises(ValueError):
            POLICY.refresh(self.source, self.target)
        self.assertEqual(other.read_bytes(), b"not ours")

    def test_startup_uses_policy_refresh_before_serving(self):
        image = (ROOT / "boinc/images/server/Containerfile").read_text()
        entry = (ROOT / "boinc/images/server/entrypoint.sh").read_text()
        self.assertIn("images/server/refresh-plan-policy.py", image)
        project_tree = entry[entry.index("project_tree() {"):entry.index("serve() {")]
        self.assertIn('"$TEMPLATES/refresh-plan-policy.py"', project_tree)
        self.assertNotIn('cp "$TEMPLATES/plan_class_spec.xml"', project_tree)


class SchedulerRefresh(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix=".qwen-scheduler-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.source = self.root / "image-cgi"
        self.target = self.root / "project-cgi"
        self.source.write_bytes(b"reviewed scheduler batch and cohort gates\n")
        self.source.chmod(0o755)
        self.target.write_bytes(b"old scheduler\n")

    def test_replacement_preserves_inflight_bytes_and_is_idempotent(self):
        with self.target.open("rb") as inflight:
            self.assertTrue(REFRESH.refresh(self.source, self.target))
            self.assertEqual(inflight.read(), b"old scheduler\n")
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertTrue(self.target.stat().st_mode & 0o111)
        inode = self.target.stat().st_ino
        self.assertFalse(REFRESH.refresh(self.source, self.target))
        self.assertEqual(self.target.stat().st_ino, inode)
        self.assertEqual(list(self.root.glob(".usnm-scheduler-*")), [])

    def test_failed_replacement_preserves_original_and_cleans_owned_staging(self):
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with patch.object(REFRESH.os, operation, side_effect=OSError("operation rejected")):
                    with self.assertRaises(OSError):
                        REFRESH.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), b"old scheduler\n")
                self.assertEqual(list(self.root.glob(".usnm-scheduler-*")), [])

    def test_staging_collision_never_deletes_another_file(self):
        occupied = self.root / ".usnm-scheduler-occupied"
        occupied.write_bytes(b"not ours")
        with patch.object(REFRESH.uuid, "uuid4") as uuid4:
            uuid4.return_value.hex = "occupied"
            with self.assertRaises(FileExistsError):
                REFRESH.refresh(self.source, self.target)
        self.assertEqual(occupied.read_bytes(), b"not ours")
        self.assertEqual(self.target.read_bytes(), b"old scheduler\n")

    def test_matching_bytes_with_missing_execute_permission_are_repaired(self):
        self.target.write_bytes(self.source.read_bytes())
        self.target.chmod(0o644)
        self.assertTrue(REFRESH.refresh(self.source, self.target))
        self.assertTrue(self.target.stat().st_mode & 0o111)

    def test_missing_empty_or_nonexecutable_source_fails_closed(self):
        for bad in ("missing", "empty", "nonexecutable"):
            with self.subTest(source=bad):
                if bad == "missing":
                    self.source.unlink()
                else:
                    self.source.write_bytes(b"" if bad == "empty" else b"not executable")
                    self.source.chmod(0o755 if bad == "empty" else 0o644)
                with self.assertRaises(ValueError):
                    REFRESH.refresh(self.source, self.target)
                self.assertEqual(self.target.read_bytes(), b"old scheduler\n")

    def test_startup_refreshes_before_serving_and_image_contains_helper(self):
        image = (ROOT / "boinc/images/server/Containerfile").read_text()
        entry = (ROOT / "boinc/images/server/entrypoint.sh").read_text()
        self.assertIn("images/server/refresh-scheduler.py", image)
        self.assertIn('"$TEMPLATES/refresh-scheduler.py" --source "$BOINC_SRC/sched/cgi" --target "$PROJ/cgi-bin/cgi"', entry)
        # The feeder computes have_apps_for_proc_type (the Intel GPU patch, #736).
        self.assertIn('"$TEMPLATES/refresh-scheduler.py" --source "$BOINC_SRC/sched/feeder" --target "$PROJ/bin/feeder" ||', entry)
        self.assertLess(entry.index("  project_tree\n"), entry.index("exec /usr/bin/supervisord"))


class CanaryPreferences(unittest.TestCase):
    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_operator_db_context_can_stay_off_the_shared_project(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        plans = ROOT / "boinc/project/plan_class_spec.xml"
        with tempfile.TemporaryDirectory(prefix=".qwen-db-context-") as folder:
            shared = Path(folder, "shared")
            private = Path(folder, "private")
            shared.mkdir()
            private.mkdir()
            (private / "config.xml").write_text("<boinc/>")
            original = plans.read_text().replace("<min_wu_id>2</min_wu_id>",
                                                 "<min_wu_id>100</min_wu_id>")
            policy = shared / "plan_class_spec.xml"
            policy.write_text(original)
            args = ["php", str(helper), "--project", str(shared), "--stop", "--apply"]
            missing = subprocess.run(args, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertEqual(policy.read_text(), original)
            result = subprocess.run(args + ["--db-project", str(private)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotEqual(policy.read_text(), original)
            self.assertFalse((shared / "config.xml").exists())
            self.assertFalse((private / "plan_class_spec.xml").exists())
            self.assertEqual(len(list((shared / "ops-issue-559/native-cohort").glob("*.json"))), 1)
            (shared / "config.xml").write_text("<boinc/>")
            legacy = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(legacy.returncode, 0, legacy.stderr)

    def test_all_shipped_user_surfaces_describe_one_project_participation_policy(self):
        for name in (
            "boinc/scripts/setup_windows_volunteer.ps1",
            "docs/boinc/volunteer/README.md",
            "boinc/project/html/user/about.php",
        ):
            with self.subTest(name=name):
                source = (ROOT / name).read_text()
                self.assertIn("production and experimental", source)
                self.assertNotIn("qwen_native_cuda_canary", source)
                self.assertIn("CPU/GPU", source)
        scheduler = (ROOT / "boinc/scripts/patch-server-apple-gpu.py").read_text()
        self.assertNotIn("qwen_native_cuda_canary", scheduler)
        for module in sorted((ROOT / "crates/usnm-qwen-app/src").glob("*.rs")):
            with self.subTest(module=module.name):
                self.assertNotIn("qwen_native_cuda_canary", module.read_text())

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_operator_cohort_has_one_exact_workunit_stop_and_durable_preview(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        plans = ROOT / "boinc/project/plan_class_spec.xml"
        with tempfile.TemporaryDirectory(prefix=".qwen-cohort-") as folder:
            result = subprocess.run(
                ["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", r"""
require $argv[1];
$xml = file_get_contents($argv[2]);
$project = $argv[3];
file_put_contents("$project/plan_class_spec.xml", $xml);
$preview = native_qwen_cohort_write($project, "nvidia_cuda_2b", 100, false);
assert(file_get_contents("$project/plan_class_spec.xml") === $xml);
assert(!is_dir("$project/ops-issue-559"));
$applied = native_qwen_cohort_write($project, "nvidia_cuda_2b", 100, true);
assert(is_file($applied["journal"]));
$journal = json_decode(file_get_contents($applied["journal"]), true);
assert($journal["original_xml"] === $xml);
$updated = simplexml_load_file("$project/plan_class_spec.xml");
$original = simplexml_load_string($xml);
foreach ($updated->plan_class as $node) {
    $name = (string)$node->name;
    if ($name === "nvidia_cuda_2b") {
        assert((string)$node->min_wu_id === "100" && (string)$node->max_wu_id === "100");
    } elseif (in_array($name, ["nvidia_cuda_8b", "intel_vulkan_8b"], true)) {
        assert((string)$node->min_wu_id === "2" && (string)$node->max_wu_id === "1");
    } else {
        $matching = $original->xpath("plan_class[name='$name']");
        assert($node->asXML() === $matching[0]->asXML());
    }
}
native_qwen_cohort_write($project, "nvidia_cuda_8b", 101, true);
$vulkan = native_qwen_cohort_write($project, "intel_vulkan_8b", 102, true);
$opened = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($opened->plan_class as $node) {
    $name = (string)$node->name;
    if ($name === "intel_vulkan_8b") {
        assert((string)$node->min_wu_id === "102" && (string)$node->max_wu_id === "102");
    } elseif ($name === "nvidia_cuda_8b") {
        assert((string)$node->min_wu_id === "101" && (string)$node->max_wu_id === "101");
    } elseif ($name === "nvidia_cuda_2b") {
        assert((int)$node->min_wu_id > (int)$node->max_wu_id);
    }
}
native_qwen_cohort_write($project, "nvidia_cuda_2b", 0, true);
// CUDA 8B's window is its own (#2314): the shared stop leaves it, its own stop closes it alone.
$after = simplexml_load_file("$project/plan_class_spec.xml");
assert((int)$after->xpath("plan_class[name='nvidia_cuda_8b']")[0]->min_wu_id === 101);
$range = native_qwen_cohort_write($project, "nvidia_cuda_8b", 110, true, 119);
assert($range["other_managed_class_closed"]);
$after = simplexml_load_file("$project/plan_class_spec.xml");
assert((int)$after->xpath("plan_class[name='nvidia_cuda_8b']")[0]->max_wu_id === 119);
native_qwen_cohort_write($project, "nvidia_cuda_8b", 0, true);
$closed = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($closed->plan_class as $node) {
    if (in_array((string)$node->name, ["nvidia_cuda_2b","nvidia_cuda_8b","intel_vulkan_8b"], true)) {
        assert((int)$node->min_wu_id > (int)$node->max_wu_id);
    }
}
assert(count(glob("$project/.native-qwen-cohort-*")) === 0);
$shared = native_qwen_cohort_write($project, "shared_8b", 200, true, 209);
$opened = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($opened->plan_class as $node) {
    $name = (string)$node->name;
    if (in_array($name, SHARED_QWEN_CLASSES, true)) {
        assert((int)$node->min_wu_id === 200 && (int)$node->max_wu_id === 209);
    } elseif (in_array($name, NATIVE_QWEN_CLASSES, true) || $name === "docker_nvidia_cuda_8b") {
        assert((int)$node->min_wu_id > (int)$node->max_wu_id);
        if ($name === "docker_nvidia_cuda_8b") {
            assert((int)$node->min_batch === 18 && (int)$node->max_batch === 18);
        }
    } else {
        $matching = $original->xpath("plan_class[name='$name']");
        assert($node->asXML() === $matching[0]->asXML());
    }
}
// AMD admission touches only AMD; legacy/shared commands must leave it untouched.
$beforeAmd = simplexml_load_file("$project/plan_class_spec.xml");
$amdPreview = native_qwen_cohort_write($project, "amd_vulkan_8b", 300, false);
assert(!$amdPreview["apply"]);
assert($beforeAmd->asXML() === simplexml_load_file("$project/plan_class_spec.xml")->asXML());
native_qwen_cohort_write($project, "amd_vulkan_8b", 300, true);
$withAmd = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($withAmd->plan_class as $node) {
    $name = (string)$node->name;
    if ($name === "amd_vulkan_8b") {
        assert((int)$node->min_wu_id === 300 && (int)$node->max_wu_id === 300);
    } else {
        assert($node->asXML() === $beforeAmd->xpath("plan_class[name='$name']")[0]->asXML());
    }
}
foreach (["shared_8b", "nvidia_cuda_2b"] as $legacy) {
    native_qwen_cohort_write($project, $legacy, 0, true);
    $after = simplexml_load_file("$project/plan_class_spec.xml");
    assert((int)$after->xpath("plan_class[name='amd_vulkan_8b']")[0]->min_wu_id === 300);
}
native_qwen_cohort_write($project, "shared_8b", 200, true, 209);
native_qwen_cohort_write($project, "amd_vulkan_8b", 0, true);
$after = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($after->plan_class as $node) {
    $name = (string)$node->name;
    if ($name === "amd_vulkan_8b") {
        assert((int)$node->min_wu_id === 2 && (int)$node->max_wu_id === 1);
    } else {
        assert($node->asXML() === $beforeAmd->xpath("plan_class[name='$name']")[0]->asXML());
    }
}
foreach ([["shared_8b",200,210],["shared_8b",200,199],["nvidia_cuda_8b",200,210],
          ["amd_vulkan_8b",300,301],["amd_vulkan_8b",1,1]] as $bad) {
    $refused = false;
    try { native_qwen_cohort_xml($xml, ...$bad); }
    catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
native_qwen_cohort_write($project, "shared_8b", 0, true);
$closed = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($closed->plan_class as $node) {
    if (in_array((string)$node->name, NATIVE_QWEN_CLASSES, true)) {
        assert((int)$node->min_wu_id > (int)$node->max_wu_id);
    }
}
$wu = (object)["batch"=>2,"rsc_disk_bound"=>12884901888,"min_quorum"=>2,
    "target_nresults"=>2,"canonical_resultid"=>0,"error_mask"=>0];
$results = [(object)["server_state"=>2,"sent_time"=>0],(object)["server_state"=>2,"sent_time"=>0]];
native_qwen_cohort_validate($wu, $results, "nvidia_cuda_2b");
foreach (["batch"=>12,"rsc_disk_bound"=>34359738368,"min_quorum"=>1,
    "target_nresults"=>3,"canonical_resultid"=>10,"error_mask"=>1] as $key=>$value) {
    $bad = clone $wu; $bad->$key = $value; $refused = false;
    try { native_qwen_cohort_validate($bad, $results, "nvidia_cuda_2b"); }
    catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
$results[0]->server_state = 4;
$refused = false;
try { native_qwen_cohort_validate($wu, $results, "nvidia_cuda_2b"); }
catch (RuntimeException $e) { $refused = true; }
assert($refused);
$wu->batch = 8; $wu->rsc_disk_bound = 19327352832; $results[0]->server_state = 2;
native_qwen_cohort_validate($wu, $results, "nvidia_cuda_8b");
native_qwen_cohort_validate($wu, $results, "intel_vulkan_8b");
native_qwen_cohort_validate($wu, $results, "nvidia_vulkan_8b");
$wu->transitioner_flags = 2; $wu->transition_time = 2147483647; $wu->need_validate = 0;
native_qwen_cohort_validate($wu, [], "amd_vulkan_8b");
// CUDA 8B also takes that targeted staging; no other class does.
// Its unit must be pinned to a version, which no other class may have.
$refused = false;
try { native_qwen_cohort_validate($wu, [], "nvidia_cuda_8b"); }
catch (RuntimeException $e) { $refused = true; }
assert($refused);
$wu->app_version_num = 124;
native_qwen_cohort_validate($wu, [], "nvidia_cuda_8b");
$version = fn($num, $class, $deprecated = 0, $platform = 1) => (object)["version_num"=>$num,
    "plan_class"=>$class, "deprecated"=>$deprecated, "platformid"=>$platform];
$cuda = [$version(124, "nvidia_cuda_8b"), $version(124, "nvidia_cuda_8b", 0, 2), $version(122, "nvidia_vulkan_8b")];
$newer = $version(125, "nvidia_cuda_8b");
// Loaded: with no minimum the newest of each platform and class, else every number from it up.
foreach ([[$cuda, 0], [$cuda, 106], [$cuda, 124],
          [array_merge($cuda, [$version(124, "nvidia_vulkan_8b", 1)]), 0],
          [array_merge($cuda, [$newer]), 0], [[$cuda[0], $newer], 124],
          [array_merge($cuda, [$version(124, "nvidia_vulkan_8b"), $version(125, "nvidia_vulkan_8b")]), 0]]
         as [$versions, $minimum]) {
    native_qwen_pin_validate($wu, $versions, "nvidia_cuda_8b", $minimum);
}
foreach ([[[], 0], [[$version(124, "nvidia_cuda_8b", 1)], 0], [[$version(122, "nvidia_cuda_8b")], 0],
          [array_merge($cuda, [$version(124, "nvidia_vulkan_8b")]), 0], [[$cuda[0], $newer], 0], [$cuda, 125]]
         as [$versions, $minimum]) {
    $refused = false;
    try { native_qwen_pin_validate($wu, $versions, "nvidia_cuda_8b", $minimum); }
    catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
foreach (["intel_vulkan_8b", "nvidia_vulkan_8b"] as $class) {
    $refused = false;
    try { native_qwen_cohort_validate($wu, [], $class); }
    catch (RuntimeException $e) { $refused = true; }
    assert($refused);
}
$refused = false;
try { native_qwen_cohort_validate($wu, $results, "amd_vulkan_8b"); }
catch (RuntimeException $e) { $refused = true; }
assert($refused);
foreach (["batch"=>2,"rsc_disk_bound"=>12884901888,"min_quorum"=>1,
    "target_nresults"=>3,"canonical_resultid"=>10,"error_mask"=>1,
    "transitioner_flags"=>0,"transition_time"=>1,"need_validate"=>1] as $key=>$value) {
    $bad = clone $wu; $bad->$key = $value;
    foreach (["amd_vulkan_8b", "nvidia_cuda_8b"] as $class) {
        $refused = false;
        try { native_qwen_cohort_validate($bad, [], $class); }
        catch (RuntimeException $e) { $refused = true; }
        assert($refused);
    }
}
foreach ($results as $row) $row->sent_time = 1;
$refused = false;
try { native_qwen_cohort_validate($wu, $results, "nvidia_cuda_8b"); }
catch (RuntimeException $e) { $refused = true; }
assert($refused);
""", str(helper), str(plans), folder],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_amd_ordinary_canary_is_explicit_and_keeps_the_staged_default(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        plans = ROOT / "boinc/project/plan_class_spec.xml"
        with tempfile.TemporaryDirectory(prefix=".qwen-cohort-") as folder:
            result = subprocess.run(
                ["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", r"""
require $argv[1];
function refused($call) { try { $call(); } catch (RuntimeException $e) { return true; } return false; }
$wu = (object)["batch"=>8,"rsc_disk_bound"=>19327352832,"min_quorum"=>2,"target_nresults"=>2,
    "canonical_resultid"=>0,"error_mask"=>0,"transitioner_flags"=>0,"need_validate"=>0,"app_version_num"=>0];
$results = [(object)["server_state"=>2,"sent_time"=>0],(object)["server_state"=>2,"sent_time"=>0]];
// The default AMD window still requires a staged workunit without results.
assert(refused(fn() => native_qwen_cohort_validate($wu, $results, "amd_vulkan_8b")));
native_qwen_cohort_validate($wu, $results, "amd_vulkan_8b", true, 0);
$staged = clone $wu; $staged->transitioner_flags = 2; $staged->transition_time = 2147483647;
assert(refused(fn() => native_qwen_cohort_validate($staged, [], "amd_vulkan_8b", true, 0)));
assert(refused(fn() => native_qwen_cohort_validate($wu, $results, "amd_vulkan_8b", true, 1)));
assert(refused(fn() => native_qwen_cohort_validate($wu, [$results[0]], "amd_vulkan_8b", true, 0)));
foreach (["batch"=>2,"rsc_disk_bound"=>12884901888,"min_quorum"=>1,"target_nresults"=>3,
    "canonical_resultid"=>10,"error_mask"=>1,"transitioner_flags"=>2,"need_validate"=>1,
    "app_version_num"=>110] as $key=>$value) {
    $bad = clone $wu; $bad->$key = $value;
    assert(refused(fn() => native_qwen_cohort_validate($bad, $results, "amd_vulkan_8b", true, 0)));
}
$sent = [(object)["server_state"=>4,"sent_time"=>1], $results[1]];
assert(refused(fn() => native_qwen_cohort_validate($wu, $sent, "amd_vulkan_8b", true, 0)));
assert(refused(fn() => native_qwen_cohort_validate($wu, $results, "nvidia_vulkan_8b", true, 0)));
$project = $argv[3];
$xml = file_get_contents($argv[2]);
file_put_contents("$project/plan_class_spec.xml", $xml);
foreach ([["nvidia_vulkan_8b",300,300,false],["amd_vulkan_8b",300,301,false],
          ["amd_vulkan_8b",0,null,false],["amd_vulkan_8b",0,0,true]] as [$class,$id,$last,$general]) {
    assert(refused(fn() => native_qwen_cohort_write($project, $class, $id, true, $last, $general, true)));
}
assert(file_get_contents("$project/plan_class_spec.xml") === $xml);
$proof = native_qwen_cohort_write($project, "amd_vulkan_8b", 300, true, null, false, true);
assert($proof["admission_mode"] === "ordinary_canary");
$after = simplexml_load_file("$project/plan_class_spec.xml");
$before = simplexml_load_string($xml);
foreach ($after->plan_class as $node) {
    $name = (string)$node->name;
    if ($name === "amd_vulkan_8b") {
        assert((string)$node->min_wu_id === "300" && (string)$node->max_wu_id === "300");
    } else {
        assert($node->asXML() === $before->xpath("plan_class[name='$name']")[0]->asXML());
    }
}
""", str(helper), str(plans), folder],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            root = Path(folder)
            shutil.rmtree(root / "ops-issue-559")
            target = root / "plan_class_spec.xml"
            (root / "config.xml").write_text("<boinc/>")
            for arguments in (
                ["--plan-class", "nvidia_vulkan_8b", "--ordinary-canary", "--workunit", "300"],
                ["--plan-class", "shared_8b", "--ordinary-canary", "--workunit", "300"],
                ["--plan-class", "amd_vulkan_8b", "--ordinary-canary"],
                ["--plan-class", "amd_vulkan_8b", "--ordinary-canary", "--stop"],
                ["--plan-class", "amd_vulkan_8b", "--ordinary-canary", "--general"],
                ["--plan-class", "amd_vulkan_8b", "--ordinary-canary", "--workunit", "300",
                 "--workunit-end", "301"],
            ):
                with self.subTest(arguments=arguments):
                    before = target.read_bytes()
                    result = subprocess.run(["php", str(helper), "--project", str(root),
                                             *arguments, "--apply"], text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("usage:", result.stderr)
                    self.assertEqual(target.read_bytes(), before)
                    self.assertFalse((root / "ops-issue-559").exists())

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_a_window_admits_only_workunits_the_class_can_be_sent(self):
        # #2173: Intel, AMD and Apple keep max_batch 8 until their 1.21 qualifies, so a batch-9
        # (capped full-resolution) workunit is refused for them, and for shared_8b, which opens
        # Intel too; NVIDIA takes both batches.
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        plans = ROOT / "boinc/project/plan_class_spec.xml"
        result = subprocess.run(
            ["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", r"""
require $argv[1];
$xml = file_get_contents($argv[2]);
function refused($call) { try { $call(); } catch (RuntimeException $e) { return true; } return false; }
assert(native_qwen_class_batches($xml, "nvidia_vulkan_8b") === [8, 9]);
assert(native_qwen_class_batches($xml, "intel_vulkan_8b") === [8, 9]);
foreach ([8, 9] as $batch) native_qwen_live_batch_validate($xml, "nvidia_vulkan_8b", $batch);
foreach (["intel_vulkan_8b", "apple_gpu_8b", "amd_vulkan_8b", "shared_8b"] as $class) {
    foreach ([8, 9] as $batch) native_qwen_live_batch_validate($xml, $class, $batch);
}
foreach (["nvidia_vulkan_6gb_8b"] as $class) {
    assert(refused(fn() => native_qwen_live_batch_validate($xml, $class, 9)));
}
assert(refused(fn() => native_qwen_class_batches($xml, "no_such_class")));
assert(refused(fn() => native_qwen_class_batches("<not xml", "nvidia_vulkan_8b")));
echo "ok";
""", str(helper), str(plans)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, "ok"), result.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_tiebreaker_admits_only_the_unsent_replica_of_an_inconclusive_quorum(self):
        helper = ROOT / "boinc/scripts/native-qwen-cohort.php"
        plans = ROOT / "boinc/project/plan_class_spec.xml"
        with tempfile.TemporaryDirectory(prefix=".qwen-cohort-") as folder:
            result = subprocess.run(
                ["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", r"""
require $argv[1];
function refused($call) { try { $call(); } catch (RuntimeException $e) { return true; } return false; }
$wu = (object)["batch"=>8,"rsc_disk_bound"=>19327352832,"min_quorum"=>2,"target_nresults"=>3,
    "canonical_resultid"=>0,"error_mask"=>0,"transitioner_flags"=>0,"need_validate"=>0,"app_version_num"=>0];
$done = (object)["server_state"=>5,"sent_time"=>1,"outcome"=>1,"validate_state"=>4];
$unsent = (object)["server_state"=>2,"sent_time"=>0,"outcome"=>0,"validate_state"=>0];
$results = [$done, clone $done, $unsent];
foreach (["intel_vulkan_8b","nvidia_vulkan_8b","shared_8b"] as $class) {
    native_qwen_tiebreaker_validate($wu, $results, $class, 0);
}
// The default and ordinary modes still refuse a workunit that already has results.
assert(refused(fn() => native_qwen_cohort_validate($wu, $results, "nvidia_vulkan_8b")));
foreach (["amd_vulkan_8b","nvidia_cuda_8b","nvidia_cuda_2b"] as $class) {
    assert(refused(fn() => native_qwen_tiebreaker_validate($wu, $results, $class, 0)));
}
assert(refused(fn() => native_qwen_tiebreaker_validate($wu, $results, "intel_vulkan_8b", 1)));
foreach (["batch"=>2,"rsc_disk_bound"=>12884901888,"min_quorum"=>1,"target_nresults"=>2,
    "canonical_resultid"=>10,"error_mask"=>1,"transitioner_flags"=>2,"need_validate"=>1,
    "app_version_num"=>110] as $key=>$value) {
    $bad = clone $wu; $bad->$key = $value;
    assert(refused(fn() => native_qwen_tiebreaker_validate($bad, $results, "intel_vulkan_8b", 0)));
}
$valid = clone $done; $valid->validate_state = 1;
$errored = clone $done; $errored->outcome = 3; $errored->validate_state = 0;
$sent = clone $unsent; $sent->server_state = 4; $sent->sent_time = 1;
$pending = clone $done; $pending->validate_state = 0;
foreach ([[$done, $valid, $unsent], [$done, $errored, $unsent], [$done, clone $done, $sent],
          [$done, $pending, $unsent], [$done, $unsent], [$done, clone $done, $unsent, clone $unsent]] as $set) {
    $bad = clone $wu; $bad->target_nresults = count($set);
    assert(refused(fn() => native_qwen_tiebreaker_validate($bad, $set, "intel_vulkan_8b", 0)));
}
$project = $argv[3];
$xml = file_get_contents($argv[2]);
file_put_contents("$project/plan_class_spec.xml", $xml);
foreach ([["amd_vulkan_8b",300,300,false,false],["nvidia_cuda_8b",300,300,false,false],
          ["intel_vulkan_8b",300,301,false,false],["shared_8b",300,301,false,false],
          ["intel_vulkan_8b",0,null,false,false],["intel_vulkan_8b",300,300,false,true]] as
         [$class,$id,$last,$general,$canary]) {
    assert(refused(fn() => native_qwen_cohort_write($project, $class, $id, true, $last, $general, $canary, true)));
}
assert(file_get_contents("$project/plan_class_spec.xml") === $xml);
$proof = native_qwen_cohort_write($project, "intel_vulkan_8b", 300, true, null, false, false, true);
assert($proof["admission_mode"] === "tiebreaker" && $proof["other_managed_class_closed"]);
$after = simplexml_load_file("$project/plan_class_spec.xml");
foreach ($after->plan_class as $node) {
    if ((string)$node->name === "intel_vulkan_8b") {
        assert((string)$node->min_wu_id === "300" && (string)$node->max_wu_id === "300");
    }
}
""", str(helper), str(plans), folder],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            root = Path(folder)
            shutil.rmtree(root / "ops-issue-559")
            target = root / "plan_class_spec.xml"
            empty = "<boinc><config/></boinc>"
            for config, arguments, message in (
                (empty, ["--plan-class", "amd_vulkan_8b", "--tiebreaker", "--workunit", "300"], "usage:"),
                (empty, ["--plan-class", "nvidia_cuda_8b", "--tiebreaker", "--workunit", "300"], "usage:"),
                (empty, ["--plan-class", "shared_8b", "--tiebreaker", "--workunit", "300",
                  "--workunit-end", "301"], "usage:"),
                (empty, ["--plan-class", "intel_vulkan_8b", "--tiebreaker"], "usage:"),
                (empty, ["--plan-class", "intel_vulkan_8b", "--tiebreaker", "--stop"], "usage:"),
                (empty, ["--plan-class", "nvidia_vulkan_8b", "--tiebreaker", "--general"], "usage:"),
                (empty, ["--plan-class", "intel_vulkan_8b", "--tiebreaker", "--ordinary-canary",
                  "--workunit", "300"], "usage:"),
                # Distinct-host replication is the scheduler's; without it the mode refuses.
                *((setting, ["--plan-class", "intel_vulkan_8b", "--tiebreaker", "--workunit", "300"],
                   "one_result_per_host_per_wu") for setting in (
                    empty, *(f"<boinc><config><one_result_per_host_per_wu>{value}"
                             "</one_result_per_host_per_wu></config></boinc>"
                             for value in ("0", "", "<![CDATA[]]>", "<![CDATA[1]]>", "<disabled/>")),
                    "<boinc><one_result_per_host_per_wu/><config/></boinc>",
                    "<boinc><config><one_result_per_host_per_wu/><one_result_per_host_per_wu/>"
                    "</config></boinc>",
                    "<boinc><config><one_result_per_host_per_wu>&#49;</one_result_per_host_per_wu>"
                    "</config></boinc>",
                    "<boinc><config/><config><one_result_per_host_per_wu/></config></boinc>")),
            ):
                with self.subTest(config=config, arguments=arguments):
                    (root / "config.xml").write_text(config)
                    before = target.read_bytes()
                    result = subprocess.run(["php", str(helper), "--project", str(root),
                                             *arguments, "--apply"], text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertEqual(target.read_bytes(), before)
                    self.assertFalse((root / "ops-issue-559").exists())
            # An enabled flag passes the config check; the fixture has no database to read.
            for setting in ("<one_result_per_host_per_wu/>",
                            "<one_result_per_host_per_wu> 1 </one_result_per_host_per_wu>"):
                (root / "config.xml").write_text(f"<boinc><config>{setting}</config></boinc>")
                result = subprocess.run(["php", str(helper), "--project", str(root), "--plan-class",
                                         "intel_vulkan_8b", "--tiebreaker", "--workunit", "300"],
                                        text=True, capture_output=True)
                self.assertNotIn("one_result_per_host_per_wu", result.stderr + result.stdout)
            # A private --db-project copy cannot stand in for the live scheduler config.
            private = root / "private"
            private.mkdir()
            (private / "config.xml").write_text("<boinc><config><one_result_per_host_per_wu/></config></boinc>")
            (root / "config.xml").write_text(empty)
            before = target.read_bytes()
            result = subprocess.run(["php", str(helper), "--project", str(root), "--db-project", str(private),
                                     "--plan-class", "intel_vulkan_8b", "--tiebreaker", "--workunit", "300",
                                     "--apply"], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("one_result_per_host_per_wu", result.stderr)
            self.assertEqual(target.read_bytes(), before)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell required")
    def test_windows_checksum_append_is_portable_ascii_lf(self):
        workflow = (ROOT / ".github/workflows/boinc-quality-native.yml").read_text()
        append = next(line.strip() for line in workflow.splitlines()
                      if "[IO.File]::AppendAllText" in line)
        with tempfile.TemporaryDirectory(prefix=".qwen-sha-test-") as folder:
            root = Path(folder)
            literal = str(root).replace("'", "''")
            script = f"$out='{literal}'; $hash='{'a' * 64}'; $name='msvcp140.dll';\n{append}"
            result = subprocess.run(["pwsh", "-NoProfile", "-Command", script],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / "SHA256SUMS").read_bytes(),
                             b"a" * 64 + b"  msvcp140.dll\n")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell required")
    def test_windows_crt_workflow_enumerates_directory_contents_not_wildcard_entry(self):
        workflow = (ROOT / ".github/workflows/boinc-quality-native.yml").read_text()
        enumeration = "$crt = " + workflow.split("          $crt = ", 1)[1].split(
            "          foreach ($required", 1
        )[0]
        with tempfile.TemporaryDirectory(prefix=".qwen-crt-test-") as folder:
            root = Path(folder)
            crt = root / "x64/Microsoft.VC143.CRT"
            crt.mkdir(parents=True)
            for name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
                (crt / name).write_bytes(b"fixture-not-a-runtime")
            literal = str(root).replace("'", "''")
            script = (
                "$ErrorActionPreference='Stop'; "
                f"$redist=[pscustomobject]@{{FullName='{literal}'}};\n"
                + enumeration
                + "\nif ($files.Count -ne 3) { throw 'CRT enumeration failed' }\n"
            )
            result = subprocess.run(["pwsh", "-NoProfile", "-Command", script],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_stock_extension_is_exact_and_fails_closed_on_upstream_change(self):
        names = ("default", "parse", "edit", "parse_form", "show")
        source = "\n".join(f"function project_specific_prefs_{name}() {{}}" for name in names)
        extended = MODULE.extend_stock(source)
        for name in names:
            self.assertIn(f"function usnm_stock_prefs_{name}()", extended)
        with self.assertRaises(ValueError):
            MODULE.extend_stock(source.replace("project_specific_prefs_edit", "upstream_changed"))
        with self.assertRaises(ValueError):
            MODULE.extend_stock(source + "\nfunction project_specific_prefs_show() {}")

    @unittest.skipUnless(shutil.which("php"), "PHP unavailable")
    def test_project_participation_ignores_legacy_flags_and_preserves_stock(self):
        with tempfile.TemporaryDirectory(prefix=".qwen-canary-test-") as folder:
            folder = Path(folder)
            shutil.copyfile(
                ROOT / "boinc/project/html/project/project_specific_prefs.inc",
                folder / "project_specific_prefs.inc",
            )
            (folder / "usnm_stats_consent.inc").write_text("<?php\nfunction usnm_stats_consent_page() {}\n")
            (folder / "usnm_stock_prefs.inc").write_text("""<?php
function usnm_stock_prefs_default() { return "<max_jobs>1</max_jobs>"; }
function usnm_stock_prefs_parse($xml) { return (object)["max_jobs"=>1]; }
function usnm_stock_prefs_parse_form(&$error) { return "<max_jobs>1</max_jobs>"; }
function usnm_stock_prefs_edit($prefs, $error) { echo "stock_edit"; }
function usnm_stock_prefs_show($prefs, $columns) { echo "stock_show"; }
function row2($label, $value) { $GLOBALS["row2_label"] = $label; echo $value; }
function row_defs($label, $key, $a, $b, $prefs) { echo $key; }
""")
            result = subprocess.run(
                ["php", "-d", "zend.assertions=1", "-d", "assert.exception=1", "-r", """
require $argv[1];
assert(str_contains(project_specific_prefs_default(), '<max_jobs>1</max_jobs>'));
assert(!str_contains(project_specific_prefs_default(), 'qwen_native_cuda_canary'));
foreach (['', '0', '1', 'true', '01', ' 1', '1 ', '2'] as $old) {
    $prefs = project_specific_prefs_parse('<qwen_native_cuda_canary>'.$old.'</qwen_native_cuda_canary>');
    assert(!isset($prefs->qwen_native_cuda_canary) && $prefs->max_jobs === 1);
}
$error = new stdClass;
foreach ([[], ['qwen_native_cuda_canary'=>'0'], ['qwen_native_cuda_canary'=>'1'], ['qwen_native_cuda_canary'=>['1']]] as $get) {
    $_GET = $get;
    assert(project_specific_prefs_parse_form($error) === '<max_jobs>1</max_jobs>');
}
ob_start(); project_specific_prefs_edit($prefs); $edit = ob_get_clean();
assert(str_contains($edit, 'stock_edit') && str_contains($edit, 'production and experimental'));
assert(!str_contains($edit, 'qwen_native_cuda_canary'));
assert(str_contains($edit, 'normal CPU/GPU choices'));
ob_start(); project_specific_prefs_show($prefs); $show = ob_get_clean();
assert($show === 'stock_show');
ob_start(); project_specific_prefs_show($prefs, true); $show = ob_get_clean();
assert($show === 'stock_show');
""", str(folder / "project_specific_prefs.inc")],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
