"""Run the patched end of docker_wrapper's main loop as compiled C++.

A task that asked for a temporary exit must leave no finish file: the client keeps that file
across the restart and aborts the task for it (#2732). BOINC_SOURCE_ROOT, when set, names a
checkout of the pinned BOINC commit, and the patch is then checked against that too.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-temporary-exit")

# The parts of the pinned docker_wrapper.cpp the patch touches, as they are there.
SOURCE = r'''
JOB_STATUS poll_app() {
    return next_status;
}
void main_loop() {
            switch(poll_app()) {
            case JOB_FAIL:
                container_op("kill");
                cleanup();
                boinc_finish(1);
                break;
            case JOB_SUCCESS:
                // JOB_SUCCESS means the container exited.
                // Forward the exit code of the container.
                //
                cleanup();
                boinc_finish(container_exit_code);
                break;
            default:
                // in progress
                break;
            }
}
'''

# What the wrapper gets from BOINC's library: boinc_finish() writes the finish file.
HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <unistd.h>
#define TEMPORARY_EXIT_FILE "boinc_temporary_exit"
enum JOB_STATUS { JOB_IN_PROGRESS, JOB_SUCCESS, JOB_FAIL };
static JOB_STATUS next_status;
static int container_exit_code;
static bool boinc_file_exists(const char* path) { return access(path, F_OK) == 0; }
static void cleanup() {}
static void container_op(const char*) {}
static void boinc_finish(int status) {
    FILE* f = fopen("boinc_finish_called", "w");
    fprintf(f, "%d\n", status);
    fclose(f);
    exit(status);
}
'''
MAIN = r'''
int main(int, char** argv) {
    next_status = argv[1][0] == 'f' ? JOB_FAIL : JOB_SUCCESS;
    container_exit_code = atoi(argv[2]);
    main_loop();
    return 99;
}
'''


class TemporaryExit(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        patched = PATCH.patch_source(SOURCE)
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(patched)
        with self.assertRaisesRegex(ValueError, "expected exactly 1"):
            PATCH.patch_source(SOURCE.replace("boinc_finish(container_exit_code)", "boinc_finish(0)"))

    def test_both_builds_apply_the_patch(self):
        name = "patch-wrapper-temporary-exit.py"
        containerfile = (HERE.parent / "images/base/Containerfile").read_text()
        self.assertLess(containerfile.index(f"python3 /opt/usnm-build/{name}"),
                        containerfile.index("make -C /usr/local/boinc/samples/docker_wrapper"))
        mac = (HERE / "build-mac-wrapper.sh").read_text()
        self.assertLess(mac.index(name), mac.index("Makefile_mac"))
        # The base image is rebuilt when the patch changes.
        self.assertIn(f"HEAD:boinc/scripts/{name}", (HERE / "build-boinc-images.sh").read_text())

    def test_the_release_checks_look_for_what_the_patch_adds(self):
        for system in ("linux", "mac", "windows"):
            mark = load(f"check-{system}-wrapper").PATCH_MARKS["patch-wrapper-temporary-exit.py"].decode()
            self.assertIn(mark, PATCH.patch_source(SOURCE))
            self.assertNotIn(mark, SOURCE)

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_this_patch_and_the_mac_one(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        PATCH.patch_source(load("patch-mac-wrapper").patch_source(source))

    @unittest.skipUnless(shutil.which("g++"), "needs g++")
    def test_a_postponed_task_leaves_no_finish_file_and_any_other_does(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            def build(name, source):
                cpp = root / f"{name}.cpp"
                cpp.write_text(HARNESS + source + MAIN)
                subprocess.run(["g++", "-o", root / name, cpp], check=True)

            build("stock", SOURCE)
            build("patched", PATCH.patch_source(SOURCE))

            def end(binary, how, code, asked):
                slot = Path(tempfile.mkdtemp(dir=root))
                request = slot / "boinc_temporary_exit"
                if asked:
                    request.write_text("180\nnot enough memory\n")
                status = subprocess.run([root / binary, how, str(code)], cwd=slot, stderr=subprocess.DEVNULL).returncode
                crashed = binary == "patched" and how == "ended" and code not in (0, 137, 143)
                self.assertEqual(request.exists(), asked and not crashed, "the client reads the request")
                self.assertEqual((slot / "usnm_wrapper_stopped").exists(),
                                 binary == "patched" and how == "failed" and asked)
                return status, (slot / "boinc_finish_called").exists()

            self.assertEqual(end("stock", "ended", 0, True), (0, True))  # the fault
            for how, code in [("ended", 0), ("ended", 137), ("ended", 143), ("failed", 0)]:
                with self.subTest(how=how, code=code):
                    self.assertEqual(end("patched", how, code, True), (0, False))
                    self.assertEqual(end("patched", how, code, False), (1 if how == "failed" else code, True))
            for code in (1, 101, 134, 139):  # the worker failed or crashed
                for asked in (True, False):
                    with self.subTest(code=code, asked=asked):
                        self.assertEqual(end("patched", "ended", code, asked), (code, True))


if __name__ == "__main__":
    unittest.main()
