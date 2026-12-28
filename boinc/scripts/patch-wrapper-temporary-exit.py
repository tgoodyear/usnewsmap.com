#!/usr/bin/env python3
"""Let a task in docker_wrapper ask the BOINC client to run it again later (#2732).

The worker in the container asks with BOINC's `boinc_temporary_exit` file in the slot. The
stock wrapper calls boinc_finish() when the container ends, which also leaves
`boinc_finish_called` there. The client postpones the task, but never deletes that file, and
aborts the task five minutes after its restart ("Process still present 5 min after writing
finish file"). With this patch the wrapper exits with status 0 and leaves no finish file when
the request is there. The client deletes the request when it restarts the task.

The worker keeps the request in the slot while it reads a page, in case the container is killed
(exit 137, or 143 when it is stopped). A container that ends with any other error, such as a
crash of the worker, isn't postponed: the wrapper removes the request and reports the exit code.

The wrapper itself kills the container when it can't get its status. It then leaves
`usnm_wrapper_stopped` beside the request, so the worker doesn't take that for a kill of the
page it was reading (crates/usnm-boinc/src/memgate.rs).

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build
(build-mac-wrapper.sh).
"""
import argparse
from pathlib import Path

REPLACEMENTS = (
    ('JOB_STATUS poll_app() {\n',
     '// End the task: postponed if the app asked for that, else finished.\n'
     '//\n'
     'static void finish_or_postpone(int status) {\n'
     '    if (boinc_file_exists(TEMPORARY_EXIT_FILE)) {\n'
     '        fprintf(stderr, "the app asked for a temporary exit\\n");\n'
     '        exit(0);\n'
     '    }\n'
     '    boinc_finish(status);\n'
     '}\n\n'
     'JOB_STATUS poll_app() {\n'),
    ('            case JOB_FAIL:\n'
     '                container_op("kill");\n'
     '                cleanup();\n'
     '                boinc_finish(1);\n',
     '            case JOB_FAIL:\n'
     '                container_op("kill");\n'
     '                cleanup();\n'
     '                if (boinc_file_exists(TEMPORARY_EXIT_FILE)) {\n'
     '                    FILE* stopped = fopen("usnm_wrapper_stopped", "w");\n'
     '                    if (stopped) fclose(stopped);\n'
     '                }\n'
     '                finish_or_postpone(1);\n'),
    ('                cleanup();\n'
     '                boinc_finish(container_exit_code);\n',
     '                cleanup();\n'
     '                // The worker asked and ended, or the container was killed or stopped.\n'
     '                // Any other end is a failure of its own, reported with its exit code.\n'
     '                if (container_exit_code != 0 && container_exit_code != 137\n'
     '                    && container_exit_code != 143) {\n'
     '                    remove(TEMPORARY_EXIT_FILE);\n'
     '                }\n'
     '                finish_or_postpone(container_exit_code);\n'),
)


def patch_source(text: str) -> str:
    if "finish_or_postpone" in text:
        raise ValueError("the temporary exit patch is already applied")
    for old, new in REPLACEMENTS:
        if (count := text.count(old)) != 1:
            raise ValueError(f"expected exactly 1 occurrence in docker_wrapper.cpp, found {count}: {old.strip()}")
        text = text.replace(old, new, 1)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    source = parser.parse_args().source
    source.write_text(patch_source(source.read_text()))


if __name__ == "__main__":
    main()
