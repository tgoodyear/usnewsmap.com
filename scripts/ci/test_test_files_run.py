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


def tracked_test_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    names = [n for n in out.split("\0") if n.endswith(".py")]
    return sorted(n for n in names
                  if not n.startswith(ARCHIVED)
                  and (Path(n).name.startswith("test_") or n.endswith("_test.py")) and (ROOT / n).exists())


# Tests an image runs by their path inside it, in-image directory -> the directory its
# Containerfile copies them from.
IMAGE_DIRS = {"/opt/train": "boinc/apps/train"}

KEY = re.compile(r"^(\s*)(- )?([\w-]+):(?:\s+(.*))?$")
BLOCK = re.compile(r"^[|>][+-]?\d*$")


def run_steps(text):
    """(working directory, script) of every `run:` in one workflow or composite action.

    Only scripts count as running anything: comments, step names and other keys never reach the
    caller. The CI interpreter has no YAML parser, so this reads by indentation: a step is a list
    item whose keys sit two columns in, `run` is a plain or block scalar, and a job's
    `defaults.run.working-directory` holds until a key further out begins the next job.
    """
    lines = text.splitlines()
    steps, item, job_dir, job_indent = [], None, ".", -1
    i = 0

    def close(item):
        if item:
            steps.extend((item["dir"] or job_dir, script) for script in item["runs"])

    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if item and indent < item["indent"] and not line.lstrip().startswith("- "):
            close(item)
            item = None
        if indent < job_indent:
            job_dir, job_indent = ".", -1
        m = KEY.match(line)
        if not m:
            continue
        if m.group(2):
            close(item)
            item = {"indent": indent + 2, "dir": None, "runs": []}
            indent += 2
        key, value = m.group(3), (m.group(4) or "").strip()
        body = []
        style = value.split(" #")[0].strip()
        if BLOCK.match(style):
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                body.append(lines[i])
                i += 1
            # A folded scalar (>) is one line to the shell; a literal one (|) keeps its lines.
            value = " ".join(b.strip() for b in body) if style.startswith(">") else "\n".join(body)
        else:
            value = value.strip("'\"")
        if key == "defaults":
            for j in range(i, len(lines)):
                later = lines[j]
                if later.strip() and len(later) - len(later.lstrip()) <= indent:
                    break
                found = re.match(r"\s*working-directory:\s*(\S+)", later)
                if found:
                    job_dir, job_indent = found.group(1).strip("'\""), indent
        elif item and indent == item["indent"]:
            if key == "run":
                item["runs"].append(value)
            elif key == "working-directory":
                item["dir"] = value
    close(item)
    return steps


def ci_steps():
    paths = sorted((ROOT / ".github/workflows").glob("*.yml")) + sorted((ROOT / ".github/actions").glob("*/action.yml"))
    return [step for p in paths for step in run_steps(p.read_text())]


def join(base, rel):
    """`rel` under `base` as a repository path, or None when either is not a fixed path in it."""
    if base is None or "$" in rel or rel.startswith(("/", "~")):
        return None
    out = Path(base, rel).as_posix() if rel != "." else Path(base).as_posix()
    parts = []
    for part in out.split("/"):
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts) or "."


def words(line):
    line = re.sub(r"(^|\s)#.*$", "", line)
    return re.findall(r"[^\s'\"();&|<>=]+", line)


def is_test_name(name):
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def step_runs(directory, script, image_dirs):
    """What one script runs: test file paths, (directory, pattern) unittest discoveries, and
    directories pytest collects, each a repository path."""
    files, discoveries, collected = set(), set(), set()
    here = None if "$" in directory else join(".", directory)
    loops = {}
    for line in re.sub(r"\\\n\s*", " ", script).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        loop = re.match(r"for (\w+) in ([^;]+);\s*do\b", line)
        if loop:
            loops[loop.group(1)] = [n.strip("'\"") for n in loop.group(2).split()]
        if re.match(r"done\b", line):
            loops.clear()
        tokens = words(line)
        subshell = line.startswith("(")
        dirs = [here]
        mount = re.search(r"\$PWD:(/[\w/.-]+?)(?::\w+)?[\"'\s]", line)
        if mount and "-w" in tokens:
            inside = tokens[tokens.index("-w") + 1]
            if inside == mount.group(1) or inside.startswith(mount.group(1) + "/"):
                dirs = [join(".", inside[len(mount.group(1)):].lstrip("/") or ".")]
        for at, token in enumerate(tokens):
            if token in ("cd", "pushd") and at + 1 < len(tokens):
                target = tokens[at + 1]
                var = re.search(r"\$\{?(\w+)\}?", target)
                if var and var.group(1) in loops:
                    dirs = [join(d, target.replace(var.group(0), n)) for d in dirs for n in loops[var.group(1)]]
                else:
                    dirs = [join(d, target) for d in dirs]
                if not subshell:
                    here = dirs[0] if len(dirs) == 1 else None
        # Only a Python or pytest command runs a test: installing pytest or compiling a file does not.
        if (not any(re.fullmatch(r"(.*/)?(python[\d.]*|pytest)", t) for t in tokens)
                or {"py_compile", "compileall", "install"} & set(tokens)):
            continue
        if "discover" in tokens:
            option = lambda flag, default: tokens[tokens.index(flag) + 1] if flag in tokens[:-1] else default
            start, pattern = option("-s", "."), option("-p", "test*.py")
            discoveries.update((join(d, start), pattern) for d in dirs if join(d, start))
            continue
        named = [t for t in tokens if is_test_name(t.rsplit("/", 1)[-1])]
        for token in named:
            inside = next((d for d in image_dirs if token.startswith(d + "/")), None)
            if inside:
                files.add(image_dirs[inside] + token[len(inside):])
            else:
                files.update(join(d, token) for d in dirs if join(d, token))
        if not named and "pytest" in tokens:
            collected.update(d for d in dirs if d)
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
        parent, name = (rel.rsplit("/", 1) + [""])[:2] if "/" in rel else (".", rel)
        if any(parent == d or parent.startswith(d + "/") for d in self.collected):
            return True
        # unittest discovery takes the start directory's matching files, and goes down only
        # through packages.
        for start, pattern in self.discoveries:
            if not fnmatch.fnmatch(name, pattern):
                continue
            if parent == start:
                return True
            if parent.startswith(start + "/"):
                below = parent[len(start) + 1:].split("/")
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
        cls.named = Named(ci_steps())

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
"""


class Matching(unittest.TestCase):
    """Each of Named's rules, on a workflow written for the purpose."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "anypattern/package/inner").mkdir(parents=True)
        (cls.tmp / "anypattern/package/__init__.py").write_text("")
        (cls.tmp / "anypattern/plain").mkdir()
        cls.steps = run_steps(WORKFLOW)
        cls.named = Named(cls.steps, root=cls.tmp, image_dirs={"/opt/listed": "images/listed"})

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_only_run_scripts_are_read(self):
        self.assertEqual(len(self.steps), 8)
        text = "\n".join(script for _, script in self.steps)
        for absent in ("test_in_a_workflow_name", "test_job_comment", "test_in_a_step_name", "test_in_env"):
            self.assertNotIn(absent, text)
        for rel in ("commented/test_script_comment.py", "trailing/test_trailing.py",
                    "compiled/test_compiled.py"):
            self.assertNotIn(rel, self.named, rel)
        self.assertEqual(self.named.collected, {"loops/alpha", "loops/beta"})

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
