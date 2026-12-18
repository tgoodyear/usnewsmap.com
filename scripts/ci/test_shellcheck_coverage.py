"""Every shell script under scripts/ci/ is shellchecked in a workflow, or says why not.

These scripts decide what CI runs, build and check the images, and gate merges, so a quoting
or unset-variable slip in one fails quietly. A script is covered when a `shellcheck` command in a
workflow or composite action names it, by path or by a glob that matches it. Otherwise it must
be in NOT_CHECKED below, which can only shrink: a script that becomes covered, or is deleted,
has to be removed from the list.
"""
import glob
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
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


def shellchecked(workflows=None):
    """Files named, directly or by glob, in a `shellcheck` command of the workflows and actions."""
    paths = workflows or (sorted((ROOT / ".github/workflows").glob("*.yml"))
                          + sorted((ROOT / ".github/actions").glob("*/action.yml")))
    text = re.sub(r"\\\n\s*", " ", "\n".join(p.read_text() for p in paths))
    covered = set()
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for m in re.finditer(r"\bshellcheck\b([^\n|;&]*)", line):
            for token in m.group(1).split():
                if token.startswith("-") or token.startswith("$"):
                    continue
                covered.update(Path(g).as_posix() for g in glob.glob(token.strip("\"'"), root_dir=ROOT, recursive=True))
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
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            wf = Path(d) / "w.yml"
            wf.write_text('- run: shellcheck -x -S warning scripts/ci/roll-api.sh \\\n    scripts/ci/check-*-image.sh\n'
                          '# shellcheck scripts/ci/web-e2e.sh\n- run: echo shellcheck is nice\n')
            covered = shellchecked([wf])
        self.assertIn("scripts/ci/roll-api.sh", covered)
        self.assertIn("scripts/ci/check-api-image.sh", covered)
        self.assertNotIn("scripts/ci/web-e2e.sh", covered)  # a comment is not a step
        self.assertNotIn("scripts/ci/changes.sh", covered)


if __name__ == "__main__":
    unittest.main()
