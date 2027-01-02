#!/usr/bin/env python3
"""Count a `usnm_qwen` results spool against the staged campaigns (#1864). Reads only.

The assimilator writes every `usnm_qwen` result into one directory per batch under the
project's `results/` (`<workunit>__file_<output>`, or `<workunit>_error` and
`<workunit>_no_output_files` when BOINC gave the unit up). `quality collect` looks those files
up by workunit name for every unit staged under a campaign's root
(`<root>/units/<unit>/qwen.json`). Nothing printed how the files of a batch directory divide
among the campaigns, and nothing archives them.

For one batch directory this prints one JSON line: the files and units by kind, the files that
belong to no staged unit of the campaigns given, each campaign's newest file and how many of its
files its collect's coverage record covers, how long the spool has been quiet, and under
`blockers` every condition of the archive rule on #1864 that the spool does not meet. The rule:
a batch's spool may be archived, never deleted, once collect accounts for every file in it, its
newest file is at least 30 days old and no campaign that reads it is on hold.

"Collect accounts for a file" is read from the coverage record (#2407), `qwen-coverage.json`,
which `quality collect` writes beside the tables it publishes and `qwen page-collect`, the
collector of page-mode units, beside its `ocr_outputs.jsonl`. A file of a campaign is covered
when the record is the one of the tables beside it, names this root and this spool, lists the
file with the size and modification time it has now, and says the file's unit is accounted
for. A campaign with files in the spool and no such record is a blocker.

An empty `blockers` list does not make a spool ready to archive. Nothing here stops a collect
or a new result between this count and a later step. `spool_archive.py` is that step: it runs
this count again under a lock on the archive directory and moves only the files the records
cover (#2407).

    spool_account.py --spool <results>/8 --campaign <root>=<published table> [...] \\
        [--recorded-path <project in the collect's container>=<project here>]
"""

import argparse
import datetime
import hashlib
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
# The contract's MAX_JOB_JSON.
MAX_JOB_JSON = 4 * 1024 * 1024
SPOOL_NAME = re.compile(
    r"(" + APP + r"_[0-9a-f]{64})(?:__file_(" + "|".join(re.escape(name) for name in OUTPUTS) + r")|("
    + "|".join(GAVE_UP) + r"))")
# The rule set on #1864. A shorter wait is a change to the rule, not a flag.
MIN_QUIET_DAYS = 30
DAY = 86400
# crates/usnm-boinc/src/quality/qwen_coverage.rs: FILE, SCHEMA and the tables a record names.
COVERAGE_FILE = "qwen-coverage.json"
COVERAGE_SCHEMA = 2
PAGES_TABLE = "pages.parquet"
# crates/usnm-boinc/src/qwen/page_collect.rs: OCR_OUTPUTS_FILE, the table of a page-collect record.
PAGE_MODE_TABLE = "ocr_outputs.jsonl"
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


def recorded_path_arg(text):
    """`RECORDED=HERE`: a directory as the collect saw it, and the same directory on this host."""
    recorded, _, here = text.partition("=")
    if not (os.path.isabs(recorded) and os.path.isabs(here)) or os.path.normpath(recorded) != recorded:
        raise argparse.ArgumentTypeError("a recorded path is RECORDED=HERE, two absolute paths")
    return recorded, here


def here(path, recorded_paths):
    """A path of a coverage record as this host has it, resolved. Collect runs in a container, which
    can have the project tree under another path, and it records the paths it saw. The longest
    RECORDED directory that holds the path is replaced. A path under none of them is kept as it is."""
    if not isinstance(path, str):
        raise ValueError("a recorded path is not a string")
    for recorded, local in sorted(recorded_paths, key=lambda pair: len(pair[0]), reverse=True):
        if path == recorded or path.startswith(recorded.rstrip("/") + "/"):
            return str(Path(local, os.path.relpath(path, recorded)).resolve())
    return path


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


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class NoRecord(RuntimeError):
    """A campaign's coverage record is missing or is not one this count can use."""


def staged_digest(workunits):
    """The record's `staged_sha256` for these workunit names."""
    return hashlib.sha256("\n".join(sorted(workunits)).encode()).hexdigest()


