#!/usr/bin/env python3
"""Patch BOINC's file_upload_handler so that it confirms a file only once it is on disk.

A client deletes its copy of an output file when the server says it has it. Stock BOINC says so
when the file is written, but the system keeps written data in memory for some seconds. A server
that stops hard in that time comes back with the file empty or missing, and the work is lost: the
result is refused, and nobody has the file any more.

So the handler syncs a file and its folders before it confirms the file, and before it tells a client
the file's size, because a client that hears the full size takes the file as sent. If the sync fails,
the client gets an error that makes it try again. The file is emptied first: Linux reports a failed
write once only, so the next sync could succeed without the data. An upload that is cut short is synced
too, while its writer can still hear of a failed write.

To report a size, the handler now locks the file as an upload does, so no upload can change it between
the sync and the answer. A file that it may not write to was made read-only after its sync
(fuh_set_completed_permission), so it needs neither.
"""
from __future__ import annotations

import argparse
from pathlib import Path

HELPER_BEFORE = "#define BLOCK_SIZE  (256*1024)\n"
HELPER = """\
// A client deletes its copy when we confirm a file, so the file and its name in the
// folder must be on disk first, and so must the folder, which can be new. If they can't
// be synced, empty the file: a later sync could succeed without the lost data.
// fd must be open for writing, and locked.
//
static bool on_disk(int fd, const char* path) {
    string dir(path);
    dir.erase(dir.rfind('/') + 1);
    bool ok = !fsync(fd);
    for (const string& d: {dir, dir + ".."}) {
        int dfd = ok ? open(d.c_str(), O_RDONLY|O_DIRECTORY) : -1;
        ok = dfd >= 0 && !fsync(dfd);
        int err = errno;
        if (dfd >= 0) close(dfd);
        errno = err;
    }
    if (ok) return true;
    log_messages.printf(MSG_CRITICAL,
        "can't sync %s: %s\\n", path, strerror(errno)
    );
    if (ftruncate(fd, 0) || fsync(fd)) {
        log_messages.printf(MSG_CRITICAL,
            "can't empty %s: %s\\n", path, strerror(errno)
        );
    }
    return false;
}

"""
SYNC = """\
    if (!on_disk(fd, path)) {
        close(fd);
        return return_error(ERR_TRANSIENT, "can't sync file %s\\n", name);
    }
"""
EMPTY_DONE = """\
            "can't open file %s: %s\\n", name, strerror(errno)
        );
    }
    close(fd);
"""
# Before the file is made read-only, so that a read-only file is always on disk
UPLOAD_DONE = "    // upload complete; set new file permissions if configured\n"
WRITE_FAILED = """\
            if (ret < 0) {
                close(fd);
"""
CUT_SHORT = """\
        if (n != m) {
            close(fd);
"""
SIZE_OPEN = "    fd = open(path, O_RDONLY);\n"
SIZE_LOCK = "    if ((pid = checklockf(fd))) {\n"
SIZE = "    retval = stat(path, &sbuf);\n    close(fd);\n"

REPLACEMENTS = (
    (HELPER_BEFORE, HELPER + HELPER_BEFORE),
    (EMPTY_DONE, EMPTY_DONE.replace("    close(fd);\n", SYNC + "    close(fd);\n")),
    (UPLOAD_DONE, SYNC + UPLOAD_DONE),
    (WRITE_FAILED, """\
            if (ret < 0) {
                int err = errno;
                on_disk(fd, path);
                close(fd);
                errno = err;
"""),
    (CUT_SHORT, CUT_SHORT.replace("            close", "            on_disk(fd, path);\n            close")),
    (SIZE_OPEN, """\
    fd = open(path, O_RDWR);
    bool writable = fd >= 0;
    if (!writable && errno == EACCES) fd = open(path, O_RDONLY);
"""),
    (SIZE_LOCK, "    if ((pid = writable ? mylockf(fd) : checklockf(fd))) {\n"),
    (SIZE, SYNC.replace("!on_disk", "writable && !on_disk").replace("name)", "file_name)") + SIZE),
)


def patch_source(text: str) -> str:
    if "on_disk(" in text:
        raise ValueError("already patched")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected 1 of {old!r}, found {count}")
        text = text.replace(old, new)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="sched/file_upload_handler.cpp")
    args = parser.parse_args()
    args.source.write_text(patch_source(args.source.read_text()))


if __name__ == "__main__":
    main()
