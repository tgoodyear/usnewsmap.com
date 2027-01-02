"""scripts/ci/changes.sh: the Quickwit, image and web end-to-end jobs run only for what they build or load.

Each test commits a change in a scratch clone of this checkout and runs
changes.sh on it as a push. The lock-file cases resolve packages with cargo
(the registry index, over the network), so they skip without it.
"""

import atexit
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CARGO = shutil.which("cargo")
WINDOWS_ONLY = ("windows-core", "windows-result", "windows-strings")
# The image job's matrix on main: what `publish` pushes.
ALL_IMAGES = ["api", "ingest", "ja-ocr"]
# What the Qwen workflow's `publish` job builds; a pull request or a push builds the first alone
# when its change reaches only the usnm-boinc build stage the two share (#1585).
QWEN_MODELS = ["2b", "8b"]
# The worker's architectures: a pull request builds amd64 alone unless the recipe changed.
WORKER_ARCHES = ["amd64", "arm64"]


def downgrade_patch(repo: Path, *names: str) -> None:
    """Move the first crate that can go down one patch release, so these tests follow the
    lockfile's versions. A crate at patch 0, or held up by what depends on it, is passed over."""
    lock = (repo / "Cargo.lock").read_text()
    for name in names:
        version = re.search(rf'name = "{name}"\nversion = "((\d+\.\d+)\.(\d+))"', lock)
        if version is None or version.group(3) == "0":
            continue
        older = f"{version.group(2)}.{int(version.group(3)) - 1}"
        if subprocess.run([CARGO, "update", "-q", "-p", f"{name}@{version.group(1)}",
                           "--precise", older], cwd=repo, capture_output=True).returncode == 0:
            return
    raise AssertionError(f"none of {names} can go down a patch release")


class Dispatch(unittest.TestCase):
    def test_the_image_and_native_workflows_start_only_from_ci_or_a_dispatch(self):
        # #1585: ci.yml's `changes` job is the one selector. A workflow with its own `pull_request`
        # or `push` trigger would start a second run, and spend a runner slot on a selector job.
        for name in GATED_WORKFLOWS:
            text = (ROOT / ".github/workflows" / name).read_text()
            triggers = text.split("\npermissions:", 1)[0]
            with self.subTest(workflow=name):
                self.assertIn("  workflow_call:", triggers)
                self.assertIn("  workflow_dispatch:", triggers)
                self.assertNotRegex(triggers, r"(?m)^  (pull_request|push):")
                # The native OCR build also runs weekly, to build from the pinned sources on
                # the current runner image and save the caches pull requests read.
                if name != "boinc-ocr-native.yml":
                    self.assertNotRegex(triggers, r"(?m)^  schedule:")
                self.assertNotIn("paths:", triggers)
                self.assertNotRegex(text, r"(?m)^  inputs:")
                self.assertNotIn("scripts/ci/changes.sh", text)

    def flags(self, scope=None, event="workflow_dispatch", ref="refs/heads/main"):
        env = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=ref,
                   GITHUB_OUTPUT="/dev/stdout")
        env.pop("CI_SCOPE", None)
        if scope is not None:
            env["CI_SCOPE"] = scope
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/ci/changes.sh")], cwd=ROOT,
            env=env, capture_output=True, text=True,
        )
        return result, dict(re.findall(r"^(\w+)=(true|false)$", result.stdout, re.M))

    def test_worker_dispatch_runs_checks_without_application_or_boinc_rollout(self):
        result, flags = self.flags("ocr-worker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({key for key, value in flags.items() if value == "true"},
                         {"rust", "queue", "ocr_worker"})
        self.assertEqual(len(flags), 28)
        self.assertIn("quickwit_suites=[]", result.stdout)
        self.assertIn("images=[]", result.stdout)
        self.assertIn("boinc_qwen_models=[]", result.stdout)
        self.assertIn("boinc_worker_arches=[]", result.stdout)
        self.assertEqual(flags["image"], "false")
        self.assertEqual(flags["contrib"], "false")
        self.assertEqual(flags["edge"], "false")
        self.assertEqual(flags["check"], "false")
        self.assertEqual(flags["provision"], "false")

    def test_default_and_explicit_full_dispatch_preserve_bootstrap(self):
        for scope in [None, "", "full"]:
            with self.subTest(scope=scope):
                result, flags = self.flags(scope)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(flags["image"], "true")
                self.assertEqual(flags["ocr_worker"], "true")
                self.assertEqual(flags["rust"], "true")
                self.assertEqual(flags["contrib"], "true")
                self.assertEqual(flags["edge"], "true")
                self.assertEqual(flags["check"], "true")
                self.assertEqual(flags["quickwit_parity"], "true")
                self.assertEqual(flags["quickwit_pipeline"], "true")
                self.assertIn('quickwit_suites=["parity","pipeline"]', result.stdout)
                self.assertEqual(flags["queue"], "true")
                self.assertIn('images=["api","ingest","ja-ocr"]', result.stdout)
                self.assertIn('boinc_qwen_models=["2b","8b"]', result.stdout)
                self.assertIn('boinc_worker_arches=["amd64","arm64"]', result.stdout)

    def test_unknown_dispatch_scope_fails_closed(self):
        result, flags = self.flags("ocr-wroker")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(flags)

    def test_worker_dispatch_requires_main(self):
        result, flags = self.flags("ocr-worker", ref="refs/heads/other")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(flags)

    def test_worker_scope_cannot_narrow_other_events(self):
        result, flags = self.flags("ocr-worker", event="schedule")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(flags["image"], "true")
        self.assertEqual(flags["contrib"], "true")

    def test_scope_is_wired_without_weakening_release_guards(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("CI_SCOPE: ${{ inputs.scope }}", workflow)
        release = workflow.split("\n  ocr-worker-release:\n", 1)[1].split("\n  private-addresses:", 1)[0]
        self.assertIn("needs: [changes, rust, ocr-worker-el9, ocr-worker-check]", release)
        self.assertIn("github.ref == 'refs/heads/main'", release)
        # An older commit publishes when main's newer commits change neither build (#1074), which
        # needs the history from it to main's head.
        self.assertIn("scripts/ci/head-of-main.sh --unless-changed ocr_worker,ocr_dash", release)
        self.assertIn("fetch-depth: 0", release)
        # The flags it waits on are the ones that start the job.
        started_by = set(re.findall(r"needs\.changes\.outputs\.([a-z0-9_]+)", release.split("steps:", 1)[0]))
        self.assertEqual(started_by, {"ocr_worker", "ocr_dash"})
        self.assertEqual(set(re.search(r"--unless-changed (\S+)", release).group(1).split(",")), started_by)
        self.assertIn("actions/attest-build-provenance@", release)
        self.assertIn("if: steps.head.outputs.current == 'true'", release)
        rollout = workflow.split("name: publish and roll out", 1)[1]
        self.assertIn("needs.changes.outputs.image == 'true'", rollout)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def require_cargo(test: unittest.TestCase) -> None:
    """changes.sh asks cargo which crates a change reaches; without cargo it fails open and turns
    every job on, so these cases would fail on every flag. Skip them where cargo is missing
    (usually ~/.cargo/bin not on PATH), but never in CI, where the skip would hide them."""
    if CARGO is None:
        if os.environ.get("CI"):
            raise AssertionError("cargo is not on PATH: changes.sh would fail open")
        test.skipTest("cargo is not on PATH (try ~/.cargo/bin): changes.sh would fail open")


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@functools.lru_cache(maxsize=None)
def make_scratch_clone() -> Path:
    tmp = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)
    repo = tmp / "repo"
    # One commit, as CI checks out: no test reads older ones. HEAD is fetched by name, because a
    # clone takes a branch, and can come out empty when HEAD is on none.
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "fetch", "-q", "--depth", "1", ROOT.as_uri(), "HEAD")
    git(repo, "reset", "-q", "--hard", "FETCH_HEAD")
    # The working tree's changes.sh and Cargo manifests, committed or not.
    for rel in ["scripts/ci/changes.sh", ".github/workflows/ci.yml",
                "Cargo.toml", "Cargo.lock"]:
        shutil.copy(ROOT / rel, repo / rel)
    for manifest in (ROOT / "crates").glob("*/Cargo.toml"):
        rel_dir = manifest.parent.relative_to(ROOT)
        if (repo / rel_dir).exists():
            shutil.copy(manifest, repo / manifest.relative_to(ROOT))
        else:
            shutil.copytree(manifest.parent, repo / rel_dir)
    commit_all(repo, "this changes.sh")
    return repo


SCRATCH_CLONE = threading.Lock()


def scratch_clone() -> Path:
    """The clone every test starts from, made once: a test copies it and never writes to it."""
    with SCRATCH_CLONE:  # BuildInputs runs its cases on several threads
        return make_scratch_clone()


