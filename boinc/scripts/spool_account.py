#!/usr/bin/env python3
"""Count a `usnm_qwen` results spool against the staged campaigns (#1864). Reads only.

The assimilator writes every `usnm_qwen` result into one directory per batch under the
project's `results/` (`<workunit>__file_<output>`, or `<workunit>_error` and
`<workunit>_no_output_files` when BOINC gave the unit up). `quality collect` looks those files
up by workunit name for every unit staged under a campaign's root
(`<root>/units/<unit>/qwen.json`). Nothing printed how the files of a batch directory divide
among the campaigns, and nothing archives them.

For one batch directory this prints one JSON line: the files and units by kind, the files that
belong to no staged unit of the campaigns given, each campaign's newest file and whether its
published table was written at least a day later, how long the spool has been quiet, and under
`blockers` every condition of the archive rule on #1864 that the spool does not meet. The rule:
a batch's spool may be archived, never deleted, once collect accounts for every file in it, its
newest file is at least 30 days old and no campaign that reads it is on hold.

An empty `blockers` list does not make a spool ready to archive. This is a check of names and
times, and it cannot show that collect read a file:

- Collect joins a page's Qwen readings only once the page's quality unit has its result, and
  publishes the table either way.
- A table's write time is when its collect ended. No file records when it started, so the
  one-day margin only stands in for "started after the campaign's newest file".

No archive step exists. It needs a coverage record written by the collector (#2407).

    spool_account.py --spool <results>/8 --campaign <root>=<published table> [...]
"""

import argparse
import datetime
import json
import os
import re
import stat
import sys
import time
from pathlib import Path


APP = "usnm_qwen"
# crates/usnm-boinc/src/qwen/mod.rs: JOB_FILE, outputs(), units(); the contract's Job::workunit().
JOB_FILE = "qwen.json"
OUTPUTS = ("readings.json", "result.json", "diag.txt")
GAVE_UP = ("_error", "_no_output_files")
UNITS_DIR = "units"
HOLD_FILE = "HOLD"
MAX_JOB_JSON = 512 * 1024
SPOOL_NAME = re.compile(
    r"(" + APP + r"_[0-9a-f]{64})(?:__file_(" + "|".join(re.escape(name) for name in OUTPUTS) + r")|("
    + "|".join(GAVE_UP) + r"))")
# The rule set on #1864. A shorter wait is a change to the rule, not a flag.
MIN_QUIET_DAYS = 30
DAY = 86400
# A table's write time is when a collect ended. This much later than the campaign's newest file
# stands in for "the collect started after that file arrived".
MIN_COLLECT_MARGIN_DAYS = 1
SAMPLE = 10


class Refused(RuntimeError):
    """The spool or a campaign root can't be read as one."""


def require(ok, message):
    if not ok:
        raise Refused(message)


def emit(payload, stream=None):
    print(json.dumps(payload, sort_keys=True), file=stream or sys.stdout, flush=True)


