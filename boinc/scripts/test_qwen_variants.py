"""The hand-written native usnm_qwen plan class lists agree with qwen_variants.toml (#2314)."""
import ast
import json
from pathlib import Path
import re
import tomllib
import unittest
import xml.etree.ElementTree as ET

from boinc.scripts import qwen_vulkan_bundle as bundle

ROOT = Path(__file__).resolve().parents[2]
VARIANTS = ROOT / "boinc/scripts/qwen_variants.toml"
PUBLISH = ROOT / "boinc/images/appver/publish-appver.sh"
POLICY = ROOT / "boinc/images/server/refresh-plan-policy.py"
INSTALL = ROOT / "boinc/scripts/install.py"
SPEC = ROOT / "boinc/project/plan_class_spec.xml"
LOCK = ROOT / "boinc/apps/qwen/llama.lock"
CHECK = ROOT / "boinc/images/appver/check_appver.py"
APP_SOURCES = ROOT / "crates/usnm-qwen-app/src"
GPU = APP_SOURCES / "gpu.rs"
WORKFLOWS = ROOT / ".github/workflows"

BACKENDS = {"cpu", "cuda", "rocm", "metal", "vulkan"}
VENDORS = {"none", "nvidia", "amd", "intel", "apple"}
MODELS = {"8b", "2b", "x08"}
PLATFORMS = {"*", "x86_64-pc-linux-gnu", "aarch64-unknown-linux-gnu", "arm64-apple-darwin", "x86_64-apple-darwin",
             "windows_x86_64"}
BUNDLERS = {"", "build", "build-cuda", "build-windows", "build-windows-cuda", "build-macos",
            "build-cpu"}
# The platforms each bundler subcommand assembles rows for.
BUNDLER_PLATFORMS = {"build": {"x86_64-pc-linux-gnu"}, "build-cuda": {"x86_64-pc-linux-gnu"},
                     "build-windows": {"windows_x86_64"}, "build-windows-cuda": {"windows_x86_64"},
                     "build-macos": {"arm64-apple-darwin"},
                     "build-cpu": set(bundle.CPU_LAYOUTS)}
# The llama.lock assets each subcommand assembles a bundle from; build-cpu has one a platform.
BUNDLER_ASSETS = {"build": [bundle.ASSET], "build-cuda": [bundle.CUDA_ASSET, bundle.CUDA_RUNTIME_ASSET],
                  "build-windows": [bundle.WIN_ASSET],
                  "build-windows-cuda": [bundle.WIN_CUDA_ASSET, bundle.WIN_CUDA_RUNTIME_ASSET],
                  "build-macos": [bundle.MAC_ASSET]}
# The CPU class and Apple's 8B class are open to all work, so refresh-plan-policy.py leaves them alone.
POLICY_EXEMPT = {"mt", "apple_gpu_8b"}
# A quoted name in the app's sources that has the shape of a native GPU class, or is the Xiaomi CPU class.
APP_CLASS_LITERAL = re.compile(r'"(mt_x08|(?:apple_gpu|(?:nvidia|intel|amd)_(?:vulkan|cuda|rocm))_[a-z0-9_]+)"')


def rows():
    with VARIANTS.open("rb") as stream:
        return tomllib.load(stream)["variant"]


def classes():
    return {row["plan_class"] for row in rows()}


def by_class():
    return {row["plan_class"]: row for row in rows()}


