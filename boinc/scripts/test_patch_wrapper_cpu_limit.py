"""Run the patched start of docker_wrapper as compiled C++ against a stand-in for Podman (#2748).

BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit, and the patch is then
checked against that too.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load("patch-wrapper-cpu-limit")

# The parts of the pinned docker_wrapper.cpp the patch touches, as they are there.
SOURCE = r'''
int create_container() {
    char cmd[4096], buf[1024];
    vector<string> out;
    int retval;
    snprintf(cmd, sizeof(cmd), "create --name %s", container_name);
    if (aid.ncpus > 1) {
        snprintf(buf, sizeof(buf), " --cpus %f", aid.ncpus);
        strcat(cmd, buf);
    }
    if (!config.create_args.empty()) {
        strcat(cmd, " ");
        strcat(cmd, config.create_args.c_str());
    }
    retval = docker_conn.command(cmd, out, verbose_std());
    if (retval) {
        fprintf(stderr, "create command failed: %d\n", retval);
        return retval;
    }
    return 0;
}
int container_op(const char *op) {
    char cmd[1024];
    vector<string> out;
    snprintf(cmd, sizeof(cmd), "%s %s", op, container_name);
    int retval = docker_conn.command(cmd, out, verbose_std());
    if (retval) {
        fprintf(stderr, "%s command failed: %d\n", op, retval);
        return retval;
    }
    if (output_has_str(out, "Error")) {
        show_output(out, op);
        return -1;
    }
    return 0;
}

// Clean up at end of job.
int start() {
    int retval = create_container();
    if (retval) return retval;
        retval = container_op("start");
    return retval;
}
'''

# What the wrapper has around those parts. The stand-in prints each command it gets, and a start
# fails with $REFUSAL: always, or only for a container with a limit ($LIMITS: what counts as one). As in BOINC's library, a
# failed command returns its output but doesn't print it. On Windows it returns 0 ($WINDOWS).
HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
using namespace std;
static const char* container_name = "job";
static struct { double ncpus; } aid;
static struct { string create_args; } config;
static bool verbose_std() { return false; }
static bool output_has_str(vector<string> &out, const char* s) {
    for (string line: out) if (strstr(line.c_str(), s)) return true;
    return false;
}
static void show_output(vector<string> &out, const char*) {
    for (const string &line: out) fprintf(stderr, "   %s", line.c_str());
}
static struct {
    bool exists, limited;
    int command(const char* cmd, vector<string> &out, bool) {
        printf("%s\n", cmd);
        out.clear();
        string c = cmd, error;
        if (c.find("create") == 0) {
            if (exists) error = "Error: the name is in use";
            exists = true;
            limited = false;
            for (const char* p = getenv("LIMITS") ? getenv("LIMITS") : "--cpus"; p; p = strchr(p, ' ')) {
                p += *p == ' ';
                limited |= c.find(string(p, strcspn(p, " "))) != string::npos;
            }
        } else if (c.find("container rm") == 0) {
            exists = false;
        } else if (c.find("start") == 0 && getenv("REFUSAL") && (limited || getenv("ALWAYS"))) {
            error = getenv("REFUSAL");
        }
        if (error.empty()) return 0;
        out.push_back(error + "\n");
        return getenv("WINDOWS") ? 0 : -1;
    }
} docker_conn;
'''
MAIN = r'''
int main(int, char** argv) {
    aid.ncpus = atof(argv[1]);
    config.create_args = argv[2];
    return start() ? 1 : 0;
}
'''
REFUSAL = ("Error: OCI runtime error: unable to start container \"5abc\": "
           "the requested cgroup controller `cpu` is not available")
# runc's words for that, from Podman 4.9.3 in a user session without the cpu controller.
RUNC_CPU_REFUSAL = ("Error: unable to start container \"5abc\": runc: runc create failed: unable to start container process: "
                    "error during container init: error setting cgroup config for procHooks process: openat2 "
                    "/sys/fs/cgroup/user.slice/libpod-5abc.scope/cpu.max: no such file or directory: OCI runtime error")
# From a volunteer's computer, and from Podman 4.9.3 with runc 1.3.4 in a service.
RUNC_REFUSAL = ("Error: unable to start container \"5abc\": runc: runc create failed: unable to start container process: "
                "unable to apply cgroup configuration: rootless needs no limits + no cgrouppath when no permission "
                "is granted for cgroups: mkdir /sys/fs/cgroup/libpod_parent: read-only file system: OCI runtime error")


class CpuLimit(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        patched = PATCH.patch_source(SOURCE)
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(patched)
        with self.assertRaisesRegex(ValueError, "expected exactly 1"):
            PATCH.patch_source(SOURCE.replace('container_op("start")', 'container_op("run")'))

    def test_both_builds_apply_the_patch(self):
        name = "patch-wrapper-cpu-limit.py"
        containerfile = (HERE.parent / "images/base/Containerfile").read_text()
        self.assertLess(containerfile.index(f"python3 /opt/usnm-build/{name}"),
                        containerfile.index("make -C /usr/local/boinc/samples/docker_wrapper"))
        mac = (HERE / "build-mac-wrapper.sh").read_text()
        self.assertLess(mac.index(name), mac.index("Makefile_mac"))
        self.assertIn(name, (HERE.parents[1] / ".github/workflows/boinc-mac-wrapper.yml").read_text())
        # The base image is rebuilt when the patch changes.
        self.assertIn(f"HEAD:boinc/scripts/{name}", (HERE / "build-boinc-images.sh").read_text())

    def test_the_check_with_a_real_podman_uses_the_options_of_a_real_task(self):
        sys.path.insert(0, str(HERE))
        self.addCleanup(sys.path.remove, str(HERE))
        self.assertEqual(tomllib.loads(load("check_wrapper_suspend").JOB),
                         tomllib.loads((HERE.parent / "apps/job.toml").read_text()))

    def test_every_job_writes_its_limits_the_way_the_patch_removes_them(self):
        jobs = [args for p in (HERE.parent / "apps").rglob("job*.toml")
                if (args := tomllib.loads(p.read_text()).get("create_args"))]
        self.assertTrue(jobs)
        removed = ("--cpus", "--memory", "--memory-swap", "--pids-limit")
        # These need no cgroup. A new option goes here only if runc starts a container with it and
        # without a cgroup, and else into the patch.
        kept = ("--network", "--read-only", "--cap-drop", "--cap-add", "--security-opt", "--tmpfs")
        for args in jobs:
            options = args.split()
            names = [option.partition("=")[0] for option in options]
            self.assertEqual(set(names) - set(removed + kept), set(), args)
            for name in removed:
                self.assertLessEqual(names.count(name), 1, args)
                self.assertNotIn(name, options, args)  # it has its value after a "="

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_all_the_wrapper_patches(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        for name in ("patch-mac-wrapper", "patch-wrapper-temporary-exit", "patch-wrapper-cpu-limit"):
            source = load(name).patch_source(source)

    @unittest.skipUnless(shutil.which("g++"), "needs g++")
    def test_only_a_refused_cpu_limit_is_dropped_and_every_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            def build(name, source):
                cpp = Path(d, f"{name}.cpp")
                cpp.write_text(HARNESS + source + MAIN)
                subprocess.run(["g++", "-o", Path(d, name), cpp], check=True)
                return Path(d, name)

            stock, patched = build("stock", SOURCE), build("patched", PATCH.patch_source(SOURCE))

            def start(binary, args="--read-only --cpus=1 --memory=1536m", ncpus="1", **env):
                run = subprocess.run([binary, ncpus, args], env=env, capture_output=True, text=True)
                return run.returncode, run.stdout.splitlines(), run.stderr

            limited = ["create --name job --read-only --cpus=1 --memory=1536m", "start job"]
            retried = limited + ["container rm job", "create --name job --read-only --memory=1536m", "start job"]

            code, commands, stderr = start(stock, REFUSAL=REFUSAL)  # the fault
            self.assertEqual((code, commands), (1, limited))
            self.assertNotIn("cgroup", stderr)

            self.assertEqual(start(patched), (0, limited, ""))
            for refusal, env in ((r, e) for r in (REFUSAL, RUNC_CPU_REFUSAL) for e in ({}, {"WINDOWS": "1"})):
                with self.subTest(refusal=refusal, env=env):
                    code, commands, stderr = start(patched, REFUSAL=refusal, **env)
                    self.assertEqual((code, commands), (0, retried))
                    self.assertIn(refusal, stderr)
                    # Refused again: one retry, then the task fails.
                    code, commands, _ = start(patched, REFUSAL=refusal, ALWAYS="1", **env)
                    self.assertEqual((code, commands), (1, retried))
                    # Any other failure keeps the limit.
                    code, commands, stderr = start(patched, REFUSAL="Error: no such image", **env)
                    self.assertEqual((code, commands), (1, limited))
                    self.assertIn("Error: no such image", stderr)

            # runc without a cgroup refuses any limit, so all of them go, and nothing else does.
            job = tomllib.loads((HERE.parent / "apps/job.toml").read_text())["create_args"]
            security = ("--network=none --read-only --cap-drop=ALL --cap-add=DAC_OVERRIDE "
                        "--security-opt=no-new-privileges --tmpfs=/tmp:rw,size=512m")
            every = {"REFUSAL": RUNC_REFUSAL, "LIMITS": "--cpus --memory --pids-limit"}
            for args, ncpus, first in ((job, "1", ""), (job.replace("--cpus=1 ", ""), "4", "--cpus 4.000000 ")):
                for env in ({}, {"WINDOWS": "1"}):
                    with self.subTest(args=args, env=env):
                        code, commands, stderr = start(patched, args, ncpus, **every, **env)
                        self.assertEqual((code, commands), (0, [
                            f"create --name job {first}{args}", "start job", "container rm job",
                            f"create --name job {security}", "start job"]))
                        self.assertIn(RUNC_REFUSAL, stderr)
                        self.assertIn("no CPU, memory or process limit is possible here", stderr)
                        code, commands, _ = start(patched, args, ncpus, ALWAYS="1", **every, **env)
                        self.assertEqual((code, len(commands)), (1, 5))

            # The limit can also be last, or come from the number of CPUs the client assigned.
            for args, ncpus, first, second in (
                    ("--read-only --cpus=1", "1", " --read-only --cpus=1", " --read-only "),
                    ("--read-only", "4", " --cpus 4.000000 --read-only", " --read-only")):
                with self.subTest(args=args, ncpus=ncpus):
                    code, commands, _ = start(patched, args, ncpus, REFUSAL=REFUSAL)
                    self.assertEqual(code, 0)
                    self.assertEqual([commands[0], commands[3]],
                                     ["create --name job" + first, "create --name job" + second])


if __name__ == "__main__":
    unittest.main()
