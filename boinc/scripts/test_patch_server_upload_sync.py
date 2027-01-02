"""Run BOINC's own file_upload_handler code and watch when it syncs a file and when it answers.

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
SPEC = importlib.util.spec_from_file_location("upload_sync", HERE / "patch-server-upload-sync.py")
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)

SOURCE = os.environ.get("BOINC_SOURCE_ROOT")

# What the handler uses of the rest of BOINC. Requests are not parsed: the test calls the
# functions that receive a file and report its size. An uploaded file is ./<name>.
STUB = r"""
#pragma once
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <tuple>
#include <sys/param.h>
#include <sys/stat.h>
#define ERR_MKDIR -1
#define SVN_VERSION "test"
#define safe_strcpy(a, b) strncpy(a, b, sizeof(a) - 1)
namespace boinc { using ::fprintf; using ::fread; using ::fgets; using ::fopen; using ::fclose; using ::feof; using ::ferror; }
struct R_RSA_PUBLIC_KEY {};
struct CONFIG {
    char upload_dir[256] = "."; char key_dir[256] = ".";
    int uldl_dir_fanout = 1024, fuh_debug_level = 0, ignore_upload_certificates = 1;
    int fuh_set_initial_permission = 0644, fuh_set_completed_permission = -1;
    int parse_file() { return 0; }
    const char* project_path(const char* p) { return p; }
};
inline CONFIG config;
enum { MSG_CRITICAL, MSG_WARNING, MSG_NORMAL, MSG_DEBUG };
struct LOG {
    int pid;
    void set_debug_level(int) {}
    void printf(int, const char* f, ...) { va_list a; va_start(a, f); vfprintf(stderr, f, a); va_end(a); }
};
inline LOG log_messages;
inline double dtime() { return 0; }
inline const char* boincerror(int) { return "error"; }
inline bool match_tag(const char*, const char*) { return false; }
inline bool parse_bool(const char*, const char*, bool&) { return false; }
inline bool parse_int(const char*, const char*, int&) { return false; }
inline bool parse_double(const char*, const char*, double&) { return false; }
inline bool parse_str(const char*, const char*, char*, int) { return false; }
inline int copy_element_contents(FILE*, const char*, char*, int) { return 0; }
inline void strip_whitespace(char*) {}
inline bool is_valid_filename(const char*) { return true; }
inline bool boinc_file_exists(const char*) { return false; }
inline int get_log_path(char*, const char*) { return 0; }
inline int mylockf(int) { return 0; }
inline int checklockf(int) { return 0; }
inline int get_filesystem_info(double& t, double& a, char*) { t = a = 1e12; return 0; }
inline int dir_hier_path(const char* n, const char* d, int, char* p, bool = false) { sprintf(p, "%s/%s", d, n); return 0; }
inline std::tuple<int, bool> check_string_signature(const char*, const char*, R_RSA_PUBLIC_KEY&) { return {0, true}; }
inline std::tuple<int, R_RSA_PUBLIC_KEY> scan_public_key_hex(FILE*) { return {0, {}}; }
"""
# fsync here replaces the C library's: it says what it was given, and fails on request.
MAIN = r"""
#define main handler_main
#include "file_upload_handler.cpp"
#undef main
extern "C" int fsync(int fd) {
    struct stat s;
    fstat(fd, &s);
    const char* what = S_ISDIR(s.st_mode) ? "folder" : "file";
    if (S_ISDIR(s.st_mode)) printf("sync folder\n");
    else printf("sync file %d\n", (int)s.st_size);
    const char* fails = getenv("SYNC_FAILS");
    if (fails && !strcmp(fails, what)) { errno = EIO; return -1; }
    return 0;
}
int main(int, char** argv) {
    char name[] = "result", path[] = "./result";
    std::string what = argv[1];
    if (what == "size") return handle_get_file_size(name);
    if (what == "empty") return accept_empty_file(name, path);
    return copy_socket_to_file(stdin, name, path, atof(argv[2]), atof(argv[3]));
}
"""


class PatchText(unittest.TestCase):
    def test_refuses_a_changed_or_patched_source(self):
        stock = PATCH.HELPER_BEFORE + PATCH.CLOSE_AND_CONFIRM * 2 + PATCH.SIZE
        patched = PATCH.patch_source(stock)
        self.assertEqual(patched.count("if (!on_disk(fd, path))"), 3)
        for text in ("something else", patched, stock + PATCH.CLOSE_AND_CONFIRM, stock + PATCH.SIZE):
            with self.assertRaises(ValueError):
                PATCH.patch_source(text)


class BaseImage(unittest.TestCase):
    def test_the_build_and_its_cache_key_have_the_patch(self):
        name = "patch-server-upload-sync.py"
        self.assertIn(f"{name} --source /usr/local/boinc/sched/file_upload_handler.cpp",
                      (HERE.parent / "images/base/Containerfile").read_text())
        self.assertIn(f"HEAD:boinc/scripts/{name}", (HERE / "build-boinc-images.sh").read_text())


@unittest.skipUnless(SOURCE and shutil.which("g++"), "needs g++ and BOINC_SOURCE_ROOT")
class UploadSync(unittest.TestCase):
    def build(self, patched):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        text = (Path(SOURCE) / "sched/file_upload_handler.cpp").read_text()
        (self.root / "file_upload_handler.cpp").write_text(PATCH.patch_source(text) if patched else text)
        (self.root / "stub.h").write_text(STUB)
        (self.root / "main.cpp").write_text(MAIN)
        for name in ("config.h", "boinc_stdio.h", "crypt.h", "error_numbers.h", "filesys.h", "parse.h",
                     "str_replace.h", "str_util.h", "svn_version.h", "util.h", "sched_config.h",
                     "sched_msgs.h", "sched_util.h"):
            (self.root / name).write_text('#include "stub.h"\n')
        subprocess.run(["g++", "-std=c++17", "-w", "-o", "handler", "main.cpp"], cwd=self.root, check=True)
        self.file = self.root / "result"

    def ask(self, *request, data=b"", fails=None):
        """What the handler did, in order: each sync, then the status it answered."""
        env = {**os.environ, "SYNC_FAILS": fails} if fails else None
        out = subprocess.run(["./handler", *request], cwd=self.root, env=env, input=data,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
        keep = ("sync", "<status>", "<file_size>")
        return [line.strip() for line in out.splitlines() if line.strip().startswith(keep)]

    def test_a_file_is_on_disk_before_it_is_confirmed(self):
        self.build(patched=True)
        synced = ["sync file 10", "sync folder"]
        self.assertEqual(self.ask("upload", "0", "10", data=b"0123456789"), [*synced, "<status>0</status>"])
        self.assertEqual(self.file.read_bytes(), b"0123456789")
        self.assertEqual(self.ask("size"), [*synced, "<status>0</status>", "<file_size>10</file_size>"])
        self.file.unlink()
        self.assertEqual(self.ask("empty"), ["sync file 0", "sync folder", "<status>0</status>"])

    def test_an_upload_that_was_cut_goes_on(self):
        self.build(patched=True)
        self.assertEqual(self.ask("upload", "0", "10", data=b"0123"), ["<status>1</status>"])
        self.file.write_bytes(b"0123")
        self.assertEqual(self.ask("size")[-1], "<file_size>4</file_size>")
        self.assertEqual(self.ask("upload", "4", "10", data=b"456789")[-1], "<status>0</status>")
        self.assertEqual(self.file.read_bytes(), b"0123456789")

    def test_a_failed_sync_makes_the_client_send_the_file_again(self):
        self.build(patched=True)
        for fails in ("file", "folder"):
            for request in (("upload", "0", "10"), ("size",)):
                with self.subTest(fails=fails, request=request[0]):
                    self.file.write_bytes(b"0123456789")
                    self.assertEqual(self.ask(*request, data=b"0123456789", fails=fails)[-1], "<status>1</status>")
                    self.assertEqual(self.ask("size")[-1], "<file_size>0</file_size>")

    def test_stock_boinc_confirms_without_a_sync(self):
        self.build(patched=False)
        self.assertEqual(self.ask("upload", "0", "10", data=b"0123456789"), ["<status>0</status>"])


if __name__ == "__main__":
    unittest.main()
