"""Check that the Linux build of docker_wrapper takes the usage patch, and run what it adds.

check_wrapper_suspend.py compares what the built wrapper reports with a real container's use.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_patch_wrapper_suspend import freeze_functions  # noqa: E402

NAME = "patch-wrapper-usage.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-usage")
SOURCE = PATCH.NEEDS + "\n" + "".join(old for old, _ in PATCH.REPLACEMENTS)

# Reads the use of the process named in the file `root` each time a line comes in. 0: Podman can't tell.
# +N C: the wrapper has reported N seconds, on the assumption that C CPUs are in use.
READER = r'''#include <cerrno>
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
static int container_pid() {
    int pid = 0;
    FILE *f = fopen("root", "r");
    if (fscanf(f, "%%d", &pid) != 1) pid = 0;
    fclose(f);
    return pid;
}
%s
%s
int main() {
    char line[16];
    printf("ready\n");
    fflush(stdout);
    while (fgets(line, sizeof(line), stdin)) {
        double seconds, rss;
        double assumed;
        if (sscanf(line, "+%%lf %%lf", &assumed, &assumed_cpus) == 2) assumed_seconds += assumed;
        int retval = container_usage(seconds, rss, line[0] != '-');
        if (retval) seconds = rss = 0;
        printf("%%d %%f %%f\n", retval, seconds, rss);
        fflush(stdout);
    }
}
'''
# A container's first process. For each line it has a child use some CPU time, waits for it, and prints
# the CPU time that it and its children have used.
WORKER = '''import os, subprocess, sys
for line in sys.stdin:
    subprocess.run([sys.executable, "-c",
                    "import time\\nwhile time.process_time() < %s: pass" % line.strip()], check=True)
    print(sum(os.times()[:4]), flush=True)
'''


class Process:
    def __init__(self, command, cwd):
        self.process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def ask(self, line=""):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        return self.process.stdout.readline().split()

    def end(self):
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()


class Usage(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        patched = PATCH.patch_source(SOURCE)
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(patched)
        with self.assertRaisesRegex(ValueError, "patch-wrapper-suspend.py first"):
            PATCH.patch_source(SOURCE.replace(PATCH.NEEDS, ""))
        for old, _ in PATCH.REPLACEMENTS:
            with self.subTest(old), self.assertRaisesRegex(ValueError, "expected exactly 1"):
                PATCH.patch_source(SOURCE.replace(old, "", 1))

    def test_the_linux_build_applies_it_and_the_release_check_looks_for_it(self):
        text = (HERE.parent / "images/base/Containerfile").read_text()
        self.assertLess(text.rindex("patch-wrapper-suspend.py"), text.rindex(NAME))
        self.assertLess(text.rindex(NAME), text.index("make -C /usr/local/boinc/samples/docker_wrapper"))
        self.assertIn(f"HEAD:boinc/scripts/{NAME}", (HERE / "build-boinc-images.sh").read_text())
        mark = load("check-linux-wrapper").PATCH_MARKS[NAME].decode()
        self.assertIn(mark, PATCH.patch_source(SOURCE))
        self.assertNotIn(mark, SOURCE)

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_it_after_the_others(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        for name in ("patch-wrapper-temporary-exit", "patch-wrapper-cpu-limit", "patch-wrapper-build-retry",
                     "patch-wrapper-suspend", "patch-wrapper-start-retry", "patch-wrapper-usage"):
            source = load(name).patch_source(source)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("g++"), "needs Linux and g++")
    def test_what_a_container_used_is_counted_once(self):
        with tempfile.TemporaryDirectory() as folder:
            slot = Path(folder)
            (slot / "reader.cpp").write_text(READER % (freeze_functions(), PATCH.FUNCTION))
            (slot / "worker.py").write_text(WORKER)
            subprocess.run(["g++", "-o", "reader", "reader.cpp"], cwd=slot, check=True)
            opened = []

            def start(*command):
                opened.append(Process(command, slot))
                return opened[-1]

            def reader():
                process = start("./reader")
                self.assertEqual(process.process.stdout.readline(), "ready\n")
                return process

            def worker():
                process = start(sys.executable, "-I", "worker.py")
                process.ask("0")  # it runs
                (slot / "root").write_text(str(process.process.pid))
                return process

            try:
                (slot / "root").write_text("0")
                first = reader()
                self.assertEqual(first.ask()[0], "-1", "no process was ever found")

                container, total = worker(), 0
                for work in ("0.5", "0", "0.3"):
                    used = float(container.ask(work)[0])
                    retval, seconds, rss = map(float, first.ask())
                    total += seconds
                    self.assertEqual(retval, 0)
                    self.assertAlmostEqual(total, used, delta=0.1)
                    self.assertTrue(1e6 < rss < 1e8, rss)
                self.assertAlmostEqual(float(first.ask()[1]), 0, delta=0.05)

                # The next wrapper counts only what its predecessor can't have reported.
                second = reader()
                self.assertEqual(float(second.ask()[1]), 0)
                container.ask("0.4")
                self.assertGreater(float(second.ask()[1]), 0.35)

                # The container ends. Podman knows none for a while, and then another one.
                container.end()
                (slot / "root").write_text("0")
                retval, seconds, rss = map(float, second.ask())
                self.assertEqual((retval, seconds), (0, 0))
                self.assertGreater(rss, 1e6)
                container = worker()
                used = float(container.ask("0.3")[0])
                self.assertEqual(float(second.ask("-")[1]), 0, "Podman isn't asked")
                self.assertAlmostEqual(float(second.ask()[1]), used, delta=0.1)

                # Podman can't tell at first, and the wrapper reports an assumption meanwhile.
                for assumed in (0.3, 1):
                    with self.subTest(assumed=assumed):
                        third = reader()
                        container, total = worker(), assumed
                        root = (slot / "root").read_text()
                        (slot / "root").write_text("0")
                        time.sleep(0.5)
                        self.assertEqual(third.ask(f"+{assumed} 2")[0], "-1")
                        (slot / "root").write_text(root)
                        for work in ("0.6", "0.6"):
                            used = float(container.ask(work)[0])
                            total += float(third.ask()[1])
                            self.assertAlmostEqual(total, max(used, assumed), delta=0.1)

                # The container it assumed that of was killed, and has started again since.
                (slot / "root").write_text("0")
                fourth = reader()
                self.assertEqual(fourth.ask("+60 0.01")[0], "-1")
                used = float(worker().ask("0.5")[0])
                self.assertAlmostEqual(float(fourth.ask()[1]), used, delta=0.1)
            finally:
                for process in opened:
                    if process.process.poll() is None:
                        process.end()


if __name__ == "__main__":
    unittest.main()
