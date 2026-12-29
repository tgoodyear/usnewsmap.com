"""Check that every build of docker_wrapper takes the suspend patch (#2796).

What the patched wrapper does is checked with a real Podman by check_wrapper_suspend.py, which the
contrib-images job of ci.yml runs on the wrapper the server image was built with.
BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit, and the patch is then
checked against that too.
"""
import importlib.util
import os
from pathlib import Path
import unittest

HERE = Path(__file__).resolve().parent
NAME = "patch-wrapper-suspend.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-suspend")
# The parts of the pinned docker_wrapper.cpp the patch replaces, and the unpause it keeps.
SOURCE = "#include <cstdio>\n" + "".join(old for old, _ in PATCH.REPLACEMENTS) + 'retval = container_op("unpause");\n'


class Suspend(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        patched = PATCH.patch_source(SOURCE)
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(patched)
        for old, _ in PATCH.REPLACEMENTS:
            with self.subTest(old), self.assertRaisesRegex(ValueError, "expected exactly 1"):
                PATCH.patch_source(SOURCE.replace(old, "", 1))
        # A pause in a new place would have no fallback.
        with self.assertRaisesRegex(ValueError, "unexpected number"):
            PATCH.patch_source(SOURCE + 'container_op("pause");\n')

    def test_all_builds_apply_the_patch_and_ci_runs_the_wrapper(self):
        containerfile = (HERE.parent / "images/base/Containerfile").read_text()
        self.assertLess(containerfile.index(f"python3 /opt/usnm-build/{NAME}"),
                        containerfile.index("make -C /usr/local/boinc/samples/docker_wrapper"))
        mac = (HERE / "build-mac-wrapper.sh").read_text()
        self.assertLess(mac.index(NAME), mac.index("Makefile_mac"))
        workflows = HERE.parents[1] / ".github/workflows"
        self.assertIn(NAME, (workflows / "boinc-mac-wrapper.yml").read_text())
        # The base image is rebuilt when the patch changes.
        self.assertIn(f"HEAD:boinc/scripts/{NAME}", (HERE / "build-boinc-images.sh").read_text())
        ci = (workflows / "ci.yml").read_text()
        self.assertTrue('for way in frozen killed paused; do\n            boinc/scripts/check-wrapper-suspend.sh "$way" ' in ci)

    def test_the_release_checks_look_for_what_the_patch_adds(self):
        for system in ("linux", "mac", "windows"):
            mark = load(f"check-{system}-wrapper").PATCH_MARKS[NAME].decode()
            self.assertIn(mark, PATCH.patch_source(SOURCE))
            self.assertNotIn(mark, SOURCE)

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_all_the_wrapper_patches(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        for name in ("patch-mac-wrapper", "patch-wrapper-temporary-exit", "patch-wrapper-cpu-limit",
                     "patch-wrapper-build-retry", "patch-wrapper-suspend"):
            source = load(name).patch_source(source)


if __name__ == "__main__":
    unittest.main()