class Quickwit(unittest.TestCase):
    def setUp(self):
        require_cargo(self)
        source = scratch_clone()
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        subprocess.run(["cp", "-a", str(source), str(self.repo)], check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def commit(self, message: str) -> str:
        return commit_all(self.repo, message)

    def outputs(self) -> dict:
        before = git(self.repo, "rev-parse", "HEAD")
        self.change()
        after = self.commit("change")
        out = self.tmp / "out"
        out.write_text("")
        env = dict(os.environ, GITHUB_EVENT_NAME="push", BEFORE_SHA=before,
                   GITHUB_SHA=after, GITHUB_OUTPUT=str(out))
        subprocess.run(["scripts/ci/changes.sh"], cwd=self.repo, env=env, check=True,
                       capture_output=True, text=True)
        return {k: v == "true" for k, v in re.findall(r"^(\w+)=(\w+)$", out.read_text(), re.M)}

    def quickwit(self) -> bool:
        return self.outputs()["quickwit"]

    def touch(self, path: str):
        f = self.repo / path
        with f.open("a") as h:
            h.write("\n// touched\n")

    def test_catalog_changes_validate_web_credits(self):
        for path in ["ocr/engines/engines.toml", "catalog/sources.toml"]:
            with self.subTest(path=path):
                self.change = lambda path=path: self.touch(path)
                flags = self.outputs()
                self.assertTrue(flags["web"])
                self.assertTrue(flags["e2e"])
                self.assertTrue(flags["image"])

    def test_a_crate_outside_the_closure_doesnt_run_it(self):
        self.change = lambda: self.touch("crates/usnm-boinc/src/lib.rs")
        self.assertFalse(self.quickwit())

    def test_the_ocr_survey_crate_doesnt_run_it(self):
        self.change = lambda: self.touch("crates/usnm-ocr-survey/src/lib.rs")
        self.assertFalse(self.quickwit())

    def test_a_crate_in_the_closure_runs_it(self):
        self.change = lambda: self.touch("crates/usnm-core/src/lib.rs")
        self.assertTrue(self.quickwit())

    def test_an_api_integration_test_does_not_run_quickwit(self):
        self.change = lambda: self.touch("crates/usnm-api/tests/api/serving.rs")
        self.assertFalse(self.quickwit())

    def test_quickwit_target_tests_run_it(self):
        for path in ["crates/usnm-search/tests/quickwit_parity.rs",
                     "crates/usnm-ingest/tests/pipeline/writer.rs"]:
            with self.subTest(path=path):
                self.change = lambda path=path: self.touch(path)
                self.assertTrue(self.quickwit())

    def test_a_boinc_only_change_runs_no_image_or_e2e(self):
        self.change = lambda: self.touch("crates/usnm-boinc/src/lib.rs")
        o = self.outputs()
        self.assertFalse(o["image"])
        self.assertFalse(o["e2e"])

    def test_a_crate_in_the_api_closure_runs_image_and_e2e(self):
        self.change = lambda: self.touch("crates/usnm-api/src/main.rs")
        o = self.outputs()
        self.assertTrue(o["image"])
        self.assertTrue(o["e2e"])

    def test_an_ingest_only_crate_runs_image_not_e2e(self):
        self.change = lambda: self.touch("crates/usnm-ingest/src/lib.rs")
        o = self.outputs()
        self.assertTrue(o["image"])
        self.assertFalse(o["e2e"])

    def test_a_fixture_runs_it(self):
        self.change = lambda: (self.repo / "fixtures/new.txt").write_text("x\n")
        self.assertTrue(self.quickwit())

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_new_crate_outside_the_closure_doesnt_run_it(self):
        def change():
            crate = self.repo / "crates/zz-new"
            (crate / "src").mkdir(parents=True)
            (crate / "src/lib.rs").write_text("")
            (crate / "Cargo.toml").write_text(
                '[package]\nname = "zz-new"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\nserde_json.workspace = true\n')
            root = self.repo / "Cargo.toml"
            root.write_text(root.read_text().replace("members = [\n", 'members = [\n    "crates/zz-new",\n', 1))
            subprocess.run([CARGO, "metadata", "--format-version", "1", "-q"], cwd=self.repo,
                           check=True, capture_output=True)
            self.assertIn('name = "zz-new"', (self.repo / "Cargo.lock").read_text())
        self.change = change
        self.assertFalse(self.quickwit())

    def test_a_profile_setting_runs_it(self):
        def change():
            with (self.repo / "Cargo.toml").open("a") as h:
                h.write("\n[profile.test]\noverflow-checks = false\n")
        self.change = change
        flags = self.outputs()
        self.assertTrue(flags["quickwit_parity"])
        self.assertTrue(flags["quickwit_pipeline"])

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_dependency_bump_under_usnm_search_runs_it(self):
        def change():
            lock = (self.repo / "Cargo.lock").read_text()
            version = re.search(r'name = "thiserror"\nversion = "(2\.0\.(\d+))"', lock)
            older = f"2.0.{int(version.group(2)) - 1}"
            subprocess.run([CARGO, "update", "-q", "-p", f"thiserror@{version.group(1)}",
                            "--precise", older], cwd=self.repo, check=True, capture_output=True)
        self.change = change
        flags = self.outputs()
        self.assertTrue(flags["quickwit_parity"])
        self.assertTrue(flags["quickwit_pipeline"])

    @unittest.skipUnless(CARGO, "no cargo")
    def test_api_lockfile_bump_runs_both_for_example_build_resolution(self):
        def change():
            downgrade_patch(self.repo, "governor", "moka", "arc-swap")
            self.assertEqual(git(self.repo, "diff", "--name-only"), "Cargo.lock")
        self.change = change
        flags = self.outputs()
        self.assertTrue(flags["quickwit_pipeline"])
        self.assertTrue(flags["quickwit_parity"])


class Has(unittest.TestCase):
    """changes.sh's `has` matches a short list in bash and leaves a long one to grep."""

    setUp, tearDown, commit, touch, outputs = (Quickwit.setUp, Quickwit.tearDown,
                                               Quickwit.commit, Quickwit.touch, Quickwit.outputs)

    def function(self) -> str:
        script = (ROOT / "scripts/ci/changes.sh").read_text()
        return re.search(r"(?ms)^has\(\) \{\n.*?^\}\n", script)[0]

    def test_bash_and_grep_agree_on_every_expression(self):
        # Every expression a run asks about, from a copy of the script that writes them down. The
        # change matches hardly any, so the run asks them all, and as a push it asks for the BOINC
        # images too.
        asked = self.tmp / "asked"
        script = self.repo / "scripts/ci/changes.sh"
        script.write_text(script.read_text().replace(
            "has() {\n", f"has() {{\n  printf '%s\\0' \"$2\" >> '{asked}'\n", 1))
        self.commit("write the expressions down")
        self.change = lambda: self.touch("edge/check/new.js")
        self.outputs()
        expressions = sorted(set(asked.read_text().split("\0")[:-1]))
        self.assertGreater(len(expressions), 50)
        paths = git(ROOT, "ls-files").splitlines()
        # Every file takes minutes, so some of those each expression matches and one in 20 of all.
        cases = []
        for expression in expressions:
            found = subprocess.run(["grep", "-E", "--", expression], input="\n".join(paths) + "\n",
                                   capture_output=True, text=True)
            self.assertIn(found.returncode, (0, 1), found.stderr)
            matched = found.stdout.splitlines()
            tried = sorted({*matched[:10], *matched[-10:], *paths[::20]})
            cases.append((expression, tried, sorted(set(tried) & set(matched))))
        self.assertGreater(sum(bool(matched) for *_, matched in cases), 40)
        loop = self.function() + """
while IFS= read -r -d '' expression && IFS= read -r -d '' count; do
  for ((i = 0; i < count; i++)); do
    IFS= read -r -d '' path
    if has "$path" "$expression"; then printf '%s\\0' "$path"; fi
  done
  printf '\\0'
done
"""
        text = "".join("\0".join([expression, str(len(tried)), *tried]) + "\0"
                       for expression, tried, _ in cases)
        answered = subprocess.run(["bash", "-c", loop], input=text, capture_output=True, text=True, check=True)
        answers = iter(answered.stdout.split("\0"))
        for expression, _, matched in cases:
            with self.subTest(expression=expression):
                self.assertEqual(list(iter(lambda: next(answers), "")), matched)

    def test_a_short_and_a_long_list_get_the_same_answers(self):
        def has(lines, expression):
            return subprocess.run(["bash", "-euo", "pipefail", "-c", self.function() + 'if has "$1" "$2"; then exit 0; '
                                   "else exit 7; fi", "bash", "\n".join(lines), expression]).returncode == 0
        filler = [f"docs/filler/{n}.txt" for n in range(100)]
        for more in ([], filler):
            with self.subTest(lines=len(more) + 3):
                lines = ["web/a.ts", "crates/b c.rs", "back\\slash", *more]
                for expression in ["^web/", "^(nothing/|crates/)", r"c\.rs$", r"k\\s"]:
                    self.assertTrue(has(lines, expression), expression)
                # Each line is matched alone: ^ and $ are its ends.
                for expression in ["^a", "ts.crates", r"web/a$", "WEB"]:
                    self.assertFalse(has(lines, expression), expression)
        self.assertFalse(has([], "."))


class BoincPages(unittest.TestCase):
    """A change to the BOINC project's web pages alone runs only their PHP check."""

    setUp, tearDown, commit, touch = Quickwit.setUp, Quickwit.tearDown, Quickwit.commit, Quickwit.touch

    def outputs(self) -> dict:
        before = git(self.repo, "rev-parse", "HEAD")
        self.change()
        after = self.commit("change")
        out = self.tmp / "out"
        out.write_text("")
        env = dict(os.environ, GITHUB_EVENT_NAME="push", BEFORE_SHA=before,
                   GITHUB_SHA=after, GITHUB_OUTPUT=str(out))
        subprocess.run(["scripts/ci/changes.sh"], cwd=self.repo, env=env, check=True,
                       capture_output=True, text=True)
        return dict(re.findall(r"^(\w+)=(\w+)$", out.read_text(), re.M))

    def test_a_page_alone_runs_only_the_page_check(self):
        self.change = lambda: self.touch("boinc/project/html/user/about.php")
        on = {k for k, v in self.outputs().items() if v == "true"}
        self.assertEqual(on, {"boinc_pages"})

    def test_the_daily_task_runs_the_contrib_jobs_too(self):
        # The server image checks run it. A rename or removal counts as an edit does.
        task = self.repo / "boinc/project/html/ops/usnm_notify.php"
        for name, change in (("edit", lambda: self.touch(task)), ("removal", task.unlink),
                             ("rename", lambda: task.rename(self.repo / "boinc/project/html/user/moved.php"))):
            with self.subTest(name):
                if not task.exists():
                    task.parent.mkdir(exist_ok=True)
                    task.write_text("<?php\n")
                    self.commit("task")
                self.change = change
                on = {k for k, v in self.outputs().items() if v == "true"}
                self.assertLessEqual({"boinc_pages", "contrib"}, on)

    def test_a_page_with_the_entrypoint_runs_the_contrib_jobs(self):
        def change():
            self.touch("boinc/project/html/user/about.php")
            self.touch("boinc/images/server/entrypoint.sh")
        self.change = change
        o = self.outputs()
        self.assertEqual((o["boinc_pages"], o["contrib"], o["code"]), ("true", "true", "true"))

    def test_a_reviewed_selection_builds_the_bridge(self):
        def change():
            path = self.repo / "fixtures/ocr-gold/selections/test.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        self.change = change
        o = self.outputs()
        self.assertEqual((o["contrib"], o["ocr_gold"]), ("true", "true"))
        self.assertEqual((o["rust"], o["image"], o["fixtures"]), ("false", "false", "false"))

    def test_the_transcription_preparer_builds_the_bridge(self):
        self.change = lambda: self.touch("scripts/ocr-survey/transcription.py")
        o = self.outputs()
        self.assertEqual((o["contrib"], o["ocr_gold"]), ("true", "true"))

    def test_the_registry_retry_helper_runs_the_contrib_jobs(self):
        self.change = lambda: self.touch("scripts/ci/registry-retry.sh")
        self.assertEqual(self.outputs()["contrib"], "true")

    def test_embedded_gold_lock_runs_rust_and_bridge_checks(self):
        self.change = lambda: self.touch("fixtures/ocr-gold/bundle-v1.lock.json")
        o = self.outputs()
        self.assertEqual((o["rust"], o["contrib"], o["ocr_gold"]), ("true", "true", "true"))
        self.assertEqual({key for key, value in o.items() if value == "true"},
                         {"rust", "contrib", "ocr_gold", "code", "infra"} | BOINC_IMAGES)

    def test_v2_gold_lock_runs_bridge_and_gold_checks(self):
        self.change = lambda: self.touch("fixtures/ocr-gold/bundle-v2.lock.json")
        o = self.outputs()
        self.assertEqual((o["contrib"], o["ocr_gold"]), ("true", "true"))
        self.assertEqual((o["rust"], o["image"], o["fixtures"]), ("false", "false", "false"))

class OcrCatalog(unittest.TestCase):
    """Embedded catalog and routing edits must rebuild and test OCR releases."""

    setUp, tearDown, commit, touch, outputs = (Quickwit.setUp, Quickwit.tearDown,
                                               Quickwit.commit, Quickwit.touch, Quickwit.outputs)

    def test_catalog_and_routes_run_rust_and_worker_release(self):
        for path in ["ocr/engines/engines.toml", "ocr/routing/routes.toml",
                     "crates/usnm-ocr-route/src/lib.rs"]:
            with self.subTest(path=path):
                self.change = lambda path=path: self.touch(path)
                o = self.outputs()
                self.assertTrue(o["rust"])
                self.assertTrue(o["ocr_worker"])

    def test_profile_lock_and_its_pins_run_rust(self):
        for path in ["ocr/engines/profiles.lock", "ocr/engines/ndlocr-lite/models.lock"]:
            with self.subTest(path=path):
                self.change = lambda path=path: self.touch(path)
                self.assertTrue(self.outputs()["rust"])

    def test_boinc_image_selection_includes_embedded_catalog(self):
        self.change = lambda: self.touch("ocr/engines/engines.toml")
        self.assertTrue(self.outputs()["boinc_worker"])


BOINC_IMAGES = {"boinc_worker", "boinc_qwen", "boinc_ndlocr", "boinc_ocr_native"}
DASHBOARD = {"ocr_dash", "ocr_dashboard"}
NATIVE = {"boinc_native"}
# The image workflows that publish on a dispatch and are also built after a merge to main.
IMAGE_WORKFLOWS = ("boinc-worker.yml", "boinc-qwen.yml", "boinc-ndlocr-lite.yml")
# Workflow file -> the changes.sh output that gates ci.yml's call of it.
GATED_WORKFLOWS = {
    "boinc-worker.yml": "boinc_worker",
    "boinc-qwen.yml": "boinc_qwen",
    "boinc-ndlocr-lite.yml": "boinc_ndlocr",
    "boinc-quality-native.yml": "boinc_native",
    "boinc-ocr-native.yml": "boinc_ocr_native",
    "ocr-dashboard.yml": "ocr_dashboard",
}


def job_text(workflow: str, job: str) -> str:
    """One job's lines of a workflow file (a two-space-indented key to the next)."""
    text = workflow.split(f"\n  {job}:\n", 1)[1]
    return re.split(r"\n  [A-Za-z0-9_-]+:\n", text, maxsplit=1)[0]



class BuildInputs(unittest.TestCase):
    """The BOINC image workflows, the dashboard and the OCR worker's release run for what they
    build (#739): a crate in the closure of the image or binary, a file those crates embed, the
    image's own recipe, the toolchain, or a change to what Cargo resolves for them."""

    setUp, tearDown, commit = Quickwit.setUp, Quickwit.tearDown, Quickwit.commit

    def select(self, *changes, env=None, event="push") -> set:
        """The outputs that are true after committing each change (a path to append to, or a
        (path, text) pair to write), as changes.sh sees a push, or a pull request into the
        commit before them. self.images is the image job's matrix, self.qwen_models the Qwen
        workflow's and self.worker_arches the worker's."""
        before = git(self.repo, "rev-parse", "HEAD")
        for change in changes:
            path, text = change if isinstance(change, tuple) else (change, None)
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            if text is not None:
                file.write_text(text)
            else:
                with file.open("a") as h:
                    h.write("\n")
        after = self.commit("change")
        out = self.tmp / "out"
        out.write_text("")
        run_env = dict(os.environ, GITHUB_EVENT_NAME="push", BEFORE_SHA=before,
                       GITHUB_SHA=after, GITHUB_OUTPUT=str(out), **(env or {}))
        if event == "pull_request":
            git(self.repo, "update-ref", "refs/remotes/origin/pr-base", before)
            run_env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_BASE_REF="pr-base")
        result = subprocess.run(["scripts/ci/changes.sh"], cwd=self.repo, env=run_env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = result.stdout + result.stderr
        output = out.read_text()
        on = {k for k, v in re.findall(r"^(\w+)=(\w+)$", output, re.M) if v == "true"}
        suites = json.loads(re.search(r"^quickwit_suites=(.*)$", output, re.M)[1])
        self.assertEqual(suites, [s for s in ("parity", "pipeline")
                                  if f"quickwit_{s}" in on])
        self.assertEqual("quickwit" in on, bool(suites))
        def output_list(name: str) -> list:
            found = re.search(rf"^{name}=(.*)$", output, re.M)
            self.assertIsNotNone(found, f"changes.sh wrote no {name}")
            return json.loads(found[1])

        self.images = output_list("images")
        self.assertEqual("image" in on, bool(self.images))
        if event != "pull_request" and self.images:
            # What main builds is what `publish` pushes: every image.
            self.assertEqual(self.images, ALL_IMAGES)
        self.qwen_models = output_list("boinc_qwen_models")
        self.worker_arches = output_list("boinc_worker_arches")
        for flag, built, every in [("boinc_qwen", self.qwen_models, QWEN_MODELS),
                                   ("boinc_worker", self.worker_arches, WORKER_ARCHES)]:
            self.assertEqual(flag in on, bool(built))
            self.assertIn(built, ([], every[:1], every))
        if event != "pull_request" and self.worker_arches:
            # Main checks the worker on both architectures, as publishing builds them.
            self.assertEqual(self.worker_arches, WORKER_ARCHES)
        return on

    def stub_tool(self, name: str) -> dict:
        """An environment whose `name` fails, as when the tool is broken or missing."""
        bin_dir = self.tmp / f"stub-{name}-bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\necho 'stub: broken' >&2\nexit 1\n")
        stub.chmod(0o755)
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def test_api_site_changes_skip_quickwit_but_keep_serving_checks(self):
        for path in [
            "crates/usnm-api/src/site.rs",
            "crates/usnm-api/src/site/social.rs",
            "crates/usnm-api/src/site/social/cache.rs",
            "crates/usnm-api/src/site/new-presentation.rs",
        ]:
            with self.subTest(path=path):
                on = self.select((path, "// presentation-only change\n"))
                self.assertNotIn("quickwit", on)
                self.assertFalse(on & {"quickwit_parity", "quickwit_pipeline"})
                self.assertGreaterEqual(on, {"rust", "image", "e2e"})

    def test_preview_appstate_changes_run_pipeline_not_parity(self):
        # #1285 also changed AppState initialization and background startup in
        # lib.rs. A file selector cannot prove that shared code is site-only.
        on = self.select(
            "crates/usnm-api/src/lib.rs", "crates/usnm-api/src/site.rs",
            "crates/usnm-api/src/site/social.rs",
            "crates/usnm-api/src/site/social/cache.rs",
        )
        self.assertGreaterEqual(on, {"quickwit", "rust", "image", "e2e"})
        self.assertIn("quickwit_pipeline", on)
        self.assertNotIn("quickwit_parity", on)

    def test_shared_api_inputs_remain_conservative_quickwit_triggers(self):
        for path in [
            "crates/usnm-api/src/refdata.rs",
            "crates/usnm-api/src/status/assemble.rs",
            "crates/usnm-api/src/status/assemble/published.rs",
            "crates/usnm-api/src/error.rs",
            "crates/usnm-api/src/routes.rs",
            "crates/usnm-api/src/config.rs",
            "crates/usnm-api/src/main.rs",
            "crates/usnm-api/src/lib.rs",
            "crates/usnm-api/src/site_shared.rs",
            "crates/usnm-api/Cargo.toml",
        ]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertGreaterEqual(on, {"quickwit", "quickwit_pipeline"})
                self.assertNotIn("quickwit_parity", on)

    def test_independent_quickwit_roots_select_only_the_affected_suites(self):
        for path, suites in [
            ("crates/usnm-search/src/lib.rs", {"parity", "pipeline"}),
            ("crates/usnm-core/src/lib.rs", {"parity", "pipeline"}),
            ("crates/usnm-ingest/src/lib.rs", {"parity", "pipeline"}),
            ("crates/usnm-ingest/src/sink/template.rs", {"parity", "pipeline"}),
            ("crates/usnm-ingest/examples/decade_fixture.rs", {"parity", "pipeline"}),
            ("crates/usnm-ingest/examples/single_field_fixture.rs", {"parity", "pipeline"}),
            ("crates/usnm-ingest/examples/page_language_fixture.rs", {"parity", "pipeline"}),
            ("crates/usnm-core/examples/add_text_cg.rs", {"parity", "pipeline"}),
            ("crates/usnm-state/src/lib.rs", {"parity", "pipeline"}),
            ("crates/usnm-search/Cargo.toml", {"parity", "pipeline"}),
            ("crates/usnm-ingest/Cargo.toml", {"parity", "pipeline"}),
            ("crates/usnm-search/tests/quickwit_parity.rs", {"parity"}),
            ("crates/usnm-ingest/tests/pipeline/writer.rs", {"pipeline"}),
        ]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertEqual(on & {"quickwit_parity", "quickwit_pipeline"},
                                 {f"quickwit_{s}" for s in suites})

    def test_the_released_workers_list_and_script_run_the_rust_job(self):
        for path in ("boinc/project/served-ocr-workers.json", "scripts/ci/released-workers.py"):
            with self.subTest(path=path):
                self.assertIn("rust", self.select(path))

    def test_the_nextest_settings_run_the_rust_job(self):
        self.assertIn("rust", self.select(".config/nextest.toml"))

    def test_quickwit_runtime_inputs_still_run_for_site_changes(self):
        for path in [
            "crates/usnm-search/src/lib.rs",
            "crates/usnm-ingest/src/lib.rs",
            "crates/usnm-core/src/lib.rs",
            "crates/usnm-search/tests/quickwit_parity.rs",
            "crates/usnm-ingest/tests/pipeline/writer.rs",
            "fixtures/new-quickwit-input.txt",
            "infra/quickwit/searcher.yaml",
            "scripts/dev/quickwit-fixtures.sh",
            "scripts/ci/install-quickwit.sh",
            "scripts/ci/rust-test-times.py",
            "rust-toolchain.toml",
        ]:
            with self.subTest(path=path):
                on = self.select(
                    "crates/usnm-api/src/site/social.rs", path,
                )
                self.assertIn("quickwit", on)
                if not path.startswith("crates/"):
                    self.assertGreaterEqual(on, {"quickwit_parity", "quickwit_pipeline"})

    def test_site_changes_fail_open_when_metadata_is_unavailable(self):
        on = self.select("crates/usnm-api/src/site/social.rs",
                         env=self.stub_tool("cargo"))
        self.assertGreaterEqual(on, {"quickwit", "quickwit_parity", "quickwit_pipeline"})
        self.assertIn("cargo metadata failed: running quickwit_parity", self.log)
        self.assertIn("cargo metadata failed: running quickwit_pipeline", self.log)

    def test_quickwit_workflow_changes_still_force_its_gate(self):
        path = ".github/workflows/ci.yml"
        workflow = (self.repo / path).read_text()
        self.assertIn("name: quickwit (${{ matrix.suite }})", workflow)
        on = self.select(
            "crates/usnm-api/src/site/social.rs",
            (path, workflow.replace("name: quickwit (${{ matrix.suite }})",
                                    "name: quickwit (${{ matrix.suite }}) # changed")),
        )
        self.assertGreaterEqual(on, {"quickwit", "quickwit_parity", "quickwit_pipeline"})

    def test_selected_quickwit_matrix_keeps_required_aggregate(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        child = workflow.split("\n  quickwit-tests:\n", 1)[1].split("\n  quickwit:\n", 1)[0]
        self.assertIn("suite: ${{ fromJSON(needs.changes.outputs.quickwit_suites) }}", child)
        self.assertIn("if: needs.changes.outputs.quickwit == 'true'", child)
        gate = workflow.split("\n  quickwit:\n", 1)[1].split("\n  fixtures:\n", 1)[0]
        self.assertIn("needs: [changes, quickwit-tests]", gate)
        self.assertIn("if: always() && needs.changes.outputs.quickwit == 'true'", gate)
        self.assertIn('test "$RESULT" = success', gate)

    def test_the_image_matrix_and_the_queue_job_follow_their_outputs(self):
        # test_ci_gates.py checks the image job's matrix and its required gate.
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        changes = job_text(workflow, "changes")
        self.assertIn("images: ${{ steps.f.outputs.images }}", changes)
        self.assertIn("if: needs.changes.outputs.image == 'true'", job_text(workflow, "image-tests"))
        self.assertIn("queue: ${{ steps.f.outputs.queue }}", changes)
        self.assertIn("if: needs.changes.outputs.queue == 'true'", job_text(workflow, "queue"))

    def test_parity_fixture_generators_do_not_call_the_excluded_api(self):
        setup = (ROOT / "scripts/dev/quickwit-fixtures.sh").read_text()
        generators = set(re.findall(r"-p ([\w-]+) --example (\w+)", setup))
        self.assertTrue(generators)
        for crate, example in generators:
            with self.subTest(crate=crate, example=example):
                self.assertIn(crate, {"usnm-core", "usnm-ingest"})
                source = (ROOT / f"crates/{crate}/examples/{example}.rs").read_text()
                self.assertNotRegex(source, r"\busnm_api\b")

    def test_dashboard_renderer_and_markdown_change_runs_only_the_dashboard_checks(self):
        # The change #734 makes: html.rs and docs/operations/onprem-ocr.md.
        on = self.select("crates/usnm-ocr-dash/src/html.rs", "docs/operations/onprem-ocr.md")
        self.assertEqual(on, {"rust", "ocr_dash", "ocr_dashboard", "markdown", "code"})

    def test_docs_only_change_runs_only_the_markdown_check(self):
        self.assertEqual(self.select("docs/operations/onprem-ocr.md", "README.md"), {"markdown"})
        self.assertEqual(self.select("docs/boinc/README.md", "docs/boinc/example.json"), {"markdown"})

    def test_gpu_study_scripts_run_script_checks(self):
        for path in (
            "docs/reports/2026-11-gpu-studies/scripts/analyze-6.sh",
            "docs/reports/2026-11-gpu-studies/scripts/yiddish/run-deadline.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.select(path), {"code", "infra"})

    def test_shared_well_known_metadata_runs_both_site_and_boinc_image_checks(self):
        on = self.select("web/public/.well-known/security.txt")
        self.assertGreaterEqual(on, {"contrib", "image", "web", "e2e"})

    def test_boinc_only_change_runs_the_boinc_images_but_no_dashboard_or_worker_release(self):
        on = self.select("crates/usnm-boinc/src/lib.rs")
        self.assertEqual(on, {"rust", "contrib", "code", "infra"} | BOINC_IMAGES)

    def test_shared_dependency_runs_every_affected_job(self):
        on = self.select("crates/usnm-core/src/lib.rs")
        self.assertGreaterEqual(on, {"rust", "quickwit", "image", "e2e", "ocr_worker", "infra",
                                     "code"} | BOINC_IMAGES | DASHBOARD | NATIVE)

    def test_worker_crate_runs_the_release_the_dashboard_and_the_images(self):
        on = self.select("crates/usnm-ocr-worker/src/lib.rs")
        self.assertGreaterEqual(on, {"rust", "ocr_worker"} | BOINC_IMAGES | DASHBOARD)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_dev_dependency_of_a_dependency_is_not_a_build_input(self):
        # Recreate a dev-only ingest edge in the fixture. The real worker and
        # BOINC client no longer depend on ingest at all (#1206).
        manifest = self.repo / "crates/usnm-ocr-worker/Cargo.toml"
        manifest.write_text(manifest.read_text().replace(
            "[dev-dependencies]\n",
            '[dev-dependencies]\nusnm-ingest = { path = "../usnm-ingest" }\n',
        ))
        subprocess.run([CARGO, "metadata", "--format-version", "1"],
                       cwd=self.repo, check=True, capture_output=True)
        self.commit("dev-only dependency fixture")
        on = self.select("crates/usnm-ingest/src/lib.rs")
        self.assertGreaterEqual(on, {"rust", "quickwit", "image"})
        self.assertFalse(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}), on)

    def test_the_crates_split_out_of_ingest_run_what_ingest_runs(self):
        # The Congress fetches and the local OCR pipeline are crates of their own that usnm-ingest
        # links. Only the local OCR pipeline is also a BOINC dependency.
        for path in ["crates/usnm-congress/src/lib.rs", "crates/usnm-ocr-local/src/lib.rs"]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertGreaterEqual(on, {"rust", "quickwit", "image"})
                if "usnm-ocr-local" in path:
                    self.assertGreaterEqual(on, BOINC_IMAGES)
                else:
                    self.assertFalse(on & BOINC_IMAGES, on)
                self.assertFalse(on & (DASHBOARD | NATIVE | {"ocr_worker", "e2e"}), on)

    def test_a_file_a_crate_embeds_counts_for_what_links_the_crate(self):
        # Only ingest embeds the catalog; BOINC's shared place rows live in core.
        on = self.select("catalog/overrides/places.json")
        self.assertGreaterEqual(on, {"rust", "image"})
        self.assertFalse(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}), on)
        # usnm-ocr-worker embeds the Tesseract models lock; everything that links it rebuilds.
        on = self.select("ocr/engines/tesseract/models.lock")
        self.assertGreaterEqual(on, {"ocr_worker"} | BOINC_IMAGES | DASHBOARD)
        # usnm-boinc embeds the gold set's v1 lock, which the build rules otherwise leave out.
        on = self.select("fixtures/ocr-gold/bundle-v1.lock.json")
        self.assertGreaterEqual(on, BOINC_IMAGES)
        # usnm-boinc embeds the Qwen benchmark input, which no workflow's paths listed before #739.
        on = self.select("boinc/apps/usnm_qwen_benchmark_in")
        self.assertGreaterEqual(on, BOINC_IMAGES)
        self.assertFalse(on & (DASHBOARD | {"ocr_worker"}), on)
        # usnm-boinc embeds the retired Surya app's pins (the default of `surya stage
        # --engine-surya`), so it rebuilds every image that links it.
        on = self.select("boinc/apps/surya/engine.lock")
        self.assertGreaterEqual(on, BOINC_IMAGES)
        self.assertFalse(on & (DASHBOARD | {"ocr_worker"}), on)

    def test_an_images_own_recipe_runs_that_image_only(self):
        for path, image in [
            ("boinc/apps/Containerfile", "boinc_worker"),
            ("boinc/scripts/smoke-worker.py", "boinc_worker"),
            ("boinc/apps/job.toml", "boinc_worker"),
            ("boinc/apps/qwen/Containerfile", "boinc_qwen"),
            ("boinc/scripts/qwen_disk.py", "boinc_qwen"),
            ("ocr/engines/ndlocr-lite/Containerfile", "boinc_ndlocr"),
            ("ocr/ja-ocr/jaocr.py", "boinc_ndlocr"),
            ("boinc/scripts/check_ndlocr_image.py", "boinc_ndlocr"),
            ("boinc/apps/ndlocr-lite/job.toml", "boinc_ndlocr"),
        ]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertEqual(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}), {image}, on)
        # Both check their image under the volunteers' wrapper.
        for path in ["boinc/scripts/check-ocr-image.sh", "boinc/scripts/check_ocr_image.py",
                     "boinc/scripts/patch-wrapper-suspend.py",
                     "boinc/scripts/patch-wrapper-start-retry.py"]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertEqual(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}),
                                 {"boinc_worker", "boinc_ndlocr"}, on)
        # The contrib images job runs the wrapper's own tests; a pull request's worker build doesn't.
        self.assertFalse(self.select("boinc/scripts/check-wrapper-suspend.sh") & BOINC_IMAGES)

    def test_scripts_grouped_by_purpose_still_select_their_jobs(self):
        # The loose scripts moved under scripts/azure, boinc, data, dev and ops; the paths in
        # changes.sh follow them.
        for path, jobs in [
            ("scripts/ops/check-version-snapshots.py", {"ops"}),
            ("scripts/ops/test_check_index_history.py", {"ops"}),
            ("scripts/azure/test_date_spans.py", {"ops"}),
            ("scripts/dev/quickwit-fixtures.sh", {"quickwit", "rust", "e2e"}),
            # The fixtures script runs it to pick the node's port.
            ("scripts/dev/free_port.py", {"quickwit", "quickwit_parity"}),
            ("scripts/data/build-page-language-words.py", {"image", "page_language"}),
            ("scripts/data/page-language-samples.py", {"page_language"}),
            ("boinc/scripts/boinc-app-release.sh", {"contrib"}),
        ]:
            with self.subTest(path=path):
                self.assertGreaterEqual(self.select(path), jobs)

    def test_the_native_build_runs_for_its_apt_base_and_the_script_that_reads_it(self):
        # The native build's apt base (#1683): its lock is under boinc/apps/native/, and the script
        # that reads the locks starts the native build too.
        on = self.select("boinc/apps/native/base.lock")
        self.assertIn("boinc_ocr_native", on)
        self.assertFalse(on & {"boinc_worker", "boinc_qwen", "boinc_ndlocr", "image"}, on)
        # The script reads the Qwen lock as well, so it starts that build too.
        on = self.select("scripts/ci/apt-base.sh")
        self.assertEqual(on & (BOINC_IMAGES | {"image"}), {"boinc_ocr_native", "boinc_qwen"}, on)

    def test_the_native_build_runs_for_the_script_that_fetches_its_models(self):
        on = self.select("scripts/ci/fetch-tesseract-models.sh")
        self.assertEqual(on & (BOINC_IMAGES | {"image"}), {"boinc_ocr_native"}, on)

    def test_the_qwen_build_runs_for_its_apt_base(self):
        # #1683: the lock is under the app's directory; the script that installs the Qwen
        # apt packages from the Ubuntu snapshot starts the Qwen build and nothing else.
        for path in ["boinc/apps/qwen/base.lock", "boinc/apps/apt-ubuntu-snapshot.sh"]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertEqual(on & (BOINC_IMAGES | {"image"}), {"boinc_qwen"}, on)

    def test_the_native_build_runs_for_the_windows_scripts(self):
        # The Windows job (#1779) builds Tesseract with its own script and smoke-tests with a
        # PowerShell port of the shell smoke test; the lock both builds read is under
        # boinc/apps/native/ too.
        for path in ["boinc/apps/native/build-tesseract-windows.ps1", "boinc/apps/native/static-sources.lock",
                     "boinc/scripts/smoke-native-ocr.ps1", "boinc/scripts/smoke-native-ocr.sh"]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertIn("boinc_ocr_native", on)
                self.assertFalse(on & {"boinc_worker", "boinc_qwen", "boinc_ndlocr", "image"}, on)

    def test_the_tesseract_image_runs_the_worker_image_and_release_only(self):
        # The native OCR build also runs: it's checked against this image's Tesseract version.
        on = self.select("ocr/engines/tesseract/Containerfile")
        self.assertEqual(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}),
                         {"boinc_worker", "boinc_ocr_native", "ocr_worker"}, on)
        # The pinned apt bases (#1681) and the script that reads them reach both images.
        for path in ["ocr/engines/tesseract/base.lock", "scripts/ci/tesseract-base.sh"]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertGreaterEqual(on, {"boinc_worker", "ocr_worker"}, on)
                self.assertFalse(on & {"boinc_qwen", "boinc_ndlocr", "image"}, on)
        on = self.select("scripts/ci/ocr-engine-cgroup-smoke.py")
        self.assertIn("ocr_worker", on)
        self.assertNotIn("image", on)
        on = self.select("ocr/contract/fixtures/corrupt.png")
        self.assertIn("ocr_worker", on)
        for path in [
            "scripts/ci/ocr-engine-contract/Containerfile",
            "scripts/ci/ocr-engine-contract/contract-test-adapter.sh",
        ]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertIn("ocr_worker", on)
                self.assertNotIn("image", on)
                self.assertNotIn("contrib", on)

    def test_a_toolchain_change_runs_every_build(self):
        on = self.select("rust-toolchain.toml")
        self.assertGreaterEqual(on, {"ocr_worker"} | BOINC_IMAGES | DASHBOARD | NATIVE)

    def test_the_docker_ignore_file_runs_every_image_but_not_the_dashboard(self):
        on = self.select(".dockerignore")
        self.assertGreaterEqual(on, BOINC_IMAGES)
        self.assertFalse(on & (DASHBOARD | {"ocr_worker"}), on)

    def test_a_dockerfile_under_docker_runs_the_image_job(self):
        for path in ["docker/Dockerfile.api", "docker/Dockerfile.ingest", "docker/Dockerfile.ja-ocr"]:
            with self.subTest(path=path):
                self.assertIn("image", self.select(path))

    def test_a_pull_request_builds_only_the_images_its_change_reaches(self):
        api, ingest, ja_ocr = (["api"], ["ingest"], ["ja-ocr"])
        for paths, images in [
            # #1528: the site's no-JS fallback, its end-to-end tests and its design note.
            (["crates/usnm-api/src/site.rs", "web/index.html", "web/e2e/seo.spec.ts",
              "docs/design/09-operations-security-cost.md"], api),
            (["crates/usnm-api/src/main.rs"], api),
            (["docker/Dockerfile.api"], api),
            (["crates/usnm-ingest/src/lib.rs"], ingest),
            (["crates/usnm-ocr-route/src/lib.rs"], ["api", "ingest"]),
            (["infra/quickwit-image.json"], ingest),
            (["docker/Dockerfile.ingest"], ingest),
            (["ocr/ja-ocr/jaocr.py"], ja_ocr),
            (["docker/Dockerfile.ja-ocr"], ja_ocr),
            (["scripts/data/build-page-language-words.py"], ja_ocr),
            (["crates/usnm-core/src/lib.rs"], ["api", "ingest"]),
            (["ops/index-history.json"], ["api", "ingest"]),
            # The Japanese OCR image's tests read the Rust port's word list.
            (["crates/usnm-core/data/page-language-words.txt"], ALL_IMAGES),
            ([".dockerignore"], ALL_IMAGES),
            # The image job itself, and what only publishing reads: every image.
            ([".github/actions/build-check-image/action.yml"], ALL_IMAGES),
            (["scripts/ci/roll-api.sh"], ALL_IMAGES),
        ]:
            with self.subTest(paths=paths):
                self.assertIn("image", self.select(*paths, event="pull_request"))
                self.assertEqual(self.images, images)
        for path in ["crates/usnm-boinc/src/lib.rs", "scripts/onprem/queue/setup.sql"]:
            with self.subTest(path=path):
                self.assertNotIn("image", self.select(path, event="pull_request"))
                self.assertEqual(self.images, [])

    def test_a_pull_request_builds_one_qwen_model_for_the_shared_build(self):
        # #1585: 2b and 8b compile the same usnm-boinc. The toolchain and the build context's
        # filter reach only that build stage, so a pull request builds the first.
        for path in ["rust-toolchain.toml", ".dockerignore"]:
            with self.subTest(path=path):
                self.assertIn("boinc_qwen", self.select(path, event="pull_request"))
                self.assertEqual(self.qwen_models, ["2b"])

    def test_a_crate_change_builds_the_boinc_images_on_main_not_on_the_pull_request(self):
        # #1585: a change that reaches the images only through the crates (a crate, a file the
        # crates embed outside the images' directories) builds them once, after the merge.
        for path in ["crates/usnm-boinc/src/lib.rs", "crates/usnm-core/src/lib.rs",
                     "boinc/apps/usnm_qwen_benchmark_in", "fixtures/ocr-gold/bundle-v1.lock.json",
                     "ocr/routing/routes.toml"]:
            with self.subTest(path=path):
                on = self.select(path, event="pull_request")
                self.assertFalse(on & {"boinc_worker", "boinc_qwen", "boinc_ndlocr"}, on)
                on = self.select(path)
                self.assertGreaterEqual(on, {"boinc_worker", "boinc_qwen", "boinc_ndlocr"})
                # Main builds the first model, which the change reaches as the second.
                self.assertEqual(self.qwen_models, ["2b"])
        # The native apps keep the crate closure on a pull request.
        self.assertIn("boinc_ocr_native", self.select("crates/usnm-ocr-app/src/main.rs", event="pull_request"))

    def test_a_pull_request_builds_arm64_only_for_the_worker_recipe(self):
        for paths, arches in [
            (["ocr/engines/tesseract/models.lock"], ["amd64"]),
            (["ocr/engines/engines.toml"], ["amd64"]),
            (["boinc/scripts/smoke-worker.py"], ["amd64"]),
            (["boinc/apps/Containerfile"], WORKER_ARCHES),
            (["ocr/engines/tesseract/Containerfile"], WORKER_ARCHES),
            (["ocr/engines/tesseract/base.lock"], WORKER_ARCHES),
            (["scripts/ci/tesseract-base.sh"], WORKER_ARCHES),
            ([".dockerignore"], WORKER_ARCHES),
            ([".github/workflows/boinc-worker.yml"], WORKER_ARCHES),
            ([".github/actions/boinc-worker-build/action.yml"], WORKER_ARCHES),
            (["crates/usnm-boinc/src/lib.rs"], []),
        ]:
            with self.subTest(paths=paths):
                self.select(*paths, event="pull_request")
                self.assertEqual(self.worker_arches, arches)
        # select() checks main builds both whenever the worker builds.
        self.assertIn("boinc_worker", self.select("ocr/engines/tesseract/models.lock"))

    def test_a_pull_request_builds_every_model_for_what_sets_them_apart(self):
        for paths, models in [
            (["boinc/apps/qwen/Containerfile"], QWEN_MODELS),
            (["boinc/scripts/qwen_disk.py"], QWEN_MODELS),
            (["boinc/scripts/qwen_cold_cache.py"], QWEN_MODELS),
            # usnm-boinc embeds these pins too, which reaches the other image on main only.
            (["boinc/apps/qwen/weights.lock"], QWEN_MODELS),
            (["boinc/apps/qwen/disk-policy.json"], QWEN_MODELS),
            (["boinc/apps/surya/engine.lock"], []),
            (["crates/usnm-boinc/src/lib.rs", "boinc/apps/qwen/Containerfile"], QWEN_MODELS),
            ([".github/workflows/boinc-qwen.yml"], QWEN_MODELS),
            ([".github/actions/boinc-qwen-build/action.yml"], QWEN_MODELS),
            (["docs/boinc/apps/quality.md", "boinc/apps/qwen/README.md"], []),
        ]:
            with self.subTest(paths=paths):
                self.select(*paths, event="pull_request")
                self.assertEqual(self.qwen_models, models)

    def test_a_pull_request_that_runs_everything_builds_every_model(self):
        path = ".github/workflows/ci.yml"
        self.select((path, "# touched\n" + (ROOT / path).read_text()), event="pull_request")
        self.assertIn("running everything: workflow changed", self.log)
        self.assertEqual(self.qwen_models, QWEN_MODELS)

    def test_main_builds_every_image_for_any_image_change(self):
        # select() checks a push's matrix is every image whenever the image job runs.
        for path in ["web/index.html", "ocr/ja-ocr/jaocr.py", "infra/quickwit-image.json"]:
            with self.subTest(path=path):
                self.assertIn("image", self.select(path))

    def test_the_tick_runs_the_tests_of_the_controller_that_follows_it(self):
        self.assertIn("rust", self.select("boinc/scripts/batch_scheduler.py", event="pull_request"))
        self.assertIn(
            "rust", self.select("boinc/scripts/batch-rule-cases.json", event="pull_request")
        )
        self.assertNotIn("rust", self.select("boinc/scripts/archive_history.py", event="pull_request"))

    def test_index_html_runs_the_api_tests(self):
        # #2762 shortened index.html's description past what usnm-api's tests allow, and they
        # were skipped.
        self.assertIn("rust", self.select("web/index.html", event="pull_request"))
        self.assertNotIn("rust", self.select("web/src/App.tsx", event="pull_request"))

    def test_the_queue_job_runs_for_its_crates_and_schemas_only(self):
        for path in ["scripts/onprem/queue/setup.sql", "scripts/onprem/queue/ci-fixture.sh",
                     "scripts/onprem/quality/load.py", "crates/usnm-store/src/lib.rs",
                     "crates/usnm-state/src/lib.rs", "rust-toolchain.toml",
                     "scripts/onprem/fetch/setup.sql", "crates/usnm-ocr-worker/src/fetcher/pg.rs",
                     "scripts/onprem/page-text/setup.sql",
                     "scripts/onprem/queue/controller.sql", "scripts/onprem/queue/refill.sql",
                     "crates/usnm-controller/src/db.rs", "crates/usnm-ocr-local/src/page_table.rs",
                     "crates/usnm-ocr-local/src/page_mirror.rs", "crates/usnm-ocr-local/src/ledger.rs"]:
            with self.subTest(path=path):
                self.assertIn("queue", self.select(path, event="pull_request"))
        # The queue's scripts are no crate's input, so they don't run the Rust job.
        self.assertNotIn("rust", self.select("scripts/onprem/quality/rank.sql", event="pull_request"))
        for path in ["crates/usnm-api/src/main.rs", "crates/usnm-ingest/src/lib.rs",
                     "crates/usnm-ocr-dash/src/html.rs", "web/index.html"]:
            with self.subTest(path=path):
                self.assertNotIn("queue", self.select(path, event="pull_request"))

    def test_a_workflow_or_its_action_runs_only_its_own_job(self):
        for path, job in [
            (".github/workflows/boinc-worker.yml", "boinc_worker"),
            (".github/actions/boinc-worker-build/action.yml", "boinc_worker"),
            (".github/workflows/boinc-qwen.yml", "boinc_qwen"),
            (".github/actions/boinc-qwen-build/action.yml", "boinc_qwen"),
            (".github/workflows/boinc-ndlocr-lite.yml", "boinc_ndlocr"),
            (".github/workflows/boinc-quality-native.yml", "boinc_native"),
            (".github/workflows/boinc-ocr-native.yml", "boinc_ocr_native"),
            (".github/workflows/ocr-dashboard.yml", "ocr_dashboard"),
        ]:
            with self.subTest(path=path):
                on = self.select(path)
                self.assertEqual(on & (BOINC_IMAGES | DASHBOARD | NATIVE | {"ocr_worker"}), {job}, on)

    def test_a_shared_ci_action_runs_the_ci_jobs_that_call_it(self):
        # An action ci.yml calls holds steps of its jobs, so an edit to it must run them, as an
        # edit to the same steps in ci.yml would (the flags each job's `if:` reads).
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        called = {}
        for job in re.findall(r"(?m)^  ([a-z0-9_-]+):$", ci.split("\njobs:\n", 1)[1]):
            text = job_text(ci, job)
            flags = set(re.findall(r"needs\.changes\.outputs\.(\w+)", text))
            if "quickwit_suites" in flags:
                flags.remove("quickwit_suites")
                flags.update({"quickwit_parity", "quickwit_pipeline"})
            if "images" in flags:
                flags.remove("images")
                flags.add("image")
            for action in re.findall(r"uses: \./\.github/actions/([\w-]+)", text):
                called.setdefault(action, set()).update(flags)
        self.assertGreaterEqual(len(called), 3)
        for action, flags in sorted(called.items()):
            # The markdown flag comes from the changed files alone, and the web job, which
            # runs the same check, is forced with it.
            expected = flags - {"markdown"}
            with self.subTest(action=action):
                self.assertTrue((ROOT / ".github/actions" / action / "action.yml").is_file())
                self.assertTrue(expected)
                self.assertGreaterEqual(self.select(f".github/actions/{action}/action.yml"), expected)

    def test_the_native_apps_run_for_the_crates_they_build_and_no_others(self):
        # #744: usnm-core and usnm-overlay are built by both apps and were on no path list.
        for path in ["crates/usnm-core/src/lib.rs", "crates/usnm-overlay/src/lib.rs",
                     "crates/usnm-alto/src/lib.rs", "crates/usnm-ocr-contract/src/lib.rs",
                     "crates/usnm-ocr-quality/src/lib.rs", "crates/usnm-quality-app/src/main.rs",
                     "crates/usnm-qwen-app/src/main.rs"]:
            with self.subTest(path=path):
                self.assertIn("boinc_native", self.select(path))
        for path in ["crates/usnm-ocr-dash/src/html.rs", "crates/usnm-boinc/src/lib.rs",
                     "crates/usnm-ocr-worker/src/lib.rs", "crates/usnm-ingest/src/lib.rs"]:
            with self.subTest(path=path):
                self.assertNotIn("boinc_native", self.select(path))

    def test_the_native_apps_run_for_the_files_they_embed_or_their_tests_read(self):
        for path in ["boinc/apps/qwen/llama.lock", "boinc/apps/qwen/weights.lock", "ocr/contract/v1/schema.json",
                     "boinc/apps/qwen/amd-device-map.cpp", "boinc/apps/qwen/disk-policy.json",
                     "boinc/apps/qwen/libgomp.lock", "boinc/apps/qwen/licenses/gcc-12.3.0/COPYING3",
                     "boinc/scripts/test_amd_device_map.py",
                     "boinc/scripts/patch_amd_vulkan_identity.py", "boinc/scripts/build_amd_vulkan_runtime.ps1",
                     "boinc/scripts/qwen_vulkan_bundle.py", "boinc/scripts/test_qwen_vulkan_bundle.py",
                     "boinc/scripts/qwen_variants.toml",
                     "boinc/infra/boinc/releases/prod-onprem-usnm_qwen-nvidia_vulkan_6gb_8b.json"]:
            with self.subTest(path=path):
                self.assertIn("boinc_native", self.select(path))
        # What only the images embed is not theirs.
        self.assertNotIn("boinc_native", self.select("catalog/overrides/places.json"))

    def test_dashboard_changes_never_skip_the_policy_scans(self):
        # code runs the infra job, whose shared-key and named-argument scans read the crate.
        self.assertIn("code", self.select("crates/usnm-ocr-dash/src/html.rs"))
        self.assertNotIn("infra", self.select("crates/usnm-ocr-dash/tests/render.rs"))

    def test_the_dashboard_manifest_still_runs_the_infra_stack(self):
        # Only src/ and tests/ are exempt: the manifest is not.
        self.assertIn("infra", self.select("crates/usnm-ocr-dash/Cargo.toml"))

    def test_site_and_web_changes_skip_the_infra_stack_but_not_the_policy_scans(self):
        for path in ["crates/usnm-api/src/site.rs", "crates/usnm-api/src/site/social.rs",
                     "web/index.html", "web/src/main.tsx", "web/e2e/seo.spec.ts", "web/package.json"]:
            with self.subTest(path=path):
                on = self.select(path, event="pull_request")
                self.assertIn("code", on)
                self.assertNotIn("infra", on)
        self.assertNotIn("infra", self.select("crates/usnm-api/src/site.rs", "web/index.html",
                                               "crates/usnm-ocr-dash/src/html.rs"))

    def test_other_changes_run_the_infra_stack(self):
        # web/public/ and web/src/examples.json are read by scripts the infra job tests, and
        # test_boinc_scripts.py reads every shell script.
        for path in ["infra/main.bicep", "scripts/ci/changes.sh", "crates/usnm-api/src/status/sanitize.rs",
                     "crates/usnm-api/src/lib.rs", "crates/usnm-api/src/site_shared.rs",
                     "crates/usnm-ocr-contract/src/runs.rs", "Cargo.lock", "web/public/robots.txt",
                     "web/src/examples.json", "web/scripts/build.sh"]:
            with self.subTest(path=path):
                self.assertIn("infra", self.select(path))
        self.assertIn("infra", self.select("web/index.html", "web/public/robots.txt"))

    def test_a_new_blog_post_skips_the_rust_job(self):
        # The API embeds web/src/blog/posts.json, but a new post must not wait on the whole
        # workspace's tests: the web job checks the file's fields, dates and lengths, and the
        # end-to-end job builds the API with it and reads every post's status and head through it.
        for name, paths in [("list alone", ["web/src/blog/posts.json"]),
                            ("new post", ["web/src/blog/posts.json",
                                          "web/src/blog/posts/2026-12-20-update.mdx"])]:
            with self.subTest(name):
                on = self.select(*paths, event="pull_request")
                self.assertNotIn("rust", on)
                self.assertLessEqual({"web", "e2e", "image"}, on)
                self.assertEqual(self.images, ["api"])

    def test_the_fallback_worker_runs_its_own_job_and_the_policy_scans_only(self):
        # #1098: JavaScript, a Wrangler config and a shell script under edge/, which no crate,
        # image or web build reads. Its README is documentation.
        for path in ["edge/fallback-worker/worker.mjs", "edge/fallback-worker/worker.test.mjs",
                     "edge/fallback-worker/wrangler.jsonc", "edge/fallback-worker/deploy.sh"]:
            with self.subTest(path=path):
                self.assertEqual(self.select(path), {"edge", "code", "infra"})
        self.assertEqual(self.select("edge/fallback-worker/README.md"), {"markdown"})

    def test_the_boinc_feed_worker_runs_in_the_edge_job(self):
        # Its tests run in the edge job, by path; its README is documentation.
        for path in ["edge/boinc-feed/worker.mjs", "edge/boinc-feed/worker.test.mjs",
                     "edge/boinc-feed/wrangler.jsonc", "edge/boinc-feed/fixtures/view.json"]:
            with self.subTest(path=path):
                self.assertEqual(self.select(path), {"edge", "code", "infra"})
        self.assertEqual(self.select("edge/boinc-feed/README.md"), {"markdown"})

    def test_the_boinc_mail_worker_runs_in_the_edge_job(self):
        # Its tests run in the edge job, by path; its README is documentation.
        for path in ["edge/boinc-mail/worker.mjs", "edge/boinc-mail/worker.test.mjs",
                     "edge/boinc-mail/terraform/main.tf"]:
            with self.subTest(path=path):
                self.assertEqual(self.select(path), {"edge", "code", "infra"})
        self.assertEqual(self.select("edge/boinc-mail/README.md"), {"markdown"})

    def test_the_validator_container_worker_runs_in_the_edge_job(self):
        # Its route tests run in the edge job, by path; its README is documentation.
        for path in ["edge/validator-container/route.mjs", "edge/validator-container/route.test.mjs",
                     "edge/validator-container/worker.mjs", "edge/validator-container/wrangler.jsonc"]:
            with self.subTest(path=path):
                self.assertIn("edge", self.select(path))
        self.assertEqual(self.select("edge/validator-container/README.md"), {"markdown"})

    def test_the_open_reading_test_runs_in_the_edge_job(self):
        # Its unit tests and its local walk-through run in the edge job; its README is documentation.
        for path in ["edge/bench/worker.mjs", "edge/bench/score.test.mjs", "edge/bench/public/run.py",
                     "edge/bench/schema.sql", "edge/bench/dev/flow.mjs", "edge/bench/deploy.sh"]:
            with self.subTest(path=path):
                self.assertIn("edge", self.select(path))
                self.assertNotIn("check", self.select(path))
        self.assertEqual(self.select("edge/bench/README.md"), {"markdown"})

    def test_the_check_site_runs_its_own_job_and_not_the_fallback_workers(self):
        # #1620: check.usnewsmap.com's Worker, page, language configurations, scripts and tools.
        for path in ["edge/check/worker.mjs", "edge/check/public/index.html", "edge/check/languages/sr.json",
                     "edge/check/wrangler.jsonc", "edge/check/deploy.sh", "edge/check/tools/build_tasks.py"]:
            with self.subTest(path=path):
                selected = self.select(path)
                self.assertIn("check", selected)
                self.assertNotIn("edge", selected)
        self.assertEqual(self.select("edge/check/README.md"), {"markdown"})
        self.assertNotIn("check", self.select("edge/fallback-worker/worker.mjs"))

    def test_other_changes_do_not_run_the_fallback_worker_job(self):
        for path in ["crates/usnm-api/src/main.rs", "web/src/main.tsx", "scripts/onprem/serving/install.sh",
                     "scripts/ci/changes.sh", "docs/design/09-operations-security-cost.md"]:
            with self.subTest(path=path):
                self.assertNotIn("edge", self.select(path))
                self.assertNotIn("check", self.select(path))

    def test_an_edit_inside_the_edge_job_runs_that_job_only(self):
        path = ".github/workflows/ci.yml"
        ci = (ROOT / path).read_text()
        self.select((path, ci))  # this checkout's ci.yml as the base, committed or not
        marker = "      - run: node --test edge/fallback-worker/*.test.mjs\n"
        self.assertIn(marker, ci)
        self.assertEqual(self.select((path, ci.replace(marker, marker + "      # touched\n"))), {"edge"})

    def test_an_edit_inside_the_worker_gate_exercises_every_child_selection(self):
        path = ".github/workflows/ci.yml"
        ci = (ROOT / path).read_text()
        self.select((path, ci))
        marker = "      - name: Every applicable worker and BOINC check must pass\n"
        self.assertEqual(
            self.select((path, ci.replace(marker, marker + "      # touched\n"))),
            {"contrib", "boinc_pages", "ocr_worker", "ocr_dash", "rust"},
        )

    def test_an_edit_inside_the_boinc_pages_job_runs_php_check_only(self):
        path = ".github/workflows/ci.yml"
        ci = (ROOT / path).read_text()
        self.select((path, ci))
        marker = "    name: boinc pages (php lint)\n"
        self.assertEqual(
            self.select((path, ci.replace(marker, marker + "    # touched\n"))),
            {"boinc_pages"},
        )

    def test_an_edit_inside_a_script_shard_also_enables_its_required_gate(self):
        path = ".github/workflows/ci.yml"
        ci = (ROOT / path).read_text()
        self.select((path, ci))
        marker = "      - name: Every selected script module runs in exactly one isolated shard\n"
        self.assertIn(marker, ci)
        self.assertEqual(self.select((path, ci.replace(marker, marker + "        # touched\n"))),
                         {"code", "infra"})

    def test_a_broken_cargo_runs_everything_that_builds_a_crate(self):
        on = self.select("crates/usnm-ocr-dash/src/html.rs", env=self.stub_tool("cargo"))
        self.assertGreaterEqual(on, {"ocr_worker"} | BOINC_IMAGES | DASHBOARD)
        self.assertIn("running boinc_qwen", self.log)

    def test_a_broken_tool_still_runs_the_images_for_a_gold_set_only_change(self):
        # The gold set is left out of the built files, so only the images that embed its lock can
        # run for this change, and only if the failure is handled as such.
        for tool in ("cargo", "perl"):
            with self.subTest(tool=tool):
                on = self.select("fixtures/ocr-gold/bundle-v1.lock.json", env=self.stub_tool(tool))
                self.assertGreaterEqual(on, BOINC_IMAGES | NATIVE | DASHBOARD | {"ocr_worker"})
                if tool == "perl":
                    self.assertIn("can't list what usnm-boinc embed", self.log)
                    self.assertNotIn("cargo metadata failed", self.log)

    def test_a_broken_embed_scan_runs_everything_that_links_a_crate(self):
        on = self.select("crates/usnm-ocr-dash/src/html.rs", env=self.stub_tool("perl"))
        self.assertGreaterEqual(on, {"ocr_worker"} | BOINC_IMAGES | DASHBOARD)

    def test_a_full_workflow_dispatch_runs_every_image(self):
        env = dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                   GITHUB_OUTPUT="/dev/stdout")
        env.pop("CI_SCOPE", None)
        result = subprocess.run(["bash", str(ROOT / "scripts/ci/changes.sh")], cwd=ROOT, env=env,
                                capture_output=True, text=True)
        on = {k for k, v in re.findall(r"^(\w+)=(\w+)$", result.stdout, re.M) if v == "true"}
        self.assertGreaterEqual(on, {"ocr_worker", "infra"} | BOINC_IMAGES | DASHBOARD)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_workspace_setting_runs_every_build(self):
        def append():
            return ("Cargo.toml", (self.repo / "Cargo.toml").read_text()
                    + "\n[profile.test]\noverflow-checks = false\n")
        on = self.select(append())
        self.assertGreaterEqual(on, {"ocr_worker"} | BOINC_IMAGES | DASHBOARD)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_new_crate_outside_every_closure_runs_none_of_them(self):
        crate = self.repo / "crates/zz-new"
        (crate / "src").mkdir(parents=True)
        root = self.repo / "Cargo.toml"
        manifest = ('[package]\nname = "zz-new"\nversion = "0.1.0"\nedition = "2021"\n\n'
                    '[dependencies]\nserde_json.workspace = true\n')
        members = root.read_text().replace("members = [\n", 'members = [\n    "crates/zz-new",\n', 1)
        (crate / "Cargo.toml").write_text(manifest)
        (crate / "src/lib.rs").write_text("")
        root.write_text(members)
        subprocess.run([CARGO, "metadata", "--format-version", "1", "-q"], cwd=self.repo,
                       check=True, capture_output=True)
        # Cargo.lock is written now; the change is committed by select().
        on = self.select("crates/zz-new/src/lib.rs")
        self.assertFalse(on & (BOINC_IMAGES | DASHBOARD | {"ocr_worker"}), on)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_dependency_only_the_dashboard_adds_doesnt_run_the_boinc_images(self):
        manifest = self.repo / "crates/usnm-ocr-dash/Cargo.toml"
        manifest.write_text(manifest.read_text().replace(
            "[dev-dependencies]", "sha2.workspace = true\n\n[dev-dependencies]", 1))
        subprocess.run([CARGO, "metadata", "--format-version", "1", "-q"], cwd=self.repo,
                       check=True, capture_output=True)
        on = self.select(("crates/usnm-ocr-dash/src/lib.rs", ""))
        self.assertGreaterEqual(on, DASHBOARD)
        self.assertFalse(on & (BOINC_IMAGES | {"ocr_worker"}), on)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_release_feature_hidden_by_dev_dependencies_runs_worker_checks(self):
        def tree(edges):
            return subprocess.run(
                [CARGO, "tree", "--locked", "--target", "all", "-p", "usnm-ocr-worker",
                 "-e", edges, "--prefix", "none", "-f", "{p} {f}"],
                cwd=self.repo, check=True, capture_output=True, text=True,
            ).stdout

        tests_before = tree("normal,build,dev")
        release_before = tree("normal,build")
        manifest = self.repo / "Cargo.toml"
        original = manifest.read_text()
        updated = original.replace(
            'tokio = { version = "1", features = ["macros", "rt-multi-thread", "signal"] }',
            'tokio = { version = "1", features = ["macros", "rt-multi-thread", "signal", "test-util"] }',
        )
        self.assertNotEqual(original, updated)
        manifest.write_text(updated)
        self.assertEqual(tree("normal,build,dev"), tests_before)
        self.assertNotEqual(tree("normal,build"), release_before)
        self.assertEqual(git(self.repo, "diff", "--name-only"), "Cargo.toml")
        self.assertIn("ocr_worker", self.select())

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_windows_only_lockfile_bump_runs_the_native_matrix(self):
        def host_tree():
            return subprocess.run(
                [CARGO, "tree", "--locked", "-p", "usnm-quality-app", "-p", "usnm-qwen-app",
                 "-e", "normal,build,dev", "--prefix", "none", "-f", "{p} {f}"],
                cwd=self.repo, check=True, capture_output=True, text=True,
            ).stdout

        before = host_tree()
        for name in WINDOWS_ONLY:
            self.assertNotRegex(before, rf"(?m)^{name} v")
        downgrade_patch(self.repo, *WINDOWS_ONLY)
        self.assertEqual(git(self.repo, "diff", "--name-only"), "Cargo.lock")
        self.assertEqual(host_tree(), before)
        self.assertIn("boinc_native", self.select())
        # The base it checked out to resolve the old lock file is gone again.
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    @unittest.skipUnless(CARGO, "no cargo")
    def test_a_dependency_bump_under_usnm_boinc_runs_the_boinc_images(self):
        lock = (self.repo / "Cargo.lock").read_text()
        version = re.search(r'name = "thiserror"\nversion = "(2\.0\.(\d+))"', lock)
        older = f"2.0.{int(version.group(2)) - 1}"
        subprocess.run([CARGO, "update", "-q", "-p", f"thiserror@{version.group(1)}",
                        "--precise", older], cwd=self.repo, check=True, capture_output=True)
        self.assertGreaterEqual(self.select(), BOINC_IMAGES)


