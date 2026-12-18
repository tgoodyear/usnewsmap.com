"""Every tracked test_*.py / *_test.py runs somewhere in CI.

scripts/ci/run-unit-tests.py runs the files under scripts/ and boinc/scripts/ and leaves some out
(EXCLUDE) for a CI step of their own. Tests elsewhere only run if a workflow or composite action
names them. A test that nothing runs passes forever and protects nothing, so this checks the whole
repository: each test file is selected by the runner, or is named by a workflow step (by path, by
`discover -s DIR`, by a pytest loop over directories, or by a Containerfile-built image the step
runs), or is listed in ALLOWED_UNRUN below with the reason it stays unrun.
"""
import importlib.util
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Archived scripts are deliberately not run (scripts/archive/README.md).
ARCHIVED = "scripts/archive/"

# Test files nothing runs today, path -> why. The list can only shrink: a file that starts to
# run, or is deleted, must be removed from it (test_allowlist_holds_only_unrun_files).
ALLOWED_UNRUN = {
    "boinc/apps/surya/test_run.py": "retired app (docs/boinc/apps/surya.md, Retirement); kept for its history",
    "boinc/scripts/native_ocr_client_test.py": "an integration harness run by hand against a stock BOINC client, not a unit test",
    "docs/reports/2026-10-language-analysis/test_audit329.py": "study code kept with its dated report",
    "docs/reports/2026-11-cherokee/scripts/test_chr_advocate_oai.py": "study code kept with its dated report",
    "docs/reports/2026-11-cherokee/scripts/test_chr_disputes_score.py": "study code kept with its dated report",
    "docs/reports/2026-11-cherokee/scripts/test_chr_letter_similarity.py": "study code kept with its dated report",
    "docs/reports/2026-12-alto-position/scripts/test_alto_position_run.py": "study code kept with its dated report",
    "ocr/script-detect/test_script_detect.py": "runs in its own podman image by hand (ocr/script-detect/README.md)",
}


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/ci" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("run-unit-tests")


def tracked_test_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    names = [n for n in out.split("\0") if n.endswith(".py")]
    return sorted(n for n in names
                  if not n.startswith(ARCHIVED)
                  and (Path(n).name.startswith("test_") or n.endswith("_test.py")) and (ROOT / n).exists())


def ci_text():
    """The workflows and composite actions, with line continuations joined."""
    paths = sorted((ROOT / ".github/workflows").glob("*.yml")) + sorted((ROOT / ".github/actions").glob("*/action.yml"))
    return re.sub(r"\\\n\s*", " ", "\n".join(p.read_text() for p in paths))


def named_directories(text):
    """Directories a step runs whole: `discover -s DIR`, `-w /repo/DIR ... discover`, pytest loops."""
    dirs = set()
    for line in text.splitlines():
        if "discover" in line:
            dirs.update(m.strip("'\"").rstrip("/") for m in re.findall(r"-s\s+(\S+)", line))
    for m in re.finditer(r"-w\s+/repo/(\S+)(?:\s+\S+)*?\s+\\?\s*-m unittest discover", text):
        dirs.add(m.group(1))
    # for d in a b c; do (cd "base/$d" && python3 -m pytest ...); done
    for m in re.finditer(r"for (\w+) in ([^;\n]+);\s*do\s*\n?([^\n]*(?:\n[^\n]*){0,2}?)done", text):
        var, names, body = m.groups()
        base = re.search(r"cd\s+\"?([^\"$\s]+)/\$" + var, body)
        if base and "pytest" in body:
            dirs.update(f"{base.group(1)}/{n}" for n in names.split())
    return dirs


def is_named(rel, text, dirs):
    if rel in text:
        return True
    # Steps with a working-directory give paths relative to it (boinc/images/...), so the
    # trailing path is what matches; a bare file name is the last resort, as image builds run
    # tests by their in-image path (python /opt/train/test_worker.py).
    name = Path(rel).name
    if re.search(r"(?<![\w.-])" + re.escape(name), text):
        return True
    parent = str(Path(rel).parent)
    return any(parent == d or parent.startswith(d + "/") for d in dirs)


class EveryTestFileRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tracked_test_files()
        run, left_out = runner.selected()
        cls.selected = {rel for rel, _ in run}
        cls.excluded = {rel for rel, _ in left_out}
        cls.text = ci_text()
        cls.dirs = named_directories(cls.text)

    def runs(self, rel):
        if rel in self.selected:
            return True
        return is_named(rel, self.text, self.dirs)

    def test_every_test_file_runs_or_says_why_not(self):
        unrun = [rel for rel in self.files if not self.runs(rel) and rel not in ALLOWED_UNRUN]
        self.assertEqual(unrun, [], "\n".join(
            f"{rel} is never run by CI. Fix it one of three ways: (1) move it under scripts/ or "
            "boinc/scripts/ so scripts/ci/run-unit-tests.py selects it; (2) add a step to a "
            "workflow in .github/workflows that names it (or its directory with `discover -s`); "
            "(3) add it to ALLOWED_UNRUN in scripts/ci/test_test_files_run.py with the reason."
            for rel in unrun))

    def test_excluded_files_are_named_by_a_workflow_step(self):
        # EXCLUDE says "a CI step of its own runs this"; check the step exists.
        lost = [rel for rel in sorted(self.excluded)
                if not rel.startswith(ARCHIVED)
                                if not is_named(rel, self.text, self.dirs)]
        self.assertEqual(lost, [], "left out of run-unit-tests.py but named by no workflow step: "
                         "add the step, or drop the EXCLUDE entry so the generic run takes it")

    def test_exclude_keys_exist(self):
        for key in runner.EXCLUDE:
            with self.subTest(key=key):
                self.assertTrue((ROOT / key).exists(), f"EXCLUDE names {key}, which is gone: remove it")

    def test_allowlist_holds_only_unrun_files(self):
        for rel, why in ALLOWED_UNRUN.items():
            with self.subTest(path=rel):
                self.assertTrue(why.strip(), "an allowed-unrun file needs a reason")
                self.assertTrue((ROOT / rel).exists(), f"{rel} is gone: remove it from ALLOWED_UNRUN")
                self.assertIn(rel, self.files, f"{rel} is not tracked: remove it from ALLOWED_UNRUN")
                self.assertFalse(self.runs(rel),
                                 f"{rel} runs now: remove it from ALLOWED_UNRUN so it cannot regress")

    def test_matching_understands_each_way_ci_names_tests(self):
        text = ('python3 -m unittest -v boinc/scripts/test_a.py\n'
                'run: python3 -m unittest discover -v -s scripts/zed -p test_b.py\n'
                'docker run -w /repo/ocr/yy --entrypoint python3 img \\\n'
                "  -m unittest discover -v -p 'test_*.py'\n"
                'for d in alpha beta; do\n  (cd "scripts/pp/$d" && python3 -m pytest -q)\ndone\n'
                'python /opt/train/test_c.py -v\n')
        dirs = named_directories(text)
        self.assertEqual(dirs, {"scripts/zed", "ocr/yy", "scripts/pp/alpha", "scripts/pp/beta"})
        for rel in ("boinc/scripts/test_a.py", "scripts/zed/test_b.py", "ocr/yy/test_x.py",
                    "scripts/pp/beta/test_y.py", "boinc/apps/train/test_c.py"):
            self.assertTrue(is_named(rel, text, dirs), rel)
        for rel in ("scripts/pp/gamma/test_y.py", "boinc/scripts/test_unrelated.py", "other/test_ab.py"):
            self.assertFalse(is_named(rel, text, dirs), rel)


if __name__ == "__main__":
    unittest.main()