def read_coverage(table, root, spool, recorded_paths=()):
    """The files the coverage record beside `table` covers in `spool`, and those it lists
    without covering them: two dicts of name to (bytes, mtime_ns), when the run listed the
    spool, the pages more than one staged unit reads, where a unit of this spool has a
    result for one, and the digest of the units that were staged (`staged_digest`). The tables
    hold one unit's reading of a shared page at most.
    `recorded_paths` maps the record's directories to this host's (`here`).
    Raises NoRecord with the reason when the record can't be used."""
    path = table.with_name(COVERAGE_FILE)
    if not path.is_file():
        raise NoRecord(f"{path} is not a file, so nothing shows which files its collect read")
    try:
        record = json.loads(path.read_bytes())
        if not isinstance(record, dict) or record.get("schema") != COVERAGE_SCHEMA:
            raise ValueError(f"its schema is not {COVERAGE_SCHEMA}")
        tables, spools, units = record["tables"], record["spools"], record["units"]
        shared_pages, staged_sha256 = record["shared_pages"], record["staged_sha256"]
        if not (isinstance(tables, dict) and isinstance(spools, list) and isinstance(units, list)
                and isinstance(shared_pages, list) and isinstance(staged_sha256, str)):
            raise ValueError("tables, spools, units, shared_pages or staged_sha256 has the wrong type")
        main = next((name for name in (PAGES_TABLE, PAGE_MODE_TABLE) if name in tables), None)
        if main is None:
            raise ValueError(f"it names no {PAGES_TABLE} and no {PAGE_MODE_TABLE}")
        if here(record.get("qwen_root"), recorded_paths) != str(root):
            raise NoRecord(f"{path} is the record of {record.get('qwen_root')}, not of {root}")
        # A digest alone can't tell the tables apart: two empty row files have the same one.
        if table.name != main:
            raise NoRecord(f"{path} is the record of {main}, not of {table.name}, so it covers nothing")
        for name, digest in sorted(tables.items()):
            # The record names the tables it was written with by file name, in its own directory.
            beside = path.with_name(name)
            if not isinstance(name, str) or os.path.basename(name) != name or not beside.is_file() \
                    or sha256_file(beside) != digest:
                raise NoRecord(f"{path} is not the record of the {name} beside it, so it covers nothing")
        spools = [here(path, recorded_paths) for path in spools]
        covered, listed, here_units = {}, {}, set()
        for unit in units:
            index = unit["spool"]
            if not (isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(spools)):
                raise ValueError("a unit names a spool the record does not list")
            if spools[index] != str(spool):
                continue
            here_units.add(unit["workunit"])
            into = covered if unit["accounted"] is True else listed
            for entry in unit["files"]:
                size, mtime = entry["bytes"], entry["mtime_ns"]
                if not (isinstance(entry["name"], str) and type(size) is int and type(mtime) is int):
                    raise ValueError("a file entry has the wrong type")
                # A unit's entry covers that unit's own files and no other unit's.
                match = SPOOL_NAME.fullmatch(entry["name"])
                if not match or match[1] != unit["workunit"]:
                    raise ValueError(f"unit {unit['workunit']} lists {entry['name']}, which is not one of its files")
                into[entry["name"]] = (size, mtime)
        shared = []
        for page in shared_pages:
            doc_id, staged, results = page["doc_id"], page["staged"], page["results"]
            if not (isinstance(doc_id, str) and type(staged) is int and isinstance(results, list)
                    and all(isinstance(workunit, str) for workunit in results)):
                raise ValueError("a shared page has the wrong type")
            if here_units.intersection(results):
                shared.append({"doc_id": doc_id, "staged": staged, "results": results})
        return covered, listed, record.get("listed_at"), shared, staged_sha256
    except (ValueError, KeyError, TypeError) as error:
        raise NoRecord(f"{path} can't be read as a coverage record ({error})") from error
    except OSError as error:
        # The record or a table it names can't be opened: a blocker for this campaign, not a
        # reason to print nothing about the others.
        raise NoRecord(f"{path} or a table beside it can't be read ({error})") from error


