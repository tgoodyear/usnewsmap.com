#!/usr/bin/env python3
"""Let docker_wrapper build its image with a Podman that has no `build --retry` (#2675).

The stock wrapper always runs `podman build --retry 0`. Podman 3.4.4, which Ubuntu 22.04 ships,
answers "unknown flag: --retry", and the task fails before it reads a page. With this patch the
wrapper builds again without the flag. Podman then uses its own default for retries.

The stock wrapper also drops what Podman or Docker printed when the build fails. The patched one
reports it.

Applied to the Linux build (boinc/images/base/Containerfile) and the Mac build
(build-mac-wrapper.sh).
"""
import argparse
from pathlib import Path

REPLACEMENTS = (
    ('    bool test_host_unreachable = false;\n',
     '    bool no_retry_flag = false;\n'
     '        // set when Podman is too old for "build --retry"\n'
     '    bool test_host_unreachable = false;\n'),
    ('        retval = docker_conn.command(cmd, out, verbose_std());\n'
     '        if (\n',
     '        retval = docker_conn.command(cmd, out, verbose_std());\n'
     '        if (!no_retry_flag && output_has_str(out, "unknown flag: --retry")) {\n'
     '            fprintf(stderr, "this Podman has no build --retry; building without it\\n");\n'
     '            no_retry_flag = true;\n'
     '            snprintf(cmd, sizeof(cmd),\n'
     '                "build \\"%s\\" -t %s -f %s %s",\n'
     '                escaped_cwd, image_name, dockerfile, config.build_args.c_str()\n'
     '            );\n'
     '            continue;\n'
     '        }\n'
     '        if (\n'),
    ('            fprintf(stderr, "build command failed: %d\\n", retval);\n',
     '            fprintf(stderr, "build command failed: %d\\n", retval);\n'
     '            show_output(out, "build");\n'),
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