def policy_value(name):
    tree = ast.parse(POLICY.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return node.value
    raise AssertionError(f"{name} not found in {POLICY.name}")


def policy_tuple(name):
    return set(ast.literal_eval(policy_value(name)))


def policy_keys(name):
    # The dicts map a class to a marker constant, so only their keys are literals.
    return {ast.literal_eval(key) for key in policy_value(name).keys}


def appver_suffix_lists():
    """check_appver.py's version directory suffix checks: (plan classes named, files the check requires)."""
    checks = []
    # Each part runs from one check's suffix tuple to the next check, so it holds that check's files only.
    for part in re.split(r"version_dir\.name\.endswith\(\(", CHECK.read_text())[1:]:
        suffixes, _, branch = part.partition("))")
        branch = branch.split("missing_extras", 1)[0]
        checks.append((set(re.findall(r'"__([a-z0-9_]+)"', suffixes)), set(re.findall(r'"([A-Za-z0-9._-]+)"', branch))))
    return checks


class VariantsTableTest(unittest.TestCase):
    def test_rows_are_well_formed_and_unique(self):
        seen = set()
        for row in rows():
            with self.subTest(row=row):
                self.assertEqual(set(row), {"plan_class", "platform", "backend", "vendor", "model", "runtime",
                                            "bundler"})
                self.assertIn(row["platform"], PLATFORMS)
                self.assertIn(row["backend"], BACKENDS)
                self.assertIn(row["vendor"], VENDORS)
                self.assertIn(row["model"], MODELS)
                self.assertIn(row["bundler"], BUNDLERS)
                self.assertEqual(row["backend"] == "cpu", row["vendor"] == "none")
                self.assertEqual(row["platform"] == "*", row["plan_class"] == "mt")
                key = (row["plan_class"], row["platform"])
                self.assertNotIn(key, seen)
                seen.add(key)

    def test_each_class_has_one_backend_vendor_and_model(self):
        by_class = {}
        for row in rows():
            by_class.setdefault(row["plan_class"], set()).add((row["backend"], row["vendor"], row["model"]))
        for name, kinds in by_class.items():
            with self.subTest(plan_class=name):
                self.assertEqual(len(kinds), 1, kinds)

    def test_class_names_carry_their_model(self):
        for row in rows():
            with self.subTest(plan_class=row["plan_class"]):
                suffix = "_x08" if row["model"] == "x08" else f"_{row['model']}"
                self.assertTrue(row["plan_class"].endswith(suffix) or row["plan_class"] == "mt")

    def test_runtime_names_are_pinned_in_llama_lock(self):
        assets = set(json.loads(LOCK.read_text())["assets"])
        for row in rows():
            for asset in row["runtime"]:
                with self.subTest(plan_class=row["plan_class"], platform=row["platform"], asset=asset):
                    self.assertIn(asset, assets)

    def test_bundled_rows_name_a_runtime_on_the_bundler_platform(self):
        for row in rows():
            if row["bundler"]:
                with self.subTest(plan_class=row["plan_class"], platform=row["platform"]):
                    self.assertIn(row["platform"], BUNDLER_PLATFORMS[row["bundler"]])
                    want = ([bundle.CPU_LAYOUTS[row["platform"]][0]] if row["bundler"] == "build-cpu"
                            else BUNDLER_ASSETS[row["bundler"]])
                    self.assertEqual(row["runtime"], want)


class HandListsAgreeTest(unittest.TestCase):
    def test_publish_appver_shell_app_case(self):
        native = PUBLISH.read_text().split("\n  native)\n", 1)[1]
        block = native.split('case "$APPVER_APP:$APPVER_PLAN_CLASS" in', 1)[1].split("esac", 1)[0]
        named = set(re.findall(r"usnm_qwen:([a-z0-9_]+)", block))
        self.assertEqual(named, classes())

    def test_publish_appver_shell_platform_case(self):
        native = PUBLISH.read_text().split("\n  native)\n", 1)[1]
        block = native.split('case "$APPVER_PLAN_CLASS:$APPVER_PLATFORM" in', 1)[1].split(")", 1)[0]
        pairs = {tuple(p.strip().split(":", 1)) for p in block.split("|")} - {("", "*")}
        self.assertEqual(pairs, {(row["plan_class"], row["platform"]) for row in rows()})

    def test_publish_appver_php_lists(self):
        text = PUBLISH.read_text()
        plans = re.search(r'in_array\(\$plan, \[(.*?)\], true\)', text, re.S).group(1)
        native = {p for p in re.findall(r'"([a-z0-9_]*)"', plans) if p and not p.startswith("docker")}
        self.assertEqual(native, classes())
        allowed = text.split('$kind === "native"', 2)[2].split(": []")[0]
        self.assertEqual(set(re.findall(r'"usnm_qwen:([a-z0-9_]+)"', allowed)), classes())

    def test_refresh_plan_policy_lists(self):
        managed = {c for c in policy_tuple("COHORT_CLASSES") | policy_tuple("XIAOMI_CLASSES")
                   if not c.startswith("docker_")}
        self.assertEqual(managed, classes() - POLICY_EXEMPT)
        self.assertEqual(policy_tuple("XIAOMI_CLASSES"), {r["plan_class"] for r in rows() if r["model"] == "x08"})

    def test_refresh_plan_policy_single_workunit_and_general_lists(self):
        cohort = {c for c in policy_tuple("COHORT_CLASSES") if not c.startswith("docker_")}
        self.assertLessEqual(cohort, classes())
        self.assertLessEqual(policy_tuple("SINGLE_WORKUNIT_CLASSES"), cohort)
        # The Xiaomi classes are never opened generally, so none has a marker.
        self.assertLessEqual(policy_keys("GENERAL_MARKERS"), cohort)
        self.assertEqual(policy_keys("GENERAL_LABELS"), policy_keys("GENERAL_MARKERS"))

    def test_check_appver_suffix_lists(self):
        table = by_class()
        amd = {c for c, row in table.items() if row["vendor"] == "amd"}
        cuda = {c for c, row in table.items() if row["backend"] == "cuda"}
        checks = appver_suffix_lists()
        for named, _ in checks:
            with self.subTest(named=sorted(named)):
                self.assertLessEqual(named, classes())
                # Each check asks for one backend's files, so one list never mixes backends.
                self.assertEqual(len({table[c]["backend"] for c in named}), 1)

        def requiring(name):
            return [named for named, files in checks if name in files]

        # Each list is read with the files its own branch requires, so two swapped lists fail: the
        # device map goes in every AMD bundle and no other, the CUDA libraries in every CUDA one.
        self.assertEqual(requiring("usnm-amd-device-map"), [amd])
        self.assertEqual(requiring("libggml-cuda.so"), [cuda])
        self.assertEqual(requiring("libcudart.so.12"), [cuda])
        self.assertEqual(requiring("ggml-cuda.dll"), [cuda])
        self.assertEqual(requiring("cudart64_12.dll"), [cuda])
        vulkan = requiring("libggml-vulkan.so")
        self.assertEqual(len(vulkan), 1)
        self.assertTrue(vulkan[0])
        self.assertEqual({table[c]["backend"] for c in vulkan[0]}, {"vulkan"})

    def test_app_names_only_classes_in_the_table(self):
        for source in sorted(APP_SOURCES.rglob("*.rs")):
            with self.subTest(source=source.name):
                self.assertLessEqual(set(APP_CLASS_LITERAL.findall(source.read_text())), classes())

    def test_app_gpu_detection_matches_the_table(self):
        text = GPU.read_text()
        table = by_class()
        constants = dict(re.findall(r'const ([A-Z0-9_]+_PLAN): &str = "([a-z0-9_]+)";', text))
        self.assertLessEqual(set(constants.values()), classes())
        amd_plan = text.split("fn amd_plan(plan: &str) -> bool {", 1)[1].split("}", 1)[0]
        self.assertEqual(set(re.findall(r'"([a-z0-9_]+)"', amd_plan)),
                         {c for c, row in table.items() if row["vendor"] == "amd"})
        # detect_gpu takes the CPU classes by name and the others by these parts of the name.
        cpu_names = text.split("fn detect_gpu(", 1)[1].split("if plan == ", 1)[1].split("{", 1)[0]
        cpu = set(re.findall(r'"([a-z0-9_]+)"', cpu_names)) | {constants[n] for n in re.findall(r"[A-Z0-9_]+_PLAN", cpu_names)}
        for part in ("vulkan", "intel", "nvidia", "apple_gpu"):
            self.assertIn(f'plan.contains("{part}")', text)
        for name, row in table.items():
            with self.subTest(plan_class=name):
                self.assertEqual(name in cpu, row["backend"] == "cpu")
                self.assertEqual("vulkan" in name, row["backend"] == "vulkan")
                self.assertEqual("apple_gpu" in name, row["backend"] == "metal")
                if row["backend"] == "vulkan" and row["vendor"] != "amd":
                    self.assertIn(row["vendor"], ("intel", "nvidia"))
                    self.assertIn(row["vendor"], name)
                    self.assertNotIn("intel" if row["vendor"] == "nvidia" else "nvidia", name)

    def test_workflow_bundles_use_the_rows_bundler(self):
        calls = []
        for workflow in sorted(WORKFLOWS.glob("*.yml")):
            for step in workflow.read_text().split("\n      - ")[1:]:
                for command in re.findall(r"qwen_vulkan_bundle\.py (build(?:-[a-z]+)*)\s", step):
                    named = re.findall(r"--plan-class ([a-z0-9_]+)", step)
                    self.assertEqual(len(named), 1, f"{workflow.name}: one {command} with one --plan-class a step")
                    calls.append((workflow.name, command, named[0]))
        self.assertTrue(calls)
        bundlers = {(row["plan_class"], row["bundler"]) for row in rows()}
        for workflow, command, plan_class in calls:
            with self.subTest(workflow=workflow, plan_class=plan_class):
                self.assertIn((plan_class, command), bundlers)

    def test_install_model_templates(self):
        tree = ast.parse(INSTALL.read_text())
        templates = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                         and any(isinstance(t, ast.Name) and t.id == "QWEN_NATIVE_MODEL_TEMPLATES"
                                 for t in node.targets))
        # mt_x08's template is the x08 one without its limits.
        self.assertEqual(templates, {r["plan_class"]: f"usnm_qwen_{r['model']}_in" for r in rows()}
                         | {"mt_x08": "usnm_qwen_x08_cpu_in"})

    def test_plan_class_spec_defines_every_class(self):
        names = {node.findtext("name") for node in ET.parse(SPEC).getroot()}
        self.assertLessEqual(classes(), names)
        self.assertEqual({n for n in names if not n.startswith("docker")}, classes())

    def test_bundler_lists_come_from_the_table(self):
        # Sets as of #2314; a change here is a change to what qwen_vulkan_bundle.py will build.
        self.assertEqual(set(bundle.PLAN_CLASSES), {"nvidia_vulkan_2b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_8b",
                                                    "intel_vulkan_8b", "amd_vulkan_8b"})
        self.assertEqual(set(bundle.WIN_PLAN_CLASSES), {"nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b",
                                                        "intel_vulkan_8b", "amd_vulkan_8b"})
        self.assertEqual(set(bundle.MAC_PLAN_CLASSES), {"apple_gpu_8b", "apple_gpu_x08"})
        self.assertEqual(set(bundle.CUDA_PLAN_CLASSES), {"nvidia_cuda_8b"})
        self.assertEqual(set(bundle.WIN_CUDA_PLAN_CLASSES), {"nvidia_cuda_8b"})
        self.assertEqual(set(bundle.CPU_PLAN_CLASSES), {"mt_x08"})
        for command, platforms in BUNDLER_PLATFORMS.items():
            with self.subTest(command=command):
                want = {r["plan_class"] for r in rows() if r["bundler"] == command}
                self.assertEqual(set(bundle._bundled(command)), want)
                self.assertEqual({r["platform"] for r in rows() if r["bundler"] == command}, platforms)


if __name__ == "__main__":
    unittest.main()
