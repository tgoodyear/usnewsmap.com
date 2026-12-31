"""Check that every build of docker_wrapper takes the start retry patch, and run what it adds.

BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit; test_patch_wrapper_suspend.py
then checks this patch against it, after all the others.
"""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
NAME = "patch-wrapper-start-retry.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-start-retry")
# The parts of docker_wrapper.cpp the patch replaces, as they are after the other patches.
SOURCE = "".join(old for old, _ in PATCH.REPLACEMENTS)

# The two ways out, as BOINC's library ends the process.
HARNESS = r'''#include <cstdio>
#include <cstdlib>
#define TEMPORARY_EXIT_FILE "boinc_temporary_exit"
static void boinc_finish(int status) { exit(status); }
static int boinc_temporary_exit(int delay, const char* reason) {
    FILE* f = fopen(TEMPORARY_EXIT_FILE, "w");
    fprintf(f, "%d\n%s\n", delay, reason);
    fclose(f);
    exit(0);
}
'''


class StartRetry(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        patched = PATCH.patch_source(SOURCE)
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(patched)
        for old, _ in PATCH.REPLACEMENTS:
            with self.subTest(old), self.assertRaisesRegex(ValueError, "expected exactly 1"):
                PATCH.patch_source(SOURCE.replace(old, "", 1))

    def test_the_container_is_removed_before_the_task_waits(self):
        patched = PATCH.patch_source(SOURCE)
        self.assertEqual(patched.count("            cleanup();\n            retry_start_later();\n"), 2)
        # Only a container nobody could ask about may still have been reading a page.
        self.assertEqual(patched.count(
            "            cleanup();\n            note_wrapper_stopped();\n            retry_start_later();\n"), 1)
        self.assertNotIn("cleanup();\n            boinc_finish(1);", patched)

    def test_all_builds_apply_the_patch_last(self):
        for path, build in ((HERE.parent / "images/base/Containerfile", "make -C /usr/local/boinc/samples/docker_wrapper"),
                            (HERE / "build-mac-wrapper.sh", "Makefile_mac"),
                            (HERE / "build-windows-wrapper.ps1", "libboinc.vcxproj")):
            with self.subTest(path.name):
                text = path.read_text()
                self.assertLess(text.rindex("patch-wrapper-suspend.py"), text.rindex(NAME))
                self.assertLess(text.rindex(NAME), text.index(build))
        workflows = HERE.parents[1] / ".github/workflows"
        for system in ("mac", "windows"):
            self.assertIn(NAME, (workflows / f"boinc-{system}-wrapper.yml").read_text())
        # The base image is rebuilt when the patch changes.
        self.assertIn(f"HEAD:boinc/scripts/{NAME}", (HERE / "build-boinc-images.sh").read_text())

    def test_the_release_checks_look_for_what_the_patch_adds(self):
        for system in ("linux", "mac", "windows"):
            mark = load(f"check-{system}-wrapper").PATCH_MARKS[NAME].decode()
            self.assertIn(mark, PATCH.patch_source(SOURCE))
            self.assertNotIn(mark, SOURCE)

    @unittest.skipUnless(shutil.which("g++"), "needs g++")
    def test_a_task_waits_three_times_and_then_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            slot = Path(folder)
            (slot / "end.cpp").write_text(HARNESS + PATCH.FUNCTION + 
                                            "int main(int argc, char**) {\n"
                                            "    if (argc > 1) note_wrapper_stopped();\n"
                                            "    retry_start_later();\n    return 99;\n}\n")
            subprocess.run(["g++", "-o", "end", "end.cpp"], cwd=slot, check=True)
            request, count = slot / "boinc_temporary_exit", slot / "usnm_start_failures"

            def end():
                request.unlink(missing_ok=True)  # the client deletes it when it restarts the task
                status = subprocess.run(["./end"], cwd=slot, stderr=subprocess.DEVNULL).returncode
                return status, request.exists() and int(request.read_text().split()[0])

            self.assertEqual([end() for _ in range(5)],
                             [(0, 600), (0, 1200), (0, 1800), (1, False), (1, False)])
            # A request the worker left doesn't keep a task that has used its tries.
            request.write_text("300\n")
            self.assertEqual(subprocess.run(["./end"], cwd=slot, stderr=subprocess.DEVNULL).returncode, 1)
            self.assertFalse(request.exists())
            for broken in ("", "x", "-1\n"):
                with self.subTest(broken):
                    count.write_text(broken)
                    self.assertEqual(end(), (1, False))
            count.unlink()
            count.mkdir()  # the count can't be written
            self.assertEqual(end(), (1, False))
            count.rmdir()
            count.symlink_to(count.name)  # it exists, but opening it fails, for root too
            self.assertEqual(end(), (1, False))
            count.unlink()

            marker = slot / "usnm_wrapper_stopped"
            self.assertEqual(end(), (0, 600))
            self.assertFalse(marker.exists())
            subprocess.run(["./end", "stopped"], cwd=slot, stderr=subprocess.DEVNULL, check=True)
            self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
