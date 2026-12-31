"""Check that every build of docker_wrapper takes the suspend patch (#2796).

What the patched wrapper does is checked with a real Podman by check_wrapper_suspend.py, which the
contrib-images job of ci.yml runs on the wrapper the server image was built with.
BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit, and the patch is then
checked against that too.
"""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
NAME = "patch-wrapper-suspend.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-suspend")
# The parts of the pinned docker_wrapper.cpp the patch replaces.
SOURCE = "#include <cstdio>\n" + "".join(old for old, _ in PATCH.REPLACEMENTS)

# How BOINC's DOCKER_CONN::command() runs a command on each system, and what it returns.
# Mac: client/Run_Podman.cpp joins its arguments, runs them in a second shell and returns 0.
SYSTEMS = {
    "linux": ("", 'podman %s 2>&1', "status"),
    "windows": ("", 'podman %s 2>&1; echo EOM', "0"),
    "mac": ("#define __APPLE__ 1", './Run_Podman podman %s 2>&1', "status"),
    "mac with docker": ("#define __APPLE__ 1", 'docker %s 2>&1', "status"),
}
CALLER = r'''#include <cstdio>
#include <cstring>
#include <string>
#include <vector>
using std::string; using std::vector;
#undef __APPLE__
%(define)s
enum DOCKER_TYPE { DOCKER, PODMAN };
static DOCKER_TYPE docker_type = %(type)s;
struct { int command(const char *cmd, vector<string> &out, bool) {
    char buf[1024];
    snprintf(buf, sizeof(buf), "%(command)s", cmd);
    FILE *f = popen(buf, "r");
    while (fgets(buf, sizeof(buf), f)) out.push_back(buf);
    int status = pclose(f);
    (void)status;
    return %(result)s;
} } docker_conn;
static bool output_has_str(vector<string> &out, const char *s) {
    for (const string& line: out) if (strstr(line.c_str(), s)) return true;
    return false;
}
%(function)s
int main(int, char **argv) {
    vector<string> out;
    int retval = checked_command(argv[1], out, false);
    for (const string& line: out) printf("%%s", line.c_str());
    return retval ? 1 : 0;
}
'''


class Suspend(unittest.TestCase):
    def test_a_failed_command_is_noticed_on_every_system(self):
        """A failed look at the container that seems to work says there is none, and its work goes on."""
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for name, text in {"Run_Podman": 'sh -c "$*"\nexit 0',
                               "podman": 'echo "args: $*"\n[ ! -e fail ] || { echo "Error: no" >&2; exit 125; }'}.items():
                (folder / name).write_text(f"#!/bin/sh\n{text}\n")
                (folder / name).chmod(0o755)
            (folder / "docker").symlink_to("podman")
            env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"}
            for system, (define, command, result) in SYSTEMS.items():
                (folder / "caller.cpp").write_text(CALLER % {
                    "define": define, "command": command, "result": result, "function": PATCH.CHECKED_COMMAND,
                    "type": "DOCKER" if "docker" in system else "PODMAN"})
                subprocess.run(["c++", "-std=c++11", "-o", "caller", "caller.cpp"], cwd=folder, check=True)
                for fails in (False, True):
                    with self.subTest(system, fails=fails):
                        (folder / "fail").touch() if fails else (folder / "fail").unlink(missing_ok=True)
                        run = subprocess.run(["./caller", "pause abc"], cwd=folder, env=env, capture_output=True, text=True)
                        self.assertEqual(run.returncode, 1 if fails else 0, run.stdout)
                        # Podman gets its own arguments and nothing of ours.
                        self.assertEqual(run.stdout.splitlines()[0], "args: pause abc")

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
        self.assertIn("boinc/scripts/check-wrapper-suspend.sh --expect all --image usnm-boinc-server:check\n", ci)
        self.assertIn("ways=(frozen-crun killed-crun paused-crun frozen-runc paused-runc) ",
                      (HERE / "check-wrapper-suspend.sh").read_text())

    def test_an_ocr_image_is_checked_under_the_wrapper_before_it_is_pushed(self):
        github = HERE.parents[1] / ".github"
        build = (github / "actions/boinc-worker-build/action.yml").read_text()
        self.assertIn('boinc/scripts/check-ocr-image.sh --image "$IMAGE_TAG" --wrapper boinc-wrapper/docker_wrapper ', build)
        publish = (github / "workflows/boinc-worker.yml").read_text().split("\n  publish:\n")[1]
        self.assertLess(publish.index("uses: ./.github/actions/boinc-worker-build"), publish.index("docker push"))
        self.assertLess(publish.index("wrapper_tests: 'yes'"), publish.index("docker push"))

    def test_the_release_checks_look_for_what_the_patch_adds(self):
        for system in ("linux", "mac", "windows"):
            mark = load(f"check-{system}-wrapper").PATCH_MARKS[NAME].decode()
            self.assertIn(mark, PATCH.patch_source(SOURCE))
            self.assertNotIn(mark, SOURCE)

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_all_the_wrapper_patches(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        for name in ("patch-mac-wrapper", "patch-wrapper-temporary-exit", "patch-wrapper-cpu-limit",
                     "patch-wrapper-build-retry", "patch-wrapper-suspend", "patch-wrapper-start-retry"):
            source = load(name).patch_source(source)


if __name__ == "__main__":
    unittest.main()
