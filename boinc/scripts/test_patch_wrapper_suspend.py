"""Check that every build of docker_wrapper takes the suspend patch (#2796).

What the patched wrapper does is checked with a real Podman by check_wrapper_suspend.py, which the
contrib-images job of ci.yml runs on the wrapper the server image was built with.
BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit, and the patch is then
checked against that too.
"""
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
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

# Prints whether the process argv[1] or a descendant is stopped, freezes them all, prints the result
# and their states, and lets them carry on. The container's first process is named directly, without Podman.
FREEZER = r'''#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <utility>
#include <vector>
#include <dirent.h>
#include <unistd.h>
using std::string; using std::vector;
static bool sent_stop = false;
static int root_pid;
static int container_pid() { return root_pid; }
%s
int main(int, char **argv) {
    root_pid = atoi(argv[1]);
    printf("%%s ", container_frozen() ? "frozen" : "running");
    int retval = freeze_container();
    vector<int> tree;
    process_tree(root_pid, tree);
    printf("%%d ", retval);
    for (int pid: tree) {
        char state;
        int ppid;
        string name;
        if (!read_proc(pid, state, ppid, name)) putchar(state);
    }
    return continue_processes(root_pid) ? 1 : 0;
}
'''
# Starts a program over and over, and takes argv[1] milliseconds each time between vfork and exec.
STARTER = r'''#include <cstdlib>
#include <sys/wait.h>
#include <unistd.h>
int main(int, char **argv) {
    while (1) {
        pid_t pid = vfork();
        if (!pid) {
            usleep(1000 * atoi(argv[1]));
            execl("/bin/true", "true", (char*)0);
            _exit(1);
        }
        waitpid(pid, 0, 0);
    }
}
'''
# A chain of argv[1] processes, each the parent of the next. Prints a line once the last one runs.
CHAIN = r'''#include <cstdio>
#include <cstdlib>
#include <unistd.h>
int main(int, char **argv) {
    for (int i=1; i<atoi(argv[1]); i++) if (fork()) while (1) pause();
    puts("ready");
    fflush(stdout);
    while (1) pause();
}
'''


def freeze_functions():
    """The Linux functions of the patch that stop and continue processes."""
    text = PATCH.FUNCTIONS
    first, podman = text.index("// Read a process's state letter"), text.index("// The process ID, on this computer")
    tree, end = text.index("// List the given process and all"), text.index("static int thaw_container() {")
    return text[first:podman] + text[tree:end]


class Suspend(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "only the Linux wrapper freezes processes")
    def test_a_process_that_is_starting_a_program_can_be_frozen(self):
        """Its child must not be stopped first: the parent waits for it, and never stops."""
        with tempfile.TemporaryDirectory() as folder:
            for name, text in {"freezer": FREEZER % freeze_functions(), "starter": STARTER}.items():
                Path(folder, f"{name}.cpp").write_text(text)
                subprocess.run(["c++", "-std=c++11", "-o", name, f"{name}.cpp"], cwd=folder, check=True)
            starter = subprocess.Popen(["./starter", "50"], cwd=folder)

            def state(pid):
                return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]

            def freeze(before="running"):
                run = subprocess.run(["./freezer", str(starter.pid)], cwd=folder, capture_output=True, text=True, timeout=60)
                self.assertRegex(run.stdout, rf"^{before} 0 T[TZ]*$", run.stderr)
                self.assertEqual(run.returncode, 0)

            try:
                for _ in range(5):
                    freeze()
                # An earlier wrapper has stopped both, the child first.
                deadline = time.monotonic() + 30
                while True:
                    self.assertLess(time.monotonic(), deadline, "the child was never stopped before its program ran")
                    os.kill(starter.pid, signal.SIGSTOP)
                    for child in Path(f"/proc/{starter.pid}/task/{starter.pid}/children").read_text().split():
                        try:
                            os.kill(int(child), signal.SIGSTOP)
                        except ProcessLookupError:
                            pass
                    time.sleep(0.2)
                    if state(starter.pid) == "D":
                        break
                    # The child first: the parent may be waiting for it to end.
                    for pid in (*map(int, Path(f"/proc/{starter.pid}/task/{starter.pid}/children").read_text().split()), starter.pid):
                        try:
                            os.kill(pid, signal.SIGCONT)
                        except ProcessLookupError:
                            pass
                    time.sleep(0.01)
                # The new wrapper must see that, or it kills the container.
                freeze("frozen")
            finally:
                children = Path(f"/proc/{starter.pid}/task/{starter.pid}/children").read_text().split()
                for pid in (starter.pid, *map(int, children)):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                starter.wait()

    @unittest.skipUnless(sys.platform == "linux", "only the Linux wrapper freezes processes")
    def test_a_long_chain_of_processes_can_be_frozen(self):
        """Each stops only after its parent, which takes a pass for each."""
        with tempfile.TemporaryDirectory() as folder:
            for name, text in {"freezer": FREEZER % freeze_functions(), "chain": CHAIN}.items():
                Path(folder, f"{name}.cpp").write_text(text)
                subprocess.run(["c++", "-std=c++11", "-o", name, f"{name}.cpp"], cwd=folder, check=True)
            chain = subprocess.Popen(["./chain", "80"], cwd=folder, stdout=subprocess.PIPE, text=True, start_new_session=True)
            try:
                self.assertEqual(chain.stdout.readline(), "ready\n")
                run = subprocess.run(["./freezer", str(chain.pid)], cwd=folder, capture_output=True, text=True, timeout=60)
                self.assertEqual(run.stdout, f"running 0 {'T' * 80}", run.stderr)
            finally:
                os.killpg(chain.pid, signal.SIGKILL)
                chain.wait()
                chain.stdout.close()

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
                     "patch-wrapper-build-retry", "patch-wrapper-suspend", "patch-wrapper-start-retry", "patch-wrapper-usage"):
            source = load(name).patch_source(source)


if __name__ == "__main__":
    unittest.main()
