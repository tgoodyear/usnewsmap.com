#!/usr/bin/env python3
"""Keep docker_wrapper from failing a task over an image build that worked or could work (#2675).

What the stock wrapper does, and what it does with this patch:

- It always runs `podman build --retry 0`. Podman 3.4.4, which Ubuntu 22.04 ships, answers
  "unknown flag: --retry". The patched wrapper then builds without the flag.
- It fails the task when the output holds "Error", "unable to copy" or "unreachable", even if the
  image was built after a download was retried. The patched wrapper goes by whether the image is
  there, and by that text only if it can't tell.
- It gives up at the first failure, such as a timeout at the registry. The patched wrapper tries
  three more times, after 30, 60 and 120 seconds.
- Podman can't unpack an image that has files of several owners for a user without subordinate user
  ids. The patched wrapper then builds with Podman's `ignore_chown_errors`, which gives all files to
  that user. The worker runs as the container's root, which is that user either way.
- It drops what Podman or Docker printed. The patched wrapper reports it for every failed build, but
  only once while it waits for a lost network connection.

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build
(build-mac-wrapper.sh).
"""
import argparse
from pathlib import Path

REPLACEMENTS = (
    ('int build_image() {\n',
     '// After a failed build: wait, then return true if it should be tried again.\n'
     '//\n'
     'static bool wait_to_build_again(int &failures) {\n'
     '    static const int waits[] = {30, 60, 120};\n'
     '    if (failures == 3) return false;\n'
     '    int seconds = waits[failures++];\n'
     '    fprintf(stderr, "building again in %d seconds\\n", seconds);\n'
     '    for (int i=0; i<seconds; i++) {\n'
     '        check_exit_request();\n'
     '        boinc_sleep(1);\n'
     '    }\n'
     '    return true;\n'
     '}\n\n'
     '// 1 if the image is there, 0 if it is not, -1 if that is unknown. This asks for the ids only:\n'
     '// image_exists() reads a table, and one laid out differently would hide an image that is there.\n'
     '//\n'
     'static int image_state() {\n'
     '    vector<string> out;\n'
     '    string cmd = string("images -q ") + image_name;\n'
     '    if (docker_conn.command(cmd.c_str(), out, verbose_std())) return -1;\n'
     '    int state = 0;\n'
     '    for (string line: out) {\n'
     '        line.erase(line.find_last_not_of(" \\r\\n") + 1);\n'
     '        if (line.empty() || line == "EOM") continue;    // EOM: end of output on Windows\n'
     '        if (line.size() >= 12 && line.find_first_not_of("0123456789abcdef") == string::npos) {\n'
     '            return 1;\n'
     '        }\n'
     '        state = -1;\n'
     '    }\n'
     '    return state;\n'
     '}\n\n'
     'int build_image() {\n'),
    ('    bool test_host_unreachable = false;\n',
     '    int failures = 0;\n'
     '    bool no_retry_flag = false;\n'
     '        // set when Podman is too old for "build --retry"\n'
     '    bool one_owner = false;\n'
     '        // set when this user has no subordinate ids for the owners of the files\n'
     '    bool test_host_unreachable = false;\n'),
    ('        retval = docker_conn.command(cmd, out, verbose_std());\n'
     '        if (\n'
     '            output_has_str(out, "unable to copy")   // podman\n'
     '            || output_has_str(out, "unreachable")   // docker?\n'
     '        ) {\n',
     '        retval = docker_conn.command(cmd, out, verbose_std());\n'
     '        // The output of a build that worked can hold the error of a download that was\n'
     '        // retried, and on Windows retval is 0 for a failed build too.\n'
     '        int state = retval ? 0 : image_state();\n'
     '        bool built = state == 1;\n'
     '        bool change = false;\n'
     '        if (!built && !no_retry_flag && output_has_str(out, "unknown flag: --retry")) {\n'
     '            fprintf(stderr, "this Podman has no build --retry; building without it\\n");\n'
     '            no_retry_flag = change = true;\n'
     '        }\n'
     '        if (!built && !one_owner && docker_type == PODMAN\n'
     '            && output_has_str(out, "insufficient UIDs or GIDs")\n'
     '        ) {\n'
     '            fprintf(stderr, "this user has too few subordinate ids (/etc/subuid, /etc/subgid);"\n'
     '                " building with one owner for all files\\n");\n'
     '            one_owner = change = true;\n'
     '        }\n'
     '        if (change) {\n'
     '            show_output(out, "build");\n'
     '            snprintf(cmd, sizeof(cmd),\n'
     '                "%sbuild \\"%s\\" %s -t %s -f %s %s",\n'
     '                one_owner?"--storage-opt .ignore_chown_errors=true ":"",\n'
     '                escaped_cwd,\n'
     '                docker_type == PODMAN && !no_retry_flag?"--retry 0":"",\n'
     '                image_name, dockerfile, config.build_args.c_str()\n'
     '            );\n'
     '            continue;\n'
     '        }\n'
     '        if (!built && (\n'
     '            output_has_str(out, "unable to copy")   // podman\n'
     '            || output_has_str(out, "unreachable")   // docker?\n'
     '        )) {\n'),
    ('                    fprintf(stderr, "... but test server is reachable; quitting\\n");\n'
     '                }\n'
     '                return -1;\n',
     '                    fprintf(stderr, "... but test server is reachable\\n");\n'
     '                }\n'
     '                show_output(out, "build");\n'
     '                if (wait_to_build_again(failures)) continue;\n'
     '                return -1;\n'),
    ('            test_host_unreachable = true;\n',
     '            if (!test_host_unreachable) show_output(out, "build");\n'
     '            test_host_unreachable = true;\n'),
    ('            fprintf(stderr, "build command failed: %d\\n", retval);\n'
     '            return -1;\n'
     '        }\n'
     '        if (output_has_str(out, "Error")) {\n'
     '            show_output(out, "build");\n'
     '            return -1;\n',
     '            fprintf(stderr, "build command failed: %d\\n", retval);\n'
     '            show_output(out, "build");\n'
     '            if (wait_to_build_again(failures)) continue;\n'
     '            return -1;\n'
     '        }\n'
     '        if (state == 0 || (!built && output_has_str(out, "Error"))) {\n'
     '            show_output(out, "build");\n'
     '            if (wait_to_build_again(failures)) continue;\n'
     '            return -1;\n'),
)


def patch_source(text: str) -> str:
    if "no_retry_flag" in text:
        raise ValueError("the build retry patch is already applied")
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
