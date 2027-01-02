"""Run BOINC's own check_pair and script_validator code with our check script on a second copy.

Needs g++ and the pinned BOINC source in BOINC_SOURCE_ROOT. CI fetches it.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("second_copy", HERE / "patch-server-second-copy.py")
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)

SOURCE = os.environ.get("BOINC_SOURCE_ROOT")
CHECK = HERE.parent / "images/server/usnm_ocr_check"

# What the two source files use of the rest of BOINC. A result's output is upload/<name>.
STUB = r"""
#pragma once
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
typedef long DB_ID_TYPE;
#define ERR_OPENDIR -1000
#define RESULT_OUTCOME_SUCCESS 1
#define RESULT_OUTCOME_VALIDATE_ERROR 6
#define VALIDATE_STATE_INIT 0
#define VALIDATE_STATE_VALID 1
#define VALIDATE_STATE_INVALID 2
struct RESULT {
    DB_ID_TYPE id; char name[256]; double elapsed_time; int outcome; int validate_state;
};
struct WORKUNIT { int min_quorum; };
struct APP { int target_nresults; };
extern APP* g_app;
enum { MSG_CRITICAL, MSG_NORMAL, MSG_DEBUG };
struct LOG {
    void printf(int, const char* f, ...) { va_list a; va_start(a, f); vfprintf(stderr, f, a); va_end(a); }
};
extern LOG log_messages;
inline const char* boincerror(int) { return "error"; }
inline bool is_arg(const char* a, const char* b) { return !strcmp(a + 2, b); }
inline std::vector<std::string> split(std::string s, char) { return {s}; }
#define safe_strcat(a, b) strncat(a, b, sizeof(a) - strlen(a) - 1)
inline int get_output_file_paths(const RESULT& r, std::vector<std::string>& p) {
    p = {std::string("../upload/") + r.name};
    return 0;
}
"""
MAIN = r"""
#include "stub.h"
#include "validate_util2.h"
APP app = {1};
APP* g_app = &app;
LOG log_messages;
extern int validate_handler_init(int, char**);
int main(int argc, char** argv) {
    if (validate_handler_init(argc, argv)) return 2;
    RESULT second = {2, "second", 1, RESULT_OUTCOME_SUCCESS, VALIDATE_STATE_INIT};
    RESULT accepted = {1, "accepted", 1, RESULT_OUTCOME_SUCCESS, VALIDATE_STATE_VALID};
    bool retry;
    check_pair(second, accepted, retry);
    printf("%d %d %d\n", second.validate_state, second.outcome, retry);
}
"""
VALID, REFUSED = "1 1 0", "2 6 0"


class PatchText(unittest.TestCase):
    def test_refuses_a_changed_or_patched_source(self):
        patched = PATCH.patch_source("a\n" + PATCH.ORIGINAL + "b\n")
        self.assertIn("compare_script.empty()", patched)
        for text in ("something else", patched, PATCH.ORIGINAL * 2):
            with self.assertRaises(ValueError):
                PATCH.patch_source(text)


class BaseImage(unittest.TestCase):
    def test_the_build_and_its_cache_key_have_the_patch(self):
        name = "patch-server-second-copy.py"
        self.assertIn(f"{name} --source /usr/local/boinc/sched/script_validator.cpp",
                      (HERE.parent / "images/base/Containerfile").read_text())
        self.assertIn(f"HEAD:boinc/scripts/{name}", (HERE / "build-boinc-images.sh").read_text())


@unittest.skipUnless(SOURCE and shutil.which("g++"), "needs g++ and BOINC_SOURCE_ROOT")
class SecondCopy(unittest.TestCase):
    def build(self, patched):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name in ("bin", "src", "upload"):
            (root / name).mkdir()
        sched = Path(SOURCE) / "sched"
        text = (sched / "script_validator.cpp").read_text()
        if patched:
            text = PATCH.patch_source(text)
        (root / "src/script_validator.cpp").write_text(text)
        for name in ("validate_util2.cpp", "validate_util2.h"):
            shutil.copy(sched / name, root / "src")
        (root / "src/stub.h").write_text(STUB)
        (root / "src/main.cpp").write_text(MAIN)
        for name in ("config.h", "boinc_db.h", "boinc_db_types.h", "error_numbers.h", "sched_config.h",
                     "sched_msgs.h", "sched_util.h", "str_replace.h", "validate_util.h", "validator.h"):
            (root / "src" / name).write_text('#include "stub.h"\n')
        subprocess.run(["g++", "-w", "-o", str(root / "bin/validator"),
                        *map(str, (root / "src").glob("*.cpp"))], check=True)
        shutil.copy(CHECK, root / "bin/usnm_ocr_check")
        (root / "bin/usnm_ocr_check").chmod(0o755)
        compare = root / "bin/same"
        compare.write_text('#!/bin/sh\ncmp -s "$1" "$2"\n')
        compare.chmod(0o755)
        return root

    def judge(self, root, uploads, *options):
        for path in (root / "upload").iterdir():
            path.unlink()
        for name, text in uploads.items():
            (root / "upload" / name).write_text(text)
        done = subprocess.run([str(root / "bin/validator"), "--init_script", "usnm_ocr_check", *options],
                              cwd=root / "bin", check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def test_a_second_copy_gets_credit_after_the_accepted_one_was_moved(self):
        root = self.build(patched=True)
        self.assertEqual(self.judge(root, {"second": "x"}), VALID)
        self.assertEqual(self.judge(root, {"second": "x", "accepted": "x"}), VALID)
        # Its own files must still have arrived.
        self.assertEqual(self.judge(root, {"accepted": "x"}), REFUSED)
        self.assertEqual(self.judge(root, {}), REFUSED)

    def test_an_app_with_a_compare_script_still_needs_both(self):
        root = self.build(patched=True)
        compare = ("--compare_script", "same")
        self.assertEqual(self.judge(root, {"second": "x", "accepted": "x"}, *compare), VALID)
        self.assertEqual(self.judge(root, {"second": "x", "accepted": "y"}, *compare)[0], "2")
        self.assertEqual(self.judge(root, {"second": "x"}, *compare), REFUSED)

    def test_stock_boinc_refuses_it(self):
        root = self.build(patched=False)
        self.assertEqual(self.judge(root, {"second": "x"}), REFUSED)
        self.assertEqual(self.judge(root, {"second": "x", "accepted": "x"}), VALID)


if __name__ == "__main__":
    unittest.main()
