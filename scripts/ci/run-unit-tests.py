#!/usr/bin/env python3
"""Run every scripts/**/test_*.py and boinc/scripts/**/test_*.py unit test.

`python3 -m unittest discover -s scripts` reads only scripts/ itself: there is no __init__.py
under scripts/, and discovery does not enter directories that are not packages (every test now
sits in a subdirectory, so it finds none). So this globs the files and runs each in its own
`python3 -m unittest` process from the repository root, as CI always ran them, which keeps one
file's imports and patches out of the next. Exits non-zero if any file fails or collects no
tests. After the modules finish it fails if the run left untracked files in the checkout that were
not there when it started (a test must use a temporary directory outside the checkout); it skips
that check when the checkout is not a git repository. `--list` prints what would run and what is left out. A file left out here must run in a CI
step of its own.
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Path or directory (relative to the repository root) -> why the generic run leaves it out.
EXCLUDE = {
    "scripts/archive": "archived scripts are not maintained and not run by CI (scripts/archive/README.md)",
    "scripts/ocr-bench": "has its own workflow, .github/workflows/ocr-bench.yml",
    "scripts/ocr-survey": "needs Pillow; ci.yml's OCR gold set step runs it (test_transcription imports by directory)",
    "scripts/ocr-node/test_quality_jpeg_cache.py": "needs Pillow; ci.yml's OCR nodes step installs it",
    "scripts/ocr-node/test_quality_jpeg_list.py": "needs Pillow; ci.yml's OCR nodes step installs it",
    "scripts/ops/test_check_index_history.py": "needs fastjsonschema; ci.yml's ops job runs it in its hash-pinned venv",
    "scripts/ops/test_check_version_snapshots.py": "needs fastjsonschema; ci.yml's ops job runs it in its hash-pinned venv",
    "boinc/scripts/test_patch_server_gold_routing.py": "compiles C++ against nlohmann-json3-dev; ci.yml's contrib job installs it",
}
# Median seconds over six runs of ci from 15 to 18 December 2026 (each shard's log ends with them),
# for the modules that took ten seconds or more. The other 168 took 158 seconds between them, so
# they and new modules weigh 1. The two test_changes modules have their times of 1 January 2027 on
# a busy machine, after changes.sh got cheaper and the first began to run four cases at once.
WEIGHTS = {
    "boinc/scripts/onprem/test_held_archive.py": 129,
    "boinc/scripts/test_boinc_scripts.py": 128,
    "scripts/azure/test_env_scripts.py": 125,
    "scripts/ci/test_changes_build_inputs.py": 81,
    "scripts/ci/test_changes.py": 65,
    "boinc/scripts/onprem/controller/test_controller_units.py": 49,
    "scripts/ci/test_gpu_study_yiddish.py": 34,
    "boinc/scripts/onprem/feed-monitor/test_feed_monitor.py": 28,
    "scripts/corpus/test_data_catalog.py": 28,
    "scripts/ci/test_head_of_main.py": 28,
    "scripts/onprem/test_release.py": 27,
    "boinc/scripts/test_onprem_step.py": 26,
    "boinc/scripts/onprem/quality-feed/test_qwen_feed.py": 24,
    "boinc/scripts/test_batch_scheduler.py": 19,
    "boinc/scripts/test_qwen_auto_cohort.py": 18,
    "boinc/scripts/test_boinc_provision.py": 17,
    "boinc/scripts/onprem/quality-feed/test_quality_ship.py": 15,
    "boinc/scripts/test_feed_collect.py": 15,
    "boinc/scripts/onprem/controller/test_held_archive_units.py": 14,
    "boinc/scripts/test_archive_history.py": 14,
    "scripts/onprem/serving/test_serving.py": 12,
    "boinc/scripts/test_handoff_lock.py": 12,
    "scripts/ocr-node/test_check_scan_archive.py": 12,
    "scripts/ci/test_indexnow.py": 11,
}


def selected():
    run, left_out = [], []
    paths = (path for directory in ("scripts", "boinc/scripts")
             for path in ROOT.joinpath(directory).rglob("test_*.py"))
    for path in sorted(paths):
        rel = path.relative_to(ROOT).as_posix()
        why = next((r for p, r in EXCLUDE.items() if rel == p or rel.startswith(p + "/")), None)
        (left_out if why else run).append((rel, why))
    return run, left_out


def shard_files(files, index, count):
    shards = [[] for _ in range(count)]
    loads = [0] * count
    for item in sorted(files, key=lambda item: (-WEIGHTS.get(item[0], 1), item[0])):
        shard = min(range(count), key=lambda i: (loads[i], i))
        shards[shard].append(item)
        loads[shard] += WEIGHTS.get(item[0], 1)
    return sorted(shards[index])


def untracked(root=ROOT):
    """Return the untracked, not ignored paths in the checkout, or None if git cannot say."""
    try:
        result = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all"],
                                cwd=root, capture_output=True, check=False, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    entries = result.stdout.decode(errors="replace").split("\0")
    return {entry[3:] for entry in entries if entry.startswith("?? ")}


def kill_group(proc):
    """Kill the module's process group; it may already be gone."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_module(rel, timeout):
    """Run one test file; return (exit code, its output, whether it timed out).

    The output goes to a file, not a pipe. With a pipe, run() returns only when every process that
    holds the write end has exited, so one orphaned grandchild of a test kept a job silent until
    the job's own timeout, and a timeout here could not have ended the wait either. The module
    gets its own process group, which is killed on a timeout.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "output")
        # Append mode, and a separate handle to read with: a child that outlives the module
        # shares the writing handle, and could otherwise move the reader or write over output.
        with open(path, "ab") as output:
            proc = subprocess.Popen([sys.executable, "-m", "unittest", "-v", rel], cwd=ROOT,
                                    stdout=output, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        try:
            code, timed_out = proc.wait(timeout=timeout), False
        except subprocess.TimeoutExpired:
            kill_group(proc)
            code, timed_out = proc.wait(), True
        except BaseException:
            # Its own session keeps the terminal's Ctrl-C from the module, so end it here.
            kill_group(proc)
            proc.wait()
            raise
        with open(path, errors="replace") as captured:
            return code, captured.read(), timed_out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print the files to run and those left out, then stop")
    parser.add_argument("--shard-index", type=int, default=0, help="zero-based shard index")
    parser.add_argument("--shard-count", type=int, default=1, help="number of isolated CI shards")
    parser.add_argument("--module-timeout-seconds", type=int, default=1200,
                        help="kill a test file that runs longer than this and count it as failed")
    parser.add_argument("--timings", type=Path, help="write per-module durations and outcomes as JSON")
    args = parser.parse_args(argv)
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        parser.error("require shard-count >= 1 and 0 <= shard-index < shard-count")
    run, left_out = selected()
    run = shard_files(run, args.shard_index, args.shard_count)
    if args.list:
        print("\n".join(f"run   {rel}" for rel, _ in run))
        print("\n".join(f"skip  {rel}  ({why})" for rel, why in left_out))
        return 0
    if not run:
        print("error: no script test_*.py files found", file=sys.stderr)
        return 1
    total, failed, timings = 0, [], []
    untracked_before = untracked()
    for rel, _ in run:
        print(f"=== {rel}", flush=True)
        started = time.monotonic()
        code, output, timed_out = run_module(rel, args.module_timeout_seconds)
        print(output, end="", flush=True)
        if timed_out:
            print(f"\nTIMED OUT: {rel} was still running after {args.module_timeout_seconds} seconds "
                  "and was killed; the output above is all it wrote", flush=True)
        summaries = re.findall(r"^Ran (\d+) tests? in", output, re.M)
        count = int(summaries[-1]) if summaries else 0
        timings.append({"file": rel, "seconds": round(time.monotonic() - started, 3),
                        "tests": count, "exitcode": code})
        total += count
        if timed_out:
            failed.append((rel, "timed out"))
        elif code:
            failed.append((rel, "failed"))
        elif count == 0:
            # unittest exits 0 for a module with no tests; a file this runs must contribute some.
            failed.append((rel, "collected no tests"))
    print(f"\n{total} tests in {len(run)} files; {len(left_out)} files left out (see --list)")
    for rel, why in failed:
        print(f"FAILED: {rel} ({why})")
    untracked_after = untracked()
    if untracked_before is not None and untracked_after is not None:
        leaked = sorted(untracked_after - untracked_before)
        if leaked:
            print("\nERROR: the run left untracked files in the checkout; a test must write to a "
                  "temporary directory outside it (tempfile.TemporaryDirectory()):")
            print("\n".join(f"  {path}" for path in leaked))
            failed.append(("(checkout)", "left untracked files"))
    # Every module, to refresh WEIGHTS from a CI log.
    print("\nTime per module, slowest first:")
    for item in sorted(timings, key=lambda item: item["seconds"], reverse=True):
        print(f'{item["seconds"]:8.3f}s {item["tests"]:4} tests {item["file"]}')
    if args.timings:
        args.timings.write_text(json.dumps(timings, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
