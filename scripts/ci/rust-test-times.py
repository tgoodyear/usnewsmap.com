#!/usr/bin/env python3
"""Summarize per-binary test durations: from stable libtest output (--log) or from the JUnit
report cargo-nextest writes (--junit, given once for each report)."""
import argparse
from pathlib import Path
import re
import xml.etree.ElementTree as ET


def timings(text):
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    binary = None
    rows = []
    for line in text.splitlines():
        running = re.search(r"\b(Running|Doc-tests)\s+(.+)", line)
        if running:
            binary = running[2].strip()
        result = re.search(r"test result: (\w+)\..*finished in ([\d.]+)s", line)
        if result and binary:
            rows.append((float(result[2]), result[1], binary))
            binary = None
    return sorted(rows, reverse=True)


def junit_timings(text):
    """One row per test binary in a nextest JUnit report: the sum of its tests' times (they
    run side by side, so this is CPU-ish time, not the binary's wall time), `FAILED` when
    any test failed or errored, else `ok`."""
    rows = []
    for suite in ET.fromstring(text).iter("testsuite"):
        cases = list(suite.iter("testcase"))
        failed = any(c.find("failure") is not None or c.find("error") is not None for c in cases)
        total = sum(float(c.get("time", 0)) for c in cases)
        rows.append((total, "FAILED" if failed else "ok", suite.get("name", "")))
    return sorted(rows, reverse=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--log", type=Path)
    sources.add_argument("--junit", type=Path, action="append")
    args = parser.parse_args()
    if args.log:
        rows = timings(args.log.read_text())
    else:
        rows = sorted((r for path in args.junit for r in junit_timings(path.read_text())), reverse=True)
    if not rows:
        parser.error("no completed Rust test binaries found")
    # nextest runs a binary's tests side by side: the figure is their times added up.
    print("| Summed test seconds | Result | Test binary |" if args.junit else "| Seconds | Result | Test binary |")
    print("|---:|---|---|")
    for seconds, result, binary in rows:
        print(f"| {seconds:.2f} | {result} | `{binary}` |")


if __name__ == "__main__":
    main()
