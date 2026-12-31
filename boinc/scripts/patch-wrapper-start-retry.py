#!/usr/bin/env python3
"""Let docker_wrapper try a task again later when its container can't be created or started.

A computer that runs many tasks at once can be too busy for Podman, or for the virtual machine
Podman runs in on a Mac: a create or a start then fails, though the same task works minutes later.
The stock wrapper fails the task at once. With this patch it removes the container and asks the
BOINC client to run the task again after 10, 20 and then 30 minutes. If it fails a fourth time, the
task fails as before. The same applies when Podman doesn't answer about the container for five
minutes at the start.

The tries are counted in `usnm_start_failures` in the slot, which the client keeps until the task
ends. When that count can't be read or written, the task fails at once, so a full disk or a damaged
file can't keep it going.

When Podman doesn't answer, the container that is removed may be an earlier run's, still reading a
page. The wrapper then leaves `usnm_wrapper_stopped`, so the worker doesn't take that for a kill of
the page (patch-wrapper-temporary-exit.py, crates/usnm-boinc/src/memgate.rs).

Applied to the Linux build (boinc/images/base/Containerfile), the Mac build (build-mac-wrapper.sh)
and the Windows build (build-windows-wrapper.ps1), after the other patches.
"""
import argparse
from pathlib import Path

FUNCTION = r'''#include <cerrno>

#define START_FAILURES_FILE "usnm_start_failures"

// Tell the worker that this wrapper, not a lack of memory, ended the last run.
//
static void note_wrapper_stopped() {
    FILE* f = fopen("usnm_wrapper_stopped", "w");
    if (f) fclose(f);
}

// The container can't be created or started now, and has been removed.
// Ask the client to run the task again later, up to 3 times, else fail it.
//
static void retry_start_later() {
    int failures = 0;
    FILE* f = fopen(START_FAILURES_FILE, "r");
    if (f) {
        if (fscanf(f, "%d", &failures) != 1 || failures < 0) failures = 3;
        fclose(f);
    } else if (errno != ENOENT) {
        failures = 3;
    }
    if (failures < 3) {
        failures++;
        f = fopen(START_FAILURES_FILE, "w");
        bool saved = f && fprintf(f, "%d\n", failures) > 0;
        if (f && fclose(f)) saved = false;
        if (saved) {
            fprintf(stderr, "the container can't be started now; trying again in %d minutes (%d of 3)\n",
                10*failures, failures
            );
            boinc_temporary_exit(600*failures, "The container could not be started");
        }
    }
    // The worker may have asked for a restart meanwhile. The client would follow that request
    // instead of failing the task.
    remove(TEMPORARY_EXIT_FILE);
    boinc_finish(1);
}

'''

REPLACEMENTS = (
    ('int main(int argc, char** argv) {\n', FUNCTION + 'int main(int argc, char** argv) {\n'),
    ('            fprintf(stderr, "get_container_state() failed: %d\\n", retval);\n'
     '            cleanup();\n'
     '            boinc_finish(1);\n',
     '            fprintf(stderr, "get_container_state() failed: %d\\n", retval);\n'
     '            cleanup();\n'
     '            note_wrapper_stopped();\n'
     '            retry_start_later();\n'),
    ('            fprintf(stderr, "create_container() failed: %d\\n", retval);\n'
     '            cleanup();\n'
     '            boinc_finish(1);\n',
     '            fprintf(stderr, "create_container() failed: %d\\n", retval);\n'
     '            cleanup();\n'
     '            retry_start_later();\n'),
    ('            fprintf(stderr, "start failed: %d\\n", retval);\n'
     '            container_op("kill");\n'
     '            cleanup();\n'
     '            boinc_finish(1);\n',
     '            fprintf(stderr, "start failed: %d\\n", retval);\n'
     '            container_op("kill");\n'
     '            cleanup();\n'
     '            retry_start_later();\n'),
)


def patch_source(text: str) -> str:
    if "retry_start_later" in text:
        raise ValueError("the start retry patch is already applied")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected exactly 1 occurrence in docker_wrapper.cpp, found {count}: {old.strip()}")
        text = text.replace(old, new, 1)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True)
    source = parser.parse_args().source
    source.write_text(patch_source(source.read_text()))


if __name__ == "__main__":
    main()
