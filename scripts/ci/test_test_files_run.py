"""Every tracked test_*.py / *_test.py runs somewhere in CI.

scripts/ci/run-unit-tests.py runs the files under scripts/ and boinc/scripts/ and leaves some out
(EXCLUDE) for a CI step of their own. Tests elsewhere only run if a workflow or composite action
runs them. A test that nothing runs passes forever and protects nothing, so this checks the whole
repository: each test file is selected by the runner, or a `run:` script runs it, or it is listed
in ALLOWED_UNRUN below with the reason it stays unrun.

A script runs a test when a Python or pytest command in it names the file's path (from the
directory the step runs in), discovers its directory with a pattern the file matches, or starts
pytest in a directory above it. Comments, step names and a matching file name elsewhere do not
count. A test run by its path inside an image needs that directory in IMAGE_DIRS.
"""
import fnmatch
import importlib.util
import re
import shutil
import subprocess
import tempfile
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
workflow = load("workflow_commands")


def tracked_test_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    names = [n for n in out.split("\0") if n.endswith(".py")]
    return sorted(n for n in names
                  if not n.startswith(ARCHIVED)
                  and (Path(n).name.startswith("test_") or n.endswith("_test.py")) and (ROOT / n).exists())


# Tests an image runs by their path inside it, in-image directory -> the directory its
# Containerfile copies them from.
IMAGE_DIRS = {"/opt/train": "boinc/apps/train"}

def is_test_name(name):
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


PYTHON = re.compile(r"python[\d.]*|pytest")
NOT_A_RUN = {"py_compile", "compileall", "pip", "install"}


def python_command(directories, words):
    """(directories, words) of the Python or pytest command these words run, or None.

    `docker run` and `podman run` count when the container's command is Python: its directory
    is the one `-w` names under the checkout's mount, and unknown without both.
    """
    if PYTHON.fullmatch(workflow.program(words)):
        return directories, words
    if workflow.program(words) in ("docker", "podman") and "run" in words:
        if not any(PYTHON.fullmatch(w.rsplit("/", 1)[-1]) for w in words[1:]):
            return None
        mount = next((m.group(1) for w in words for m in [re.match(r"\$\{?PWD\}?:(/[^:]+)", w)] if m), None)
        workdir = next((words[at + 1] for at, w in enumerate(words[:-1]) if w in ("-w", "--workdir")), None)
        if mount and workdir and workflow.inside(workdir, mount):
            return [workflow.join(".", workdir[len(mount):].lstrip("/") or ".")], words
        return [None], words
    return None


def step_runs(directory, script, image_dirs):
    """What one script runs: test file paths, (directory, pattern) unittest discoveries, and
    directories pytest collects, each a repository path."""
    files, discoveries, collected = set(), set(), set()
    for directories, words in workflow.commands(directory, script):
        found = python_command(directories, words)
        if not found or NOT_A_RUN & set(words):
            continue
        directories, words = found
        if "discover" in words:
            option = lambda flag, default: words[words.index(flag) + 1] if flag in words[:-1] else default
            start, pattern = option("-s", "."), option("-p", "test*.py")
            discoveries.update((workflow.join(d, start), pattern) for d in directories if workflow.join(d, start))
            continue
        named = [w for w in words if not re.search(r"\s", w) and is_test_name(w.rsplit("/", 1)[-1])]
        for word in named:
            image = next((d for d in image_dirs if word.startswith(d + "/")), None)
            if image:
                files.add(image_dirs[image] + word[len(image):])
            else:
                files.update(workflow.join(d, word) for d in directories if workflow.join(d, word))
        if not named and "pytest" in words:
            collected.update(d for d in directories if d)
    return files, discoveries, collected


class Named:
    """The test files the given (working directory, script) steps run."""

    def __init__(self, steps, root=ROOT, image_dirs=IMAGE_DIRS):
        self.root = root
        self.files, self.discoveries, self.collected = set(), set(), set()
        for directory, script in steps:
            files, discoveries, collected = step_runs(directory, script, image_dirs)
            self.files |= files
            self.discoveries |= discoveries
            self.collected |= collected

    def __contains__(self, rel):
        if rel in self.files:
            return True
        parent, name = rel.rsplit("/", 1) if "/" in rel else (".", rel)
        if any(workflow.inside(parent, d) for d in self.collected):
            return True
        # unittest discovery takes the start directory's matching files, and goes down only
        # through packages.
        for start, pattern in self.discoveries:
            if not fnmatch.fnmatch(name, pattern) or not workflow.inside(parent, start):
                continue
            below = [] if parent == start else (parent if start == "." else parent[len(start) + 1:]).split("/")
            if all((self.root / start / "/".join(below[:n + 1]) / "__init__.py").exists() for n in range(len(below))):
                return True
        return False


class EveryTestFileRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tracked_test_files()
        run, left_out = runner.selected()
        cls.selected = {rel for rel, _ in run}
        cls.excluded = {rel for rel, _ in left_out}
        cls.named = Named(workflow.ci_steps())

    def runs(self, rel):
        return rel in self.selected or rel in self.named

    def test_every_test_file_runs_or_says_why_not(self):
        unrun = [rel for rel in self.files if not self.runs(rel) and rel not in ALLOWED_UNRUN]
        self.assertEqual(unrun, [], "\n".join(
            f"{rel} is never run by CI. Fix it one of three ways: (1) move it under scripts/ or "
            "boinc/scripts/ so scripts/ci/run-unit-tests.py selects it; (2) add a step to a "
            "workflow in .github/workflows that runs it (by its path, or its directory with "
            "`discover -s`); (3) add it to ALLOWED_UNRUN in scripts/ci/test_test_files_run.py "
            "with the reason."
            for rel in unrun))

    def test_excluded_files_are_run_by_a_workflow_step(self):
        # EXCLUDE says "a CI step of its own runs this"; check the step exists.
        lost = [rel for rel in sorted(self.excluded)
                if not rel.startswith(ARCHIVED) and rel not in self.named]
        self.assertEqual(lost, [], "left out of run-unit-tests.py but run by no workflow step: "
                         "add the step, or drop the EXCLUDE entry so the generic run takes it")

    def test_exclude_keys_exist(self):
        for key in runner.EXCLUDE:
            with self.subTest(key=key):
                self.assertTrue((ROOT / key).exists(), f"EXCLUDE names {key}, which is gone: remove it")

    def test_steps_name_only_test_files_that_exist(self):
        # A step that names a test by a path that resolves to nothing would fail in CI, so a
        # path here that does not exist means this file read the step wrongly.
        gone = sorted(rel for rel in self.named.files if not (ROOT / rel).exists())
        self.assertEqual(gone, [])

    def test_allowlist_holds_only_unrun_files(self):
        for rel, why in ALLOWED_UNRUN.items():
            with self.subTest(path=rel):
                self.assertTrue(why.strip(), "an allowed-unrun file needs a reason")
                self.assertTrue((ROOT / rel).exists(), f"{rel} is gone: remove it from ALLOWED_UNRUN")
                self.assertIn(rel, self.files, f"{rel} is not tracked: remove it from ALLOWED_UNRUN")
                self.assertFalse(self.runs(rel),
                                 f"{rel} runs now: remove it from ALLOWED_UNRUN so it cannot regress")


WORKFLOW = """\
name: test_in_a_workflow_name.py
jobs:
  first:
    # python3 -m unittest commented/test_job_comment.py
    steps:
      - name: python3 -m unittest stepname/test_in_a_step_name.py
        run: python3 -m unittest -v plain/test_a.py
      - run: |
          # python3 -m unittest commented/test_script_comment.py
          python3 -m unittest -v block/test_b.py  # and trailing/test_trailing.py
          python3 -m unittest \\
            -v continued/test_c.py
          python3 -m py_compile compiled/test_compiled.py
          python3 -m pip install pytest
      - run: >-
          "$VENV/bin/python" -m unittest -v
          folded/test_d.py folded/test_e.py
      - name: a step's own directory
        working-directory: stepdir
        run: python3 -m unittest sub/test_f.py
        env:
          NOTE: python3 -m unittest env/test_in_env.py
  second:
    defaults:
      run:
        working-directory: jobdir
    steps:
      - run: python3 -m unittest -v images/test_g.py
      - run: cd deeper && python3 -m unittest test_h.py
  third:
    steps:
      - run: python3 -m unittest back/test_i.py
      - run: |
          python3 -m unittest discover -v -s onepattern -p test_only.py
          python3 -m unittest discover -s anypattern
          docker run -v "$PWD:/repo:ro" -w /repo/mounted --entrypoint python3 img \\
            -m unittest discover -v -p 'test_*.py'
          for d in alpha beta; do
            (cd "loops/$d" && python3 -m pytest -q)
          done
          docker run --rm "$TAG" python /opt/listed/test_j.py -v
          docker run --rm "$TAG" python /opt/elsewhere/test_k.py -v
      - run: |
          echo "python3 -m unittest -v quoted/test_q.py"
          echo start && python3 -m unittest adjacent/test_r.py; echo python3 -m unittest echoed/test_s.py
          python3 - <<'PY'
          print("this isn't a run of heredoc/test_h.py")
          PY
          out=$(python3 -m unittest substituted/test_u.py)
          PYTHONPATH=lib timeout 60 python3 -m unittest prefixed/test_v.py
"""


