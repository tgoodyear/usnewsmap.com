#!/usr/bin/env python3
"""Let docker_wrapper run a task where Podman can't limit what a container uses (#2748).

When BOINC runs from a login on Ubuntu 22.04, systemd gives that user the `memory` and `pids`
cgroup controllers but not `cpu`. Podman then creates a container with `--cpus` and refuses to
start it. With this patch the wrapper makes the container again without the CPU limit and starts
that. The memory and process limits stay. `crun` and `runc` each say it in their own words.

The packaged Linux BOINC service has no cgroup of its own that Podman may write to. There `crun`
ignores all limits without a word, and `runc` refuses to start a container that has any. So for
runc's refusal the patch takes out the memory and process limits too. The task then runs as it does
with crun, and all security options stay. Any other failed start still ends the task.

The stock wrapper also drops what Podman or Docker printed when a command fails, so a result
says only "start command failed: -1". The patched one reports it.

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build
(build-mac-wrapper.sh).
"""
import argparse
from pathlib import Path

REPLACEMENTS = (
    ('int create_container() {\n',
     '// Set when the container is made again without a CPU limit\n'
     '//\n'
     'static bool no_cpu_limit = false;\n\n'
     'int create_container() {\n'),
    ('    if (aid.ncpus > 1) {\n'
     '        snprintf(buf, sizeof(buf), " --cpus %f", aid.ncpus);\n',
     '    if (aid.ncpus > 1 && !no_cpu_limit) {\n'
     '        snprintf(buf, sizeof(buf), " --cpus %f", aid.ncpus);\n'),
    ('        fprintf(stderr, "create command failed: %d\\n", retval);\n',
     '        fprintf(stderr, "create command failed: %d\\n", retval);\n'
     '        show_output(out, "create");\n'),
    ('        fprintf(stderr, "%s command failed: %d\\n", op, retval);\n',
     '        fprintf(stderr, "%s command failed: %d\\n", op, retval);\n'
     '        show_output(out, op);\n'),
    ('// Clean up at end of job.\n',
     '// Take an option written as "--name=value" out of the container arguments\n'
     '// from job.toml. "option" ends with the "=".\n'
     '//\n'
     'static void remove_option(string &args, const char *option) {\n'
     '    size_t start = args.find(option);\n'
     '    if (start == string::npos) return;\n'
     '    size_t end = args.find(\' \', start);\n'
     '    args.erase(start, end == string::npos ? end : end + 1 - start);\n'
     '}\n\n'
     '// Start the container. If the user running BOINC may not limit CPU use, make it\n'
     '// again without that limit. If runc says no limit is possible, leave out all.\n'
     '//\n'
     'int start_container() {\n'
     '    char cmd[1024];\n'
     '    vector<string> out;\n'
     '    snprintf(cmd, sizeof(cmd), "start %s", container_name);\n'
     '    int retval = docker_conn.command(cmd, out, verbose_std());\n'
     '    if (!retval && !output_has_str(out, "Error")) return 0;\n'
     '    fprintf(stderr, "start command failed: %d\\n", retval);\n'
     '    show_output(out, "start");\n'
     '    if (output_has_str(out, "rootless needs no limits")) {\n'
     '        fprintf(stderr, "no CPU, memory or process limit is possible here; starting without them\\n");\n'
     '        remove_option(config.create_args, "--memory=");\n'
     '        remove_option(config.create_args, "--memory-swap=");\n'
     '        remove_option(config.create_args, "--pids-limit=");\n'
     '    } else if (output_has_str(out, "controller `cpu` is not available")      // crun\n'
     '        || output_has_str(out, "/cpu.max: no such file or directory")        // runc\n'
     '    ) {\n'
     '        fprintf(stderr, "no CPU limit is possible here; starting without one\\n");\n'
     '    } else {\n'
     '        return retval ? retval : -1;\n'
     '    }\n'
     '    no_cpu_limit = true;\n'
     '    remove_option(config.create_args, "--cpus=");\n'
     '    retval = container_op("container rm");\n'
     '    if (retval) return retval;\n'
     '    retval = create_container();\n'
     '    if (retval) return retval;\n'
     '    return container_op("start");\n'
     '}\n\n'
     '// Clean up at end of job.\n'),
    ('        retval = container_op("start");\n',
     '        retval = start_container();\n'),
)


def patch_source(text: str) -> str:
    if "no_cpu_limit" in text:
        raise ValueError("the CPU limit patch is already applied")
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
