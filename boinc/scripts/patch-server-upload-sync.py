#!/usr/bin/env python3
"""Patch BOINC's file_upload_handler so that it confirms a file only once it is on disk.

A client deletes its copy of an output file when the server says it has it. Stock BOINC says so
when the file is written, but the system keeps written data in memory for some seconds. A server
that stops hard in that time comes back with the file empty or missing, and the work is lost: the
result is refused, and nobody has the file any more.

So the handler syncs a file and its folder before it confirms the file, and before it tells a client the file's size,
because a client that hears the full size takes the file as sent. If the sync fails, the client
gets an error that makes it try again. The file is emptied first: Linux reports a failed write
once only, so the next sync could succeed without the data.
"""
from __future__ import annotations

import argparse
from pathlib import Path

HELPER_BEFORE = "#define BLOCK_SIZE  (256*1024)\n"
HELPER = """\
// A client deletes its copy when we confirm a file, so the file and its name in the
// folder must be on disk first. If they can't be synced, empty the file: a later sync
// could succeed without the lost data.
//
static bool on_disk(int fd, const char* path) {
    string dir(path);
    dir.erase(dir.rfind('/') + 1);
    int dfd = open(dir.c_str(), O_RDONLY|O_DIRECTORY);
    bool ok = dfd >= 0 && !fsync(fd) && !fsync(dfd);
    int err = errno;
    if (dfd >= 0) close(dfd);
    if (ok) return true;
    log_messages.printf(MSG_CRITICAL,
        "can't sync %s: %s\\n", path, strerror(err)
    );
    if (truncate(path, 0)) {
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
        return return_error(ERR_TRANSIENT, "can't sync file %s\\n", NAME);
    }
"""
CLOSE_AND_CONFIRM = "    close(fd);\n    return return_success(0);\n}\n"
SIZE = "    retval = stat(path, &sbuf);\n    close(fd);\n"


def patch_source(text: str) -> str:
    if "on_disk(" in text:
        raise ValueError("already patched")
    # accept_empty_file and copy_socket_to_file both end with CLOSE_AND_CONFIRM
    for old, new, want in (
        (HELPER_BEFORE, HELPER + HELPER_BEFORE, 1),
        (CLOSE_AND_CONFIRM, SYNC.replace("NAME", "name") + CLOSE_AND_CONFIRM, 2),
        (SIZE, SYNC.replace("NAME", "file_name") + SIZE, 1),
    ):
        count = text.count(old)
        if count != want:
            raise ValueError(f"expected {want} of {old!r}, found {count}")
        text = text.replace(old, new)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="sched/file_upload_handler.cpp")
    args = parser.parse_args()
    args.source.write_text(patch_source(args.source.read_text()))


if __name__ == "__main__":
    main()
