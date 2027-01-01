#!/usr/bin/env python3
"""Patch BOINC GPU plan classes, batch isolation, and workunit-aware app selection."""
from __future__ import annotations

import argparse
from pathlib import Path

ELIGIBILITY_ORIGINAL = '} else if (!strcmp(gpu_type, "apple")) {'
ELIGIBILITY_PATCHED = '} else if (!strcmp(gpu_type, "apple") || !strcmp(gpu_type, "apple_gpu")) {'
DISPATCH_ORIGINAL = '} else if (strstr(gpu_type, "apple_gpu") == gpu_type) {'
DISPATCH_PATCHED = '} else if (strstr(gpu_type, "apple_gpu") == gpu_type || !strcmp(gpu_type, "apple")) {'

BATCH_INFEASIBLE_ORIGINAL = """\
    if (pc->max_batch && wu->batch > pc->max_batch) {
        if (config.debug_version_select) {
            log_messages.printf(MSG_NORMAL,
                "[version] batch#%d too new for plan class '%s' (%ld)\\n",
                wu->batch, pc->name, pc->max_batch
            );
        }
        return true;
    }
    return false;"""

BATCH_INFEASIBLE_PATCHED = """\
    if (pc->max_batch && wu->batch > pc->max_batch) {
        if (config.debug_version_select) {
            log_messages.printf(MSG_NORMAL,
                "[version] batch#%d too new for plan class '%s' (%ld)\\n",
                wu->batch, pc->name, pc->max_batch
            );
        }
        return true;
    }
    // A class that names its own bounds (min_batch/max_batch in plan_class_spec.xml) is judged by
    // them alone: the stock checks above already refuse any other batch, so the table below
    // would only second-guess the spec (and refuse a class it doesn't list, like docker_lines).
    if (wu && wu->batch > 0 && !pc->min_batch && !pc->max_batch) {
        const int expected_batch = pc->docker
            ? (!strcmp(pc->name, "docker_mt_2b") ? 12
            : (!strcmp(pc->name, "docker_nvidia_cuda_8b") ? 18
            : (!strcmp(pc->name, "docker_intel_opencl_4b") ? 104 : 1)))
            : (strstr(pc->name, "_8b") != NULL ? 8
            : ((strstr(pc->name, "_2b") != NULL || !strcmp(pc->name, "mt")) ? 2 : 0));
        // The plain class `docker` also takes 7301, the batch of trial readings and of nothing
        // else (docs/boinc/apps/trial-models.md).
        const bool trial = pc->docker && !strcmp(pc->name, "docker") && wu->batch == 7301;
        if (expected_batch && wu->batch != expected_batch && !trial) {
            return true;
        }
    }
    return false;"""

BATCH_CHECK_ORIGINAL = """\
    if (min_wu_id || max_wu_id || min_batch || max_batch) {
        if (wu_is_infeasible_for_plan_class(this, wu)) {
            return false;
        }
    }"""

BATCH_CHECK_PATCHED = """\
    if (min_wu_id || max_wu_id || min_batch || max_batch || (wu && wu->batch > 0)) {
        wu_restricted_plan_class = true;
        if (wu_is_infeasible_for_plan_class(this, wu)) {
            return false;
        }
    }"""

VERSION_CACHE_ORIGINAL = "    while (bavi != g_wreq->best_app_versions.end()) {"
VERSION_CACHE_PATCHED = """\
    // A version (including NULL) chosen for another WU may have different ID/batch eligibility.
    while (!wu_restricted_plan_class && bavi != g_wreq->best_app_versions.end()) {"""


def patch_version_source(text: str) -> str:
    count = text.count(VERSION_CACHE_ORIGINAL)
    if count != 1:
        raise ValueError(f"expected exactly 1 app-version cache loop, found {count}")
    return text.replace(VERSION_CACHE_ORIGINAL, VERSION_CACHE_PATCHED, 1)


def patch_source(text: str) -> str:
    for label, target, replacement in (
        ("eligibility", ELIGIBILITY_ORIGINAL, ELIGIBILITY_PATCHED),
        ("dispatch", DISPATCH_ORIGINAL, DISPATCH_PATCHED),
        ("batch infeasibility gate", BATCH_INFEASIBLE_ORIGINAL, BATCH_INFEASIBLE_PATCHED),
        ("batch restriction check", BATCH_CHECK_ORIGINAL, BATCH_CHECK_PATCHED),
    ):
        count = text.count(target)
        if count != 1:
            raise ValueError(f"expected exactly 1 occurrence of the {label} branch {target!r}, found {count}")
        text = text.replace(target, replacement, 1)
    return text


def patch_file(path: Path) -> None:
    path = Path(path)
    path.write_text(patch_source(path.read_text()))


patch = patch_file


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--version-source", type=Path, required=True)
    args = parser.parse_args()
    updates = {
        args.source: patch_source(args.source.read_text()),
        args.version_source: patch_version_source(args.version_source.read_text()),
    }
    for path, text in updates.items():
        path.write_text(text)


if __name__ == "__main__":
    main()
