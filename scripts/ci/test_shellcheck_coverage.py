"""Every shell script under scripts/ci/ is shellchecked in a workflow, or says why not.

These scripts decide what CI runs, build and check the images, and gate merges, so a quoting
or unset-variable slip in one fails quietly. A script is covered when a `shellcheck` command in a
workflow or composite action names it, by path or by a glob that matches it. Otherwise it must
be in NOT_CHECKED below, which can only shrink: a script that becomes covered, or is deleted,
has to be removed from the list. scripts/ci/workflow_commands.py reads the commands.
"""
import glob
import importlib.util
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("workflow_commands", Path(__file__).with_name("workflow_commands.py"))
workflow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow)
NOT_CHECKED = "not yet shellchecked"
# Script -> why no workflow shellchecks it.
ALLOWED_UNCHECKED = {rel: NOT_CHECKED for rel in (
    "scripts/ci/apt-base.sh",
    "scripts/ci/base-images.sh",
    "scripts/ci/build-bicep.sh",
    "scripts/ci/changes.sh",
    "scripts/ci/check-api-image.sh",
    "scripts/ci/check-bicep-version.sh",
    "scripts/ci/check-boinc-server-image.sh",
    "scripts/ci/check-ingest-image.sh",
    "scripts/ci/check-ja-ocr-image.sh",
    "scripts/ci/codeql-languages.sh",
    "scripts/ci/commit-image-tags.sh",
    "scripts/ci/head-of-main.sh",
    "scripts/ci/indexnow.sh",
    "scripts/ci/install-bicep.sh",
    "scripts/ci/install-quickwit.sh",
    "scripts/ci/lint-bicep.sh",
    "scripts/ci/no-private-addresses.sh",
    "scripts/ci/no-shared-keys.sh",
    "scripts/ci/ocr-engine-contract/contract-test-adapter.sh",
    "scripts/ci/ocr-worker-release.sh",
    "scripts/ci/quickwit-image.sh",
    "scripts/ci/roll-api.sh",
    "scripts/ci/start-api-fixtures.sh",
    "scripts/ci/tesseract-base.sh",
    "scripts/ci/web-e2e.sh",
)}


def ci_scripts():
    out = subprocess.run(["git", "ls-files", "-z", "scripts/ci"], cwd=ROOT, check=True,
                         capture_output=True, text=True).stdout
    return sorted(n for n in out.split("\0") if n.endswith(".sh") and (ROOT / n).exists())


def shellchecked(steps=None, root=ROOT):
    """Files a `shellcheck` command of the workflows and actions names, directly or by glob,
    from the directory its step runs in. Only a command counts: not a comment, a step name or
    text another command prints."""
    covered = set()
    for directory, script in (workflow.ci_steps() if steps is None else steps):
        for directories, words in workflow.commands(directory, script):
            if workflow.program(words) != "shellcheck":
                continue
            for word in words[1:]:
                for path in filter(None, (workflow.join(d, word) for d in directories)):
                    covered.update(Path(g).as_posix() for g in glob.glob(path, root_dir=root, recursive=True))
    return covered


class ShellcheckCoverage(unittest.TestCase):
    def test_every_ci_script_is_shellchecked_or_says_why_not(self):
        covered = shellchecked()
        missing = [s for s in ci_scripts() if s not in covered and s not in ALLOWED_UNCHECKED]
        self.assertEqual(missing, [], "\n".join(
            f"{s} is not shellchecked. Fix it one of two ways: add it to a `shellcheck -x -S warning` "
            "step in a workflow, or list it in ALLOWED_UNCHECKED in "
            "scripts/ci/test_shellcheck_coverage.py with the reason." for s in missing))

    def test_allowlist_holds_only_existing_unchecked_scripts(self):
        covered, tracked = shellchecked(), set(ci_scripts())
        for rel, why in ALLOWED_UNCHECKED.items():
            with self.subTest(path=rel):
                self.assertTrue(why.strip())
                self.assertIn(rel, tracked, f"{rel} is gone: remove it from ALLOWED_UNCHECKED")
                self.assertNotIn(rel, covered, f"{rel} is shellchecked now: remove it from ALLOWED_UNCHECKED")

    def test_reads_paths_globs_and_continuation_lines(self):
        steps = workflow.run_steps(
            "steps:\n"
            "  - name: shellcheck scripts/ci/web-e2e.sh\n"
            "    run: |\n"
            "      shellcheck -x -S warning scripts/ci/roll-api.sh \\\n"
            "        scripts/ci/check-*-image.sh\n"
            "      # shellcheck scripts/ci/indexnow.sh\n"
            "      echo \"shellcheck scripts/ci/changes.sh\"\n"
            "      echo shellcheck scripts/ci/head-of-main.sh && shellcheck scripts/ci/apt-base.sh\n"
            "  - working-directory: scripts\n"
            "    run: shellcheck ci/lint-bicep.sh ../scripts/ci/build-bicep.sh\n")
        covered = shellchecked(steps)
        for rel in ("scripts/ci/roll-api.sh", "scripts/ci/check-api-image.sh", "scripts/ci/apt-base.sh",
                    "scripts/ci/lint-bicep.sh", "scripts/ci/build-bicep.sh"):
            self.assertIn(rel, covered)
        # A step name, a comment and text that another command prints are not commands.
        for rel in ("scripts/ci/web-e2e.sh", "scripts/ci/indexnow.sh", "scripts/ci/changes.sh",
                    "scripts/ci/head-of-main.sh"):
            self.assertNotIn(rel, covered)


if __name__ == "__main__":
    unittest.main()