class Matching(unittest.TestCase):
    """Each of Named's rules, on a workflow written for the purpose."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "anypattern/package/inner").mkdir(parents=True)
        (cls.tmp / "anypattern/package/__init__.py").write_text("")
        (cls.tmp / "anypattern/plain").mkdir()
        cls.steps = workflow.run_steps(WORKFLOW)
        cls.named = Named(cls.steps, root=cls.tmp, image_dirs={"/opt/listed": "images/listed"})

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_only_run_scripts_are_read(self):
        self.assertEqual(len(self.steps), 9)
        text = "\n".join(script for _, script in self.steps)
        for absent in ("test_in_a_workflow_name", "test_job_comment", "test_in_a_step_name", "test_in_env"):
            self.assertNotIn(absent, text)
        for rel in ("commented/test_script_comment.py", "trailing/test_trailing.py",
                    "compiled/test_compiled.py"):
            self.assertNotIn(rel, self.named, rel)
        self.assertEqual(self.named.collected, {"loops/alpha", "loops/beta"})

    def test_a_command_that_only_mentions_a_test_does_not_run_it(self):
        for rel in ("adjacent/test_r.py", "substituted/test_u.py", "prefixed/test_v.py"):
            self.assertIn(rel, self.named, rel)
        for rel in ("quoted/test_q.py", "echoed/test_s.py", "heredoc/test_h.py"):
            self.assertNotIn(rel, self.named, rel)

    def test_commands_in_the_repository_root_reach_below_it(self):
        (self.tmp / "rootpackage").mkdir()
        (self.tmp / "rootpackage/__init__.py").write_text("")
        pytest = Named([(".", "python3 -m pytest -q")], root=self.tmp)
        self.assertIn("test_top.py", pytest)
        self.assertIn("any/where/test_x.py", pytest)
        discovered = Named([(".", "python3 -m unittest discover")], root=self.tmp)
        self.assertIn("test_top.py", discovered)
        self.assertIn("rootpackage/test_x.py", discovered)
        self.assertNotIn("anypattern/test_x.py", discovered)  # not a package

    def test_a_path_is_read_from_the_directory_the_step_runs_in(self):
        for rel in ("plain/test_a.py", "block/test_b.py", "continued/test_c.py", "folded/test_d.py",
                    "folded/test_e.py", "stepdir/sub/test_f.py", "jobdir/images/test_g.py",
                    "jobdir/deeper/test_h.py", "back/test_i.py"):
            self.assertIn(rel, self.named, rel)
        # The same file name somewhere else is a different test.
        for rel in ("other/test_a.py", "test_a.py", "sub/test_f.py", "images/test_g.py",
                    "jobdir/test_h.py", "jobdir/back/test_i.py"):
            self.assertNotIn(rel, self.named, rel)

    def test_discovery_keeps_its_pattern_and_its_packages(self):
        self.assertIn("onepattern/test_only.py", self.named)
        self.assertNotIn("onepattern/test_other.py", self.named)
        self.assertIn("anypattern/test_x.py", self.named)
        self.assertIn("anypattern/testy.py", self.named)  # unittest's own default is test*.py
        self.assertIn("anypattern/package/test_x.py", self.named)
        # Discovery stops at a directory that is not a package.
        self.assertNotIn("anypattern/plain/test_x.py", self.named)
        self.assertNotIn("anypattern/package/inner/test_x.py", self.named)
        self.assertIn("mounted/test_x.py", self.named)
        self.assertNotIn("mounted/x_test.py", self.named)

    def test_pytest_collects_the_directory_it_starts_in(self):
        self.assertIn("loops/beta/test_y.py", self.named)
        self.assertIn("loops/beta/below/y_test.py", self.named)
        self.assertNotIn("loops/gamma/test_y.py", self.named)

    def test_an_in_image_path_needs_its_source_directory_listed(self):
        self.assertIn("images/listed/test_j.py", self.named)
        self.assertNotIn("images/listed/test_k.py", self.named)
        self.assertNotIn("opt/elsewhere/test_k.py", self.named)


if __name__ == "__main__":
    unittest.main()