class Wiring(unittest.TestCase):
    """What the selector can't check: the workflows read it, and a skipped job is not a missing
    check."""

    def workflow(self, name: str) -> str:
        return (ROOT / ".github/workflows" / name).read_text()

    def pattern(self, flag: str) -> re.Pattern:
        script = (ROOT / "scripts/ci/changes.sh").read_text()
        value = re.search(rf"(?m)^{flag}=(?:'(.*)'|\$(\w+))$", script)
        self.assertIsNotNone(value, flag)
        return re.compile(value[1]) if value[1] else self.pattern(value[2])

    def caller(self, name: str) -> str:
        """The ci.yml job that calls the workflow file NAME."""
        ci = self.workflow("ci.yml")
        for job in re.findall(r"(?m)^  ([a-z0-9_-]+):$", ci.split("\njobs:\n", 1)[1]):
            text = job_text(ci, job)
            if f"uses: ./.github/workflows/{name}\n" in text + "\n":
                return text
        self.fail(f"ci.yml has no job that calls {name}")

    def test_every_gated_workflow_is_called_from_ci_when_its_output_is_true(self):
        # #1585: a call that `changes` skips takes no runner, where the workflow's own
        # selector job took one on every run.
        for name, flag in GATED_WORKFLOWS.items():
            text = self.caller(name)
            with self.subTest(workflow=name):
                self.assertIn("    needs: changes\n", text)
                self.assertIn(f"needs.changes.outputs.{flag} == 'true'", text)
                self.assertIn("github.event_name != 'workflow_dispatch'" if name in IMAGE_WORKFLOWS
                              else "github.event_name == 'pull_request'", text)
                self.assertIn(f"{flag}: ${{{{ steps.f.outputs.{flag} }}}}",
                              job_text(self.workflow("ci.yml"), "changes"))

    def test_the_selected_lists_reach_the_called_workflows(self):
        ci_changes = job_text(self.workflow("ci.yml"), "changes")
        for name, output, key in [("boinc-worker.yml", "boinc_worker_arches", "arches"),
                                  ("boinc-qwen.yml", "boinc_qwen_models", "models")]:
            with self.subTest(workflow=name):
                self.assertIn(f"{output}: ${{{{ steps.f.outputs.{output} }}}}", ci_changes)
                self.assertIn(f"      {key}: ${{{{ needs.changes.outputs.{output} }}}}\n", self.caller(name))
                text = self.workflow(name)
                self.assertIn(f"    inputs:\n      {key}:\n", text.split("\npermissions:", 1)[0])

    def test_publishing_stays_a_dispatch_only_path_that_ci_never_starts(self):
        # The called files hold the dispatch-only publish jobs, so the caller must allow their
        # `packages: write`; the check jobs keep the file's read-only token, and a dispatch of
        # ci builds none of them.
        for name in IMAGE_WORKFLOWS:
            text = self.workflow(name)
            call = self.caller(name)
            with self.subTest(workflow=name):
                self.assertIn("github.event_name != 'workflow_dispatch'", call)
                self.assertIn("      packages: write\n", call)
                self.assertIn("permissions:\n  contents: read\n", text.split("\njobs:\n", 1)[0])
                self.assertIn("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'",
                              job_text(text, "publish"))
        for name in set(GATED_WORKFLOWS) - set(IMAGE_WORKFLOWS):
            with self.subTest(workflow=name):
                self.assertNotIn("packages: write", self.caller(name))

    def test_called_workflows_still_build_on_a_manual_dispatch(self):
        # What the removed selector did on a dispatch: everything. The dashboard and the native
        # apps have no check/publish split, so their jobs carry no condition at all.
        for name in set(GATED_WORKFLOWS) - set(IMAGE_WORKFLOWS):
            text = self.workflow(name)
            with self.subTest(workflow=name):
                self.assertNotIn("needs.inputs", text)
                jobs = text.split("\njobs:\n", 1)[1]
                self.assertNotRegex(jobs, r"(?m)^    if: ")

    def test_the_boinc_images_build_on_main_after_a_merge(self):
        # #1585: a pull request leaves the crates' reach to main, so main must run the check.
        for name in IMAGE_WORKFLOWS:
            text = self.workflow(name)
            with self.subTest(workflow=name):
                self.assertNotIn("github.event_name == 'pull_request'", self.caller(name))
                self.assertIn("if: github.event_name != 'workflow_dispatch'", job_text(text, "check"))
                # A merge never cancels or queues behind a publish run.
                self.assertIn("github.event_name == 'push' && github.sha || github.ref", text)

    def test_the_worker_check_builds_the_selected_architectures_and_publish_builds_both(self):
        text = self.workflow("boinc-worker.yml")
        check = job_text(text, "check")
        self.assertIn("        arch: ${{ fromJSON(inputs.arches) }}\n", check)
        self.assertNotIn("include:", check)
        self.assertIn("        arch: [amd64, arm64]\n", job_text(text, "publish"))

    def test_the_qwen_pull_request_matrix_follows_the_selector_and_publish_builds_all(self):
        text = self.workflow("boinc-qwen.yml")
        check = job_text(text, "check")
        self.assertIn("        model: ${{ fromJSON(inputs.models) }}\n", check)
        # An `include` adds a combination the selected list leaves out.
        self.assertNotIn("include:", check.split("    steps:", 1)[0])
        publish = job_text(text, "publish").split("    steps:", 1)[0]
        lines = re.findall(r"(?m)^ +model: (.+)$", publish)
        built = [item.strip() for line in lines for item in line.strip("[]").split(",")]
        self.assertEqual(built, QWEN_MODELS)

    def test_ci_reports_every_required_check_on_every_pull_request(self):
        # The names the "Protect main" ruleset requires. A job skipped by its `if:` reports as
        # skipped, which satisfies a required check; a workflow its `paths:` filter skips
        # doesn't report at all, so none of these may sit behind one.
        required = ["changes", "rust (fmt, clippy, test)", "quickwit (parity, ingest release)",
                    "fixtures are reproducible", "container image builds", "infra (bicep lint, build)",
                    "web (lint, typecheck, test, build)", "web end-to-end (Playwright + axe)",
                    "worker and BOINC checks"]
        ci = self.workflow("ci.yml")
        triggers = ci.split("\npermissions:", 1)[0]
        self.assertNotIn("paths", triggers)
        names = re.findall(r"(?m)^    name: (.*)$", ci)
        for check in required:
            with self.subTest(check=check):
                self.assertIn(check, names)
        for name in GATED_WORKFLOWS:
            text = self.workflow(name)
            declared = set(re.findall(r"(?m)^    name: (.*)$", text)) | {job_name for job_name in
                re.findall(r"(?m)^  ([a-z-]+):$", text)}
            self.assertFalse(declared & set(required), name)

    def test_the_edge_job_follows_its_output_and_runs_every_test_file(self):
        ci = self.workflow("ci.yml")
        self.assertIn("edge: ${{ steps.f.outputs.edge }}", job_text(ci, "changes"))
        job = job_text(ci, "edge")
        self.assertIn("    needs: changes\n", job)
        self.assertIn("    if: needs.changes.outputs.edge == 'true'\n", job)
        self.assertIn("shellcheck -x -S warning edge/fallback-worker/deploy.sh", job)
        # `node --test <directory>/` is an error on Node 24, so the job names the test files: the
        # fallback Worker's with a glob, every other edge Worker's by path.
        self.assertIn("node-version: 24", job)
        self.assertIn("      - run: node --test edge/fallback-worker/*.test.mjs\n", job)
        found = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "edge").rglob("*")
                       if p.is_file() and re.search(r"\.test\.(mjs|js|cjs)$", p.name)
                       and not p.relative_to(ROOT).as_posix().startswith("edge/check/"))
        self.assertTrue(found)
        for file in found:
            if re.fullmatch(r"edge/fallback-worker/[^/]+\.test\.mjs", file):
                continue
            self.assertRegex(job, rf"(?m)^      - run: node --test (\S+ )*{re.escape(file)}( |$)", file)

    def test_the_check_site_job_follows_its_output_and_runs_every_test_file(self):
        ci = self.workflow("ci.yml")
        self.assertIn("check: ${{ steps.f.outputs.check }}", job_text(ci, "changes"))
        job = job_text(ci, "check-site")
        self.assertIn("    needs: changes\n", job)
        self.assertIn("    if: needs.changes.outputs.check == 'true'\n", job)
        self.assertIn("node-version: 24", job)
        found = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "edge/check").rglob("*")
                       if p.is_file() and re.search(r"\.test\.(mjs|js|cjs)$", p.name))
        self.assertTrue(found)
        for file in found:
            self.assertRegex(job, rf"(?m)^      - run: node --test (\S+ )*{re.escape(file)}( |$)", file)
        self.assertIn("wrangler@4.154.0 deploy --dry-run", job)
        self.assertIn("shellcheck -x -S warning edge/check/*.sh", job)
        self.assertIn("python3 -m unittest discover -s edge/check/tools", job)

    def test_the_infra_jobs_stack_steps_follow_the_infra_output(self):
        job = job_text(self.workflow("ci.yml"), "infra-checks")
        always = ("actions/checkout", "No shared-key authentication", "Scripts and CLIs take named arguments")
        steps = re.split(r"(?m)^      - ", job.split("    steps:\n", 1)[1])[1:]
        self.assertGreaterEqual(len(steps), 12)  # the split found the steps; script unit tests are one step
        for step in steps:
            if any(marker in step for marker in always):
                self.assertNotIn("outputs.infra", step)
            elif "outputs.ocr_gold" not in step:
                with self.subTest(step=step.splitlines()[0]):
                    self.assertIn("if: needs.changes.outputs.infra == 'true'", step)

    def test_the_exempt_sources_are_read_by_nothing_the_infra_stack_runs(self):
        # changes.sh skips the stack's steps for a change confined to the dashboard crate's src/
        # and tests/, the API's site presentation, or web/ but for web/public/,
        # web/src/examples.json and shell scripts. The two scans in the infra job read every crate
        # and web/; no other script, schema or step may name these. test_head_of_main.py only
        # names a path of them, in a commit of a scratch clone, to see which flags changes.sh sets
        # for it; it reads none of their sources.
        scans = {"scripts/ci/changes.sh", "scripts/ci/test_changes.py", "scripts/ci/no-shared-keys.sh",
                 "scripts/ci/no-positional-args.py", "scripts/ci/test_no_positional_args.py",
                 "scripts/ci/test_head_of_main.py"}
        areas = {
            "dashboard": (re.compile(r"usnm-ocr-dash|usnm_ocr_dash"), set()),
            "site": (re.compile(r"usnm-api/src/site\b|\bsite\.rs\b|join\([^)]*[\"']site[\"']"
                                r"|/ *[\"']site[\"']"), {
                # Run by hand: it writes the examples' summaries there.
                "scripts/examples/collect_summaries.py",
            }),
            "web": (re.compile(r"(?<![\w.-])web/(?!public\b|src/examples\.json)"
                               r"|join\([^)]*[\"']web[\"']|/ *[\"']web[\"']"), {
                # The image job's smoke test, the end-to-end job's API, and a benchmark run by hand.
                "scripts/ci/check-api-image.sh", "scripts/ci/start-api-fixtures.sh",
                "scripts/bench-site-lcp.mjs",
                # A comment, and an assertion's message about web servers.
                "scripts/ops/load-cold-searches.py", "boinc/scripts/db-tls/full.py",
            }),
        }
        for base in ("scripts", "infra"):
            for path in (ROOT / base).rglob("*"):
                rel = str(path.relative_to(ROOT))
                if not path.is_file() or rel in scans or "__pycache__" in rel or rel.endswith(".md"):
                    continue
                try:
                    text = path.read_text()
                except UnicodeDecodeError:
                    continue
                for area, (token, readers) in areas.items():
                    if rel not in readers:
                        with self.subTest(path=rel, area=area):
                            self.assertNotRegex(text, token)
        ci = self.workflow("ci.yml")
        for job in ("infra-checks", "script-tests", "infra"):
            for area, (token, _) in areas.items():
                with self.subTest(job=job, area=area):
                    self.assertNotRegex(job_text(ci, job), token)

    def test_the_dashboard_only_build_keeps_the_release_whole(self):
        ci = self.workflow("ci.yml")
        el9, check, release = (job_text(ci, j) for j in ("ocr-worker-el9", "ocr-worker-check", "ocr-worker-release"))
        # A run that isn't a pull request, or one that changes the worker, builds both binaries.
        self.assertIn("ocr_worker == 'true' || github.event_name != 'pull_request'", el9)
        self.assertIn("-p usnm-ocr-dash", el9)
        self.assertIn("-p usnm-ocr-worker", el9)
        # The release is made from the check job's artifact, so main runs it for either change.
        self.assertIn("ocr_dash == 'true' && github.event_name != 'pull_request'", check)
        self.assertIn("ocr_dash == 'true'", release)
        for file in ["dist/usnm-ocr-worker", "dist/usnm-ocrdash", "dist/usnm-ocr-tesseract.oci.tar.gz",
                     "dist/usnm-ocr-tesseract.image-id"]:
            self.assertIn(file, check)
            self.assertIn(file, release)


def load_tests(loader, tests, pattern):
    """Every class here but BuildInputs, which test_changes_build_inputs.py runs.

    One module runs in one script-test shard, and this one took longer than a third of all the
    script tests together, so its largest class runs as a module of its own. Leaving the class
    out here runs each of its tests once.
    """
    cases = [value for value in globals().values()
             if isinstance(value, type) and issubclass(value, unittest.TestCase) and value is not BuildInputs]
    return unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in cases)


if __name__ == "__main__":
    unittest.main()
