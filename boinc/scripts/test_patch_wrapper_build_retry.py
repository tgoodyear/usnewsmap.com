"""Run the patched image build of docker_wrapper as compiled C++ against a stand-in for Podman (#2675).

BOINC_SOURCE_ROOT, when set, names a checkout of the pinned BOINC commit, and the patch is then
checked against that too.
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


PATCH = load("patch-wrapper-build-retry")

# build_image() of the pinned docker_wrapper.cpp, as it is there.
SOURCE = r'''
int build_image() {
    char cmd[1024];
    vector<string> out;
    int retval;

    snprintf(cmd, sizeof(cmd),
        "build \"%s\" %s -t %s -f %s %s",
        escaped_cwd,
        docker_type == PODMAN?"--retry 0":"",
        image_name, dockerfile, config.build_args.c_str()
    );

    // build command might fail because network is disconnected
    // (this is the only command that uses network)
    //
    bool test_host_unreachable = false;
        // test host was unreachable last time we checked
    BOINC_STATUS status;
    while (1) {
        check_exit_request();        // should we exit?
        if (!got_heartbeat_message) {
            // need a heartbeat msg to know network suspended status
            fprintf(stderr, "waiting for heartbeat\n");
            boinc_sleep(1);
            continue;
        }
        boinc_get_status(&status);
        if (status.network_suspended) {
            if (verbose_all()) {
                fprintf(stderr, "network suspended; sleeping 10\n");
            }
            boinc_waiting_for_network(true);
            boinc_report_app_status(0, 0, 0);
            boinc_sleep(10);
            continue;
        }
        // if test host was previously unreachable, see if that's changed
        if (test_host_unreachable) {
            if (!network_connected()) {
                if (verbose_all()) {
                    fprintf(stderr,
                        "test server still unreachable; sleeping 10\n"
                    );
                }
                boinc_sleep(10);
                continue;
            }
        }
        retval = docker_conn.command(cmd, out, verbose_std());
        if (
            output_has_str(out, "unable to copy")   // podman
            || output_has_str(out, "unreachable")   // docker?
        ) {
            if (verbose_std()) {
                fprintf(stderr, "build cmd output indicates disconnection\n");
            }
            if (network_connected()) {
                // network connection exists but the create operation
                // couldn't reach a needed server; error out
                if (verbose_std()) {
                    fprintf(stderr, "... but test server is reachable; quitting\n");
                }
                return -1;
            }
            if (verbose_std()) {
                fprintf(stderr, "test server is unreachable; sleeping\n");
            }
            test_host_unreachable = true;
            boinc_waiting_for_network(true);
            boinc_report_app_status(0, 0, 0);
            boinc_sleep(10);
            continue;
        }
        // see if the build command failed for a reason other than network
        //
        if (retval) {
            fprintf(stderr, "build command failed: %d\n", retval);
            return -1;
        }
        if (output_has_str(out, "Error")) {
            show_output(out, "build");
            return -1;
        }
        // here if build succeeded
        if (verbose_std()) {
            fprintf(stderr, "build succeeded\n");
        }
        boinc_waiting_for_network(false);
        boinc_report_app_status(0, 0, 0);
        break;
    }
    return 0;
}
'''

# What the wrapper has around it. The stand-in prints each build command it gets and the seconds
# slept. A build with --retry fails as in Podman 3.4.4 when $OLD is set. One without
# ignore_chown_errors fails when $NO_IDS is set, with that text. The first $FAILURES builds fail with
# $REFUSAL. $NOISE is printed by a build that works. As in BOINC's library, a failed command returns
# its output but doesn't print it. On Windows it returns 0 and ends the output with EOM ($WINDOWS).
# "images -q" isn't printed. It prints the image's id if there is one, or $LISTING instead when set,
# and fails when $NO_LIST is set.
HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
using namespace std;
enum { DOCKER, PODMAN };
static int docker_type;
static const char *escaped_cwd = "/slot", *image_name = "job", *dockerfile = "Dockerfile";
static struct { string build_args; } config;
struct BOINC_STATUS { bool network_suspended; };
static bool got_heartbeat_message = true;
static void check_exit_request() {}
static void boinc_get_status(BOINC_STATUS* s) { s->network_suspended = false; }
static void boinc_waiting_for_network(bool) {}
static void boinc_report_app_status(double, double, double) {}
static int slept = 0;
static void boinc_sleep(double s) { slept += (int)s; }
// $NETWORK has a digit for each check, 0 for no connection. The network is there after the last one.
static size_t network_checks = 0;
static bool network_connected() {
    string checks = getenv("NETWORK") ? getenv("NETWORK") : "";
    size_t i = network_checks++;
    return i >= checks.size() || checks[i] != '0';
}
static bool verbose_std() { return false; }
static bool verbose_all() { return false; }
static bool output_has_str(vector<string> &out, const char* s) {
    for (string line: out) if (strstr(line.c_str(), s)) return true;
    return false;
}
static void show_output(vector<string> &out, const char*) {
    for (const string &line: out) fprintf(stderr, "   %s", line.c_str());
}
static bool image_there = false;
static int builds = 0;
static struct {
    int command(const char* cmd, vector<string> &out, bool) {
        out.clear();
        if (!strcmp(cmd, "images -q job")) {
            if (getenv("NO_LIST")) return -1;
            if (getenv("LISTING")) out.push_back(string(getenv("LISTING")) + "\n");
            else if (image_there) out.push_back("62fb3ecf4ae7\n");
            if (getenv("WINDOWS")) out.push_back("EOM");
            return 0;
        }
        printf("%s\n", cmd);
        builds++;
        string error;
        if (getenv("OLD") && strstr(cmd, "--retry")) error = "Error: unknown flag: --retry";
        else if (getenv("NO_IDS") && !strstr(cmd, "ignore_chown_errors")) error = getenv("NO_IDS");
        else if (getenv("REFUSAL") && builds <= atoi(getenv("FAILURES"))) error = getenv("REFUSAL");
        if (error.empty()) {
            image_there = true;
            if (getenv("NOISE")) out.push_back(string(getenv("NOISE")) + "\n");
            return 0;
        }
        out.push_back(error + "\n");
        return getenv("WINDOWS") ? 0 : -1;
    }
} docker_conn;
'''
MAIN = r'''
int main(int, char** argv) {
    docker_type = strcmp(argv[1], "podman") ? DOCKER : PODMAN;
    int code = build_image() ? 1 : 0;
    printf("slept %d\n", slept);
    return code;
}
'''
REFUSAL = "Error: writing blob: no space left on device"
TIMEOUT = "failed to do request: Head https://ghcr.io/v2/: net/http: TLS handshake timeout"
UNPACK = ("Error: creating build container: unable to copy from source docker://image: writing blob: "
          "potentially insufficient UIDs or GIDs available in user namespace")


class BuildRetry(unittest.TestCase):
    def test_a_changed_or_already_patched_source_is_refused(self):
        with self.assertRaisesRegex(ValueError, "already applied"):
            PATCH.patch_source(PATCH.patch_source(SOURCE))
        with self.assertRaisesRegex(ValueError, "expected exactly 1"):
            PATCH.patch_source(SOURCE.replace("build command failed", "build failed"))

    def test_both_builds_apply_the_patch(self):
        name = "patch-wrapper-build-retry.py"
        containerfile = (HERE.parent / "images/base/Containerfile").read_text()
        self.assertLess(containerfile.index(f"python3 /opt/usnm-build/{name}"),
                        containerfile.index("make -C /usr/local/boinc/samples/docker_wrapper"))
        mac = (HERE / "build-mac-wrapper.sh").read_text()
        self.assertLess(mac.index(name), mac.index("Makefile_mac"))
        self.assertIn(name, (HERE.parents[1] / ".github/workflows/boinc-mac-wrapper.yml").read_text())
        # The base image is rebuilt when the patch changes.
        self.assertIn(f"HEAD:boinc/scripts/{name}", (HERE / "build-boinc-images.sh").read_text())

    @unittest.skipUnless(os.environ.get("BOINC_SOURCE_ROOT"), "needs the pinned BOINC source")
    def test_the_pinned_source_takes_all_the_wrapper_patches(self):
        source = Path(os.environ["BOINC_SOURCE_ROOT"], "samples/docker_wrapper/docker_wrapper.cpp").read_text()
        self.assertIn(SOURCE.strip(), source)
        for name in ("patch-mac-wrapper", "patch-wrapper-temporary-exit", "patch-wrapper-cpu-limit",
                     "patch-wrapper-build-retry"):
            source = load(name).patch_source(source)

    @unittest.skipUnless(shutil.which("g++"), "needs g++")
    def test_a_build_that_worked_or_can_work_does_not_fail_the_task(self):
        with tempfile.TemporaryDirectory() as d:
            def build(name, source):
                cpp = Path(d, f"{name}.cpp")
                cpp.write_text(HARNESS + source + MAIN)
                subprocess.run(["g++", "-o", Path(d, name), cpp], check=True)
                return Path(d, name)

            stock, patched = build("stock", SOURCE), build("patched", PATCH.patch_source(SOURCE))

            def run(binary, runtime="podman", **env):
                done = subprocess.run([binary, runtime], env=env, capture_output=True, text=True, timeout=20)
                *commands, slept = [" ".join(line.split()) for line in done.stdout.splitlines()]
                return done.returncode, commands, int(slept.split()[1]), done.stderr

            first = 'build "/slot" --retry 0 -t job -f Dockerfile'
            without = 'build "/slot" -t job -f Dockerfile'
            option = "--storage-opt .ignore_chown_errors=true "

            # The faults.
            code, commands, _, stderr = run(stock, OLD="1")
            self.assertEqual((code, commands), (1, [first]))
            self.assertNotIn("unknown flag", stderr)
            code, _, _, stderr = run(stock, NO_IDS=UNPACK)
            self.assertEqual(code, 1)
            self.assertNotIn("insufficient UIDs", stderr)
            self.assertEqual(run(stock, "docker", REFUSAL=TIMEOUT, FAILURES="1")[0], 1)

            self.assertEqual(run(patched), (0, [first], 0, ""))
            self.assertEqual(run(patched, "docker"), (0, [without], 0, ""))

            for noise in (f"Failed, retrying in 2s ... Error: {TIMEOUT}", "unable to copy", "unreachable"):
                with self.subTest(noise=noise):
                    self.assertEqual(run(stock, NOISE=noise)[0], 1)
                    self.assertEqual(run(patched, NOISE=noise), (0, [first], 0, ""))
            # If the images can't be listed, the text decides, as in the stock wrapper.
            self.assertEqual(run(patched, NO_LIST="1")[0], 0)
            self.assertEqual(run(patched, NO_LIST="1", NOISE="Error: x")[0], 1)
            self.assertEqual(run(patched, LISTING="WARN[0000] a warning")[0], 0)
            self.assertEqual(run(patched, LISTING="WARN[0000] a warning", NOISE="Error: x")[0], 1)

            for env in ({}, {"WINDOWS": "1"}):
                with self.subTest(env=env):
                    self.assertEqual(run(patched, OLD="1", **env)[:3], (0, [first, without], 0))
                    self.assertEqual(run(patched, NO_IDS=UNPACK, **env)[:3], (0, [first, option + first], 0))
                    self.assertEqual(run(patched, OLD="1", NO_IDS=UNPACK, **env)[:3],
                                     (0, [first, without, option + without], 0))
                    # Docker has no such option.
                    self.assertEqual(run(patched, "docker", NO_IDS=UNPACK, **env)[:3], (1, [without] * 4, 210))

                    # Each failed build's output is reported, the ones that are changed at once too.
                    stderr = run(patched, OLD="1", NO_IDS=UNPACK, **env)[3]
                    self.assertEqual((stderr.count("unknown flag: --retry"), stderr.count(UNPACK)), (1, 1))
                    # The network is lost at two failed builds: reported once, and not counted as tries.
                    copy = "Error: unable to copy from source: no route to host"
                    code, commands, slept, stderr = run(patched, REFUSAL=copy, FAILURES="2", NETWORK="010", **env)
                    self.assertEqual((code, commands, slept, stderr.count(copy)), (0, [first] * 3, 20, 1))
                    # TIMEOUT alone has none of the words that the stock wrapper looks for.
                    for refusal in (TIMEOUT, "Error: " + TIMEOUT, "Error: unable to copy from source: i/o timeout"):
                        self.assertEqual(run(patched, REFUSAL=refusal, FAILURES="3", **env)[:3],
                                         (0, [first] * 4, 210))
                        code, commands, slept, stderr = run(patched, REFUSAL=refusal, FAILURES="9", **env)
                        self.assertEqual((code, commands, slept), (1, [first] * 4, 210))
                        self.assertEqual(stderr.count(refusal), 4)
                    # The changed command is kept for the later tries.
                    code, commands, _, stderr = run(patched, OLD="1", REFUSAL=REFUSAL, FAILURES="9", **env)
                    self.assertEqual((code, commands), (1, [first] + [without] * 4))
                    self.assertIn(REFUSAL, stderr)


if __name__ == "__main__":
    unittest.main()