def account(spool, campaigns, now, min_quiet_days=MIN_QUIET_DAYS, recorded_paths=()):
    """The accounting of one batch directory. Reads only."""
    entries = list_spool(spool)
    staged = {root: staged_units(root) for root, _ in campaigns}
    units, unrecognised, unstaged = {}, [], []
    newest = {root: None for root, _ in campaigns}
    files_of = {root: [] for root, _ in campaigns}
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
            files_of[root].append(name)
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
        coverage = None
        if files_of[root] and published is not None:
            try:
                covered, listed, listed_at, shared, then_staged = read_coverage(table, root, spool, recorded_paths)
            except NoRecord as missing:
                coverage = {"record": None, "reason": str(missing)}
            else:
                # A file the record lists with another size or time changed after the listing.
                # One it does not list arrived after it, or is read from another spool.
                changed = [name for name in files_of[root]
                           if entries[name] != covered.get(name, listed.get(name, entries[name]))]
                moved = set(changed)
                unaccounted = [name for name in files_of[root] if name in listed and name not in moved]
                unlisted = [name for name in files_of[root] if name not in covered and name not in listed]
                coverage = {"record": str(table.with_name(COVERAGE_FILE)), "listed_at": listed_at,
                            "covered": len(files_of[root]) - len(changed) - len(unaccounted) - len(unlisted),
                            "not_listed": {"count": len(unlisted), "sample": unlisted[:SAMPLE]},
                            "changed_since": {"count": len(changed), "sample": changed[:SAMPLE]},
                            "unit_not_accounted": {"count": len(unaccounted), "sample": unaccounted[:SAMPLE]},
                            "staged_as_recorded": then_staged == staged_digest(staged[root]),
                            "shared_pages": {"count": len(shared), "sample": shared[:SAMPLE]}}
        row = {"staged_units": len(staged[root]), "units_in_spool": len(in_spool), "files": len(files_of[root]),
               "staged_without_files": len(staged[root]) - len(in_spool),
               "newest": None if newest[root] is None else iso(newest[root] / 1e9),
               "table": None if table is None else str(table),
               "published": None if published is None else iso(published / 1e9),
               "coverage": coverage, "on_hold": held}
        by_campaign[str(root)] = row
        if held:
            blockers.append(f"{root} is on hold ({HOLD_FILE})")
        if newest[root] is None:
            continue
        if table is None:
            blockers.append(f"{root}: no published table was given, so its last collect is unknown")
        elif published is None:
            blockers.append(f"{root}: {table} is not a file")
        elif coverage["record"] is None:
            blockers.append(f"{root}: {coverage['reason']}")
        elif coverage["covered"] != len(files_of[root]):
            blockers.append(f"{root}: {len(files_of[root]) - coverage['covered']} of its {len(files_of[root])} "
                            f"files are not covered by {coverage['record']}")
        elif not coverage["staged_as_recorded"]:
            # Another unit of a page the record lists, or a second one of a page it doesn't.
            blockers.append(f"{root}: units were staged or removed after the collect of {coverage['record']}, so its "
                            "shared pages may be out of date; collect this campaign again")
    return {
        "spool": str(spool), "app": APP, "entries": len(entries), "files": len(regular),
        "units": {"total": len(units), "with_result": with_result, "gave_up": gave_up, "partial": len(partial),
                  "partial_without_give_up": {"count": len(unreadable), "sample": unreadable[:SAMPLE]}},
        "unrecognised": {"count": len(unrecognised), "sample": unrecognised[:SAMPLE]},
        "unstaged": {"count": len(unstaged), "sample": unstaged[:SAMPLE]},
        "campaigns": by_campaign,
        "newest": None if last is None else iso(last / 1e9),
        "quiet_days": None if quiet_days is None else round(quiet_days, 1),
        "min_quiet_days": min_quiet_days,
        "blockers": blockers,
    }


def add_recorded_path(top):
    top.add_argument("--recorded-path", type=recorded_path_arg, action="append", default=[], metavar="RECORDED=HERE",
                     help="a directory as the coverage records name it and the same directory here, when collect ran "
                          "in a container that has the project tree under another path")


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--spool", type=Path, required=True, help="one batch directory under the project's results/")
    top.add_argument("--campaign", type=campaign_arg, action="append", required=True, metavar="ROOT[=TABLE]",
                     help="a campaign's staging root and the table its collect publishes (pages.parquet, or "
                          "ocr_outputs.jsonl from qwen page-collect, with qwen-coverage.json beside it). "
                          "Once per campaign that reads this spool")
    add_recorded_path(top)
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        emit({"event": "boinc_spool_account", **account(
            args.spool.resolve(), args.campaign, time.time(), recorded_paths=args.recorded_path)})
        return 0
    except Refused as refused:
        emit({"event": "boinc_spool_account", "refused": str(refused)}, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