def iso(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def campaign_arg(text):
    """`ROOT` or `ROOT=TABLE`: a campaign's staging root and the table its collect publishes.
    Both resolved, so the report names the same roots from any working directory."""
    root, _, table = text.partition("=")
    if not root:
        raise argparse.ArgumentTypeError("a campaign is ROOT or ROOT=TABLE")
    return Path(root).resolve(), Path(table).resolve() if table else None


def staged_units(root):
    """The workunit names of the units staged under a campaign root, as collect lists them."""
    units = root / UNITS_DIR
    require(units.is_dir(), f"{units} is not a directory")
    names = set()
    with os.scandir(units) as entries:
        for entry in entries:
            job = Path(entry.path) / JOB_FILE
            if not job.is_file():
                continue
            require(job.stat().st_size <= MAX_JOB_JSON, f"{job} is larger than a job record may be")
            try:
                unit = json.loads(job.read_bytes()).get("id")
            except (ValueError, AttributeError):
                unit = None
            require(isinstance(unit, str) and re.fullmatch(r"[0-9a-f]{64}", unit), f"{job} names no job id")
            names.add(f"{APP}_{unit}")
    return names


def list_spool(spool):
    """Every entry of the batch directory by name: (size, mtime_ns) for a regular file, None for
    anything else (a directory, a symlink, a socket)."""
    require(spool.is_dir() and not spool.is_symlink(), f"{spool} is not a directory")
    entries = {}
    with os.scandir(spool) as listing:
        for entry in listing:
            status = entry.stat(follow_symlinks=False)
            entries[entry.name] = (status.st_size, status.st_mtime_ns) if stat.S_ISREG(status.st_mode) else None
    return entries


def account(spool, campaigns, now, min_quiet_days=MIN_QUIET_DAYS):
    """The accounting of one batch directory. Reads only."""
    entries = list_spool(spool)
    staged = {root: staged_units(root) for root, _ in campaigns}
    units, unrecognised, unstaged = {}, [], []
    newest = {root: None for root, _ in campaigns}
    files_of = {root: 0 for root, _ in campaigns}
    for name, entry in sorted(entries.items()):
        match = SPOOL_NAME.fullmatch(name)
        if entry is None or not match:
            unrecognised.append(name)
            continue
        workunit = match[1]
        units.setdefault(workunit, set()).add(match[2] or match[3])
        owners = [root for root in staged if workunit in staged[root]]
        if not owners:
            unstaged.append(name)
        for root in owners:
            files_of[root] += 1
            newest[root] = max(newest[root] or 0, entry[1])
    regular = [entry for entry in entries.values() if entry is not None]
    last = max((entry[1] for entry in regular), default=None)
    quiet_days = None if last is None else (now - last / 1e9) / DAY
    with_result = sum(1 for kinds in units.values() if kinds.issuperset(OUTPUTS))
    gave_up = sum(1 for kinds in units.values() if kinds.intersection(GAVE_UP))
    partial = sorted(workunit for workunit, kinds in units.items()
                     if kinds.intersection(OUTPUTS) and not kinds.issuperset(OUTPUTS))
    # Collect reads a unit's outputs only when all three exist, and no give-up file says BOINC
    # is done with these.
    unreadable = [workunit for workunit in partial if not units[workunit].intersection(GAVE_UP)]

    blockers, by_campaign = [], {}
    margin = MIN_COLLECT_MARGIN_DAYS * DAY * 10**9
    if not entries:
        blockers.append("the spool is empty")
    if unrecognised:
        blockers.append(f"{len(unrecognised)} entries are not {APP} spool files")
    if unstaged:
        blockers.append(f"{len(unstaged)} files belong to no staged unit of the campaigns given")
    if unreadable:
        blockers.append(f"{len(unreadable)} units have some of their {len(OUTPUTS)} outputs and no give-up file; "
                        "collect reads none of them")
    if quiet_days is not None and quiet_days < min_quiet_days:
        blockers.append(f"the newest file is {quiet_days:.1f} days old; the rule asks for {min_quiet_days}")
    for root, table in campaigns:
        held = (root / HOLD_FILE).exists()
        published = None
        if table is not None and table.is_file():
            published = table.stat().st_mtime_ns
        in_spool = set(units).intersection(staged[root])
        row = {"staged_units": len(staged[root]), "units_in_spool": len(in_spool), "files": files_of[root],
               "staged_without_files": len(staged[root]) - len(in_spool),
               "newest": None if newest[root] is None else iso(newest[root] / 1e9),
               "table": None if table is None else str(table),
               "published": None if published is None else iso(published / 1e9),
               "published_after_newest": bool(newest[root] is not None and published is not None
                                              and published >= newest[root] + margin),
               "on_hold": held}
        by_campaign[str(root)] = row
        if held:
            blockers.append(f"{root} is on hold ({HOLD_FILE})")
        if newest[root] is None:
            continue
        if table is None:
            blockers.append(f"{root}: no published table was given, so its last collect is unknown")
        elif published is None:
            blockers.append(f"{root}: {table} is not a file")
        elif not row["published_after_newest"]:
            blockers.append(f"{root}: {table} was not written at least {MIN_COLLECT_MARGIN_DAYS} day after the "
                            "campaign's newest file in the spool, so its collect may have started before that file")
    return {
        "spool": str(spool), "app": APP, "entries": len(entries), "files": len(regular),
        "units": {"total": len(units), "with_result": with_result, "gave_up": gave_up, "partial": len(partial),
                  "partial_without_give_up": {"count": len(unreadable), "sample": unreadable[:SAMPLE]}},
        "unrecognised": {"count": len(unrecognised), "sample": unrecognised[:SAMPLE]},
        "unstaged": {"count": len(unstaged), "sample": unstaged[:SAMPLE]},
        "campaigns": by_campaign,
        "newest": None if last is None else iso(last / 1e9),
        "quiet_days": None if quiet_days is None else round(quiet_days, 1),
        "min_quiet_days": min_quiet_days, "min_collect_margin_days": MIN_COLLECT_MARGIN_DAYS,
        "blockers": blockers,
    }


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--spool", type=Path, required=True, help="one batch directory under the project's results/")
    top.add_argument("--campaign", type=campaign_arg, action="append", required=True, metavar="ROOT[=TABLE]",
                     help="a campaign's staging root and the table its collect publishes (pages.parquet); "
                          "once per campaign that reads this spool")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        emit({"event": "boinc_spool_account", **account(args.spool.resolve(), args.campaign, time.time())})
        return 0
    except Refused as refused:
        emit({"event": "boinc_spool_account", "refused": str(refused)}, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
