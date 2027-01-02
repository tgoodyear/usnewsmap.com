#!/usr/bin/env python3
"""Patch BOINC's script_validator so that a second copy of a finished task gets its credit.

A task is sent to another computer when the first is late. If both then deliver, the validator
checks the second copy against the accepted one. It first runs the init script on both, and a
missing file makes the second copy invalid, with no credit. But batch_collect_assimilator moves
the accepted copy's files out of upload/ as soon as it is accepted, so every second copy that
came after that was refused.

An app without a compare script does not look at the accepted copy at all: every second copy
matches. So its init script is not run again on a result that is already valid. The second copy's
own files are checked as before. An app with a compare script still needs both copies.
"""
from __future__ import annotations

import argparse
from pathlib import Path

ORIGINAL = """\
int init_result(const RESULT& result, void*&) {
    if (init_script.empty()) {
        return 0;
    }
"""
PATCHED = ORIGINAL + """\
    // Without a compare script nothing reads the accepted copy, and the assimilator
    // has moved its files out of upload/
    if (compare_script.empty() && result.validate_state == VALIDATE_STATE_VALID) {
        return 0;
    }
"""


def patch_source(text: str) -> str:
    count = text.count(ORIGINAL)
    if count != 1 or PATCHED in text:
        raise ValueError(f"expected exactly 1 unpatched init_result, found {count}")
    return text.replace(ORIGINAL, PATCHED, 1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="sched/script_validator.cpp")
    args = parser.parse_args()
    args.source.write_text(patch_source(args.source.read_text()))


if __name__ == "__main__":
    main()
