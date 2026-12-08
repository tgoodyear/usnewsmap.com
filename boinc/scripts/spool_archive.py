#!/usr/bin/env python3
"""Count a `usnm_qwen` results spool against the staged campaigns, and archive a quiet one (#1864).

The assimilator writes every `usnm_qwen` result into one directory per batch under the
project's `results/` (`<workunit>__file_<output>`, or `<workunit>_error` and
`<workunit>_no_output_files` when BOINC gave the unit up). `quality collect` reads those files
by workunit name for every unit staged under a campaign's root (`<root>/units/<unit>/qwen.json`),
so a file is accounted for when its workunit is a staged unit of a campaign that collect has
published since the file arrived. Collect reads a unit's three outputs only when all three are
there, so a unit with some of them and no give-up file is not accounted for. Nothing archived
these files, and nothing printed that count.

Two steps, both for one batch directory:

  account  Reads only. Prints the spool's files by kind, the files that belong to no staged
           unit of the campaigns given, each campaign's newest file and whether its published
           table was written at least a day later, how long the spool has been quiet, and every
           reason an archive of it would be refused.
  archive  A dry run unless --apply is given. Moves the whole batch directory's files into
           --archive-dir, never part of it: every file is copied, read back and compared by
           SHA-256, and only then removed from the spool. Refused while `account` lists a reason.

The archive follows the rule the science coordinator set on #1864: a batch's spool may be
archived, never deleted, once collect accounts for every file in it, its newest file is at
least 30 days old and no campaign that reads it is on hold. The copy keeps each file's name and
modification time under `<archive-dir>/files`, so a full collect can still read it by naming
that directory as its spool.

The tool reads a table's write time, not the time its collect started. No file records that
start, so the table has to be at least a day newer than the campaign's newest file. That
covers a collect that runs for less than a day from its listing of the spool to its publish.

What this tool cannot see, and the operator checks before --apply: that the BOINC database
holds no unsent or in-progress workunit of the batch, and that every collect that reads the
batch directory is stopped. A collect that publishes a complete snapshot from a spool that is
empty or half moved would publish its tables without those readings. Collect stays stopped
until `<archive-dir>/receipt.json` exists, and only then is it pointed at `<archive-dir>/files`.

A step stopped half way is resumed by running it again with the same arguments: the intent
file names the files, and a file is removed only when its verified copy is in the archive.
A resume is refused while a campaign of the plan is on hold.

    spool_archive.py account --spool <results>/8 --campaign <root>=<published table> [...]
    spool_archive.py archive --spool <results>/8 --campaign <root>=<published table> [...] \\
        --archive-dir <dir> [--expect-files N --apply]
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path


SCHEMA_VERSION = 1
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
# The science coordinator's rule on #1864. A shorter wait is a change to the rule, not a flag.
MIN_QUIET_DAYS = 30
DAY = 86400
# A table's write time is when a collect ended. This much later than the campaign's newest file
# stands in for "the collect started after that file arrived".
MIN_COLLECT_MARGIN_DAYS = 1
SAMPLE = 10
INTENT, MANIFEST, RECEIPT, FILES = "intent.json", "manifest.json", "receipt.json", "files"


class Refused(RuntimeError):
    """The step can't go on safely; nothing further was changed."""


def require(ok, message):
    if not ok:
        raise Refused(message)


def emit(payload, stream=None):
    print(json.dumps(payload, sort_keys=True), file=stream or sys.stdout, flush=True)


def iso(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as data:
        for chunk in iter(lambda: data.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, payload):
    """Written to a sibling, fsynced, then renamed: a file under its final name is complete."""
    partial = path.with_name(path.name + ".partial")
    with open(partial, "wb") as out:
        out.write((json.dumps(payload, sort_keys=True, indent=1) + "\n").encode())
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, path)
    fsync_dir(path.parent)


def copy_file(source, path, mtime_ns):
    partial = path.with_name(path.name + ".partial")
    with open(source, "rb") as data, open(partial, "wb") as out:
        shutil.copyfileobj(data, out, 1 << 20)
        out.flush()
        os.fsync(out.fileno())
    os.utime(partial, ns=(mtime_ns, mtime_ns))
    os.replace(partial, path)


def campaign_arg(text):
    """`ROOT` or `ROOT=TABLE`: a campaign's staging root and the table its collect publishes.
    Both resolved here: the intent file keeps the roots, and a resume from another working
    directory has to read the same ones."""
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

    refusals, by_campaign = [], {}
    margin = MIN_COLLECT_MARGIN_DAYS * DAY * 10**9
    if not entries:
        refusals.append("the spool is empty")
    if unrecognised:
        refusals.append(f"{len(unrecognised)} entries are not {APP} spool files")
    if unstaged:
        refusals.append(f"{len(unstaged)} files belong to no staged unit of the campaigns given")
    if unreadable:
        refusals.append(f"{len(unreadable)} units have some of their {len(OUTPUTS)} outputs and no give-up file; "
                        "collect reads none of them")
    if quiet_days is not None and quiet_days < min_quiet_days:
        refusals.append(f"the newest file is {quiet_days:.1f} days old; the rule asks for {min_quiet_days}")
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
            refusals.append(f"{root} is on hold ({HOLD_FILE})")
        if newest[root] is None:
            continue
        if table is None:
            refusals.append(f"{root}: no published table was given, so its last collect is unknown")
        elif published is None:
            refusals.append(f"{root}: {table} is not a file")
        elif not row["published_after_newest"]:
            refusals.append(f"{root}: {table} was not written at least {MIN_COLLECT_MARGIN_DAYS} day after the "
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
        "archivable": not refusals, "refusals": refusals,
    }, entries


def inside(path, parent):
    return path == parent or parent in path.parents


def verified(copy, entry, digest):
    """Is the archive's copy the file the intent names? By size and content: the archive's file
    system may keep a coarser modification time than the spool's."""
    if not copy.is_file() or copy.is_symlink():
        return False
    return copy.stat().st_size == entry[0] and sha256_file(copy) == digest


def archive(args, now):
    spool, target = args.spool.resolve(), args.archive_dir.resolve()
    require(not inside(target, spool) and not inside(spool, target),
            "--archive-dir and --spool must not hold one another")
    require(not (target / RECEIPT).exists(), f"{target / RECEIPT} exists: this archive is finished")
    intent_path = target / INTENT
    if intent_path.exists():
        return resume(args, spool, target)
    report, entries = account(spool, args.campaign, now)
    summary = {"event": "boinc_spool_archive", "applied": False, "archive_dir": str(target), **report}
    if report["refusals"] or not args.apply:
        emit(summary)
        return 1 if report["refusals"] else 0
    require(args.expect_files is not None, "--apply needs --expect-files, the file count of the dry run")
    require(args.expect_files == report["files"],
            f"--expect-files {args.expect_files} is not the {report['files']} files the spool holds now")
    (target / FILES).mkdir(parents=True, exist_ok=True)
    require(not any((target / FILES).iterdir()), f"{target / FILES} is not empty and no intent file names its files")
    write_json(intent_path, {
        "schema": SCHEMA_VERSION, "spool": str(spool), "app": APP, "account": report,
        "files": {name: list(entry) for name, entry in sorted(entries.items())},
    })
    return move(spool, target, summary)


def resume(args, spool, target):
    intent = json.loads((target / INTENT).read_text())
    require(intent.get("schema") == SCHEMA_VERSION and intent.get("spool") == str(spool),
            f"{target / INTENT} is another spool's or another version's")
    summary = {"event": "boinc_spool_archive", "applied": False, "archive_dir": str(target), "resumed": True,
               **intent["account"]}
    # The plan's own roots, not this run's --campaign: a hold set after the plan stops the rest of
    # the move too, and a dry run says so.
    held = sorted(root for root in intent["account"]["campaigns"] if (Path(root) / HOLD_FILE).exists())
    require(not held, f"{', '.join(held[:1])} is on hold ({HOLD_FILE}); the archive is not resumed, "
                      "and collect stays stopped while the spool is half moved")
    if not args.apply:
        emit(summary)
        return 0
    return move(spool, target, summary)


def move(spool, target, summary):
    """Copy, verify, then remove. Only the files the intent names, and only while the spool holds
    nothing else and none of them changed."""
    intent = json.loads((target / INTENT).read_text())
    wanted = {name: tuple(entry) for name, entry in intent["files"].items()}
    manifest_path = target / MANIFEST
    digests = json.loads(manifest_path.read_text())["files"] if manifest_path.exists() else {}

    def check_spool():
        now_there = list_spool(spool)
        extra = sorted(set(now_there) - set(wanted))
        require(not extra, f"{len(extra)} entries arrived in the spool after the archive was planned "
                           f"({', '.join(extra[:1])}); nothing more was removed")
        changed = sorted(name for name, entry in now_there.items() if entry != wanted[name])
        require(not changed, f"{len(changed)} spool files changed after the archive was planned "
                             f"({', '.join(changed[:1])}); nothing more was removed")
        return now_there

    there = check_spool()
    copied = 0
    for name in sorted(wanted):
        copy = target / FILES / name
        if name not in there:
            # Removed by an earlier run, which only removes what the manifest vouches for.
            require(name in digests and verified(copy, wanted[name], digests[name]),
                    f"{name} is in neither the spool nor the archive as the intent names it")
            continue
        if name in digests and verified(copy, wanted[name], digests[name]):
            continue
        source = spool / name
        state = source.lstat()
        require((state.st_size, state.st_mtime_ns) == wanted[name],
                f"{name} changed in the spool after the archive was planned; nothing was removed")
        digest = sha256_file(source)
        copy_file(source, copy, wanted[name][1])
        require(verified(copy, wanted[name], digest), f"the archive's copy of {name} is not the spool's file")
        digests[name] = digest
        copied += 1
    fsync_dir(target / FILES)
    write_json(manifest_path, {"schema": SCHEMA_VERSION, "spool": str(spool), "files": digests})

    there = check_spool()
    removed = 0
    for name in sorted(there):
        # Checked again at each file: the listing above is as old as the removals before this one.
        state = (spool / name).lstat()
        require(stat.S_ISREG(state.st_mode) and (state.st_size, state.st_mtime_ns) == wanted[name],
                f"{name} changed in the spool while it was being emptied; it was not removed")
        os.unlink(spool / name)
        removed += 1
    fsync_dir(spool)
    late = sorted(list_spool(spool))
    require(not late, f"{len(late)} entries arrived in the spool while it was being emptied "
                      f"({', '.join(late[:1])}); no receipt was written")
    receipt = {"schema": SCHEMA_VERSION, "spool": str(spool), "files": len(wanted),
               "bytes": sum(entry[0] for entry in wanted.values()), "finished": iso(time.time())}
    write_json(target / RECEIPT, receipt)
    emit({**summary, "applied": True, "copied": copied, "removed": removed, "archived_files": len(wanted),
          "collect_spool": str(target / FILES)})
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = top.add_subparsers(dest="step", required=True)
    both = {}
    for name, text in (("account", "count the spool against the campaigns; reads only"),
                       ("archive", "move a quiet, fully collected spool into the archive")):
        both[name] = step = steps.add_parser(name, help=text)
        step.add_argument("--spool", type=Path, required=True,
                          help="one batch directory under the project's results/")
        step.add_argument("--campaign", type=campaign_arg, action="append", required=True, metavar="ROOT[=TABLE]",
                          help="a campaign's staging root and the table its collect publishes "
                               "(pages.parquet); once per campaign that reads this spool")
    step = both["archive"]
    step.add_argument("--archive-dir", type=Path, required=True,
                      help="where this batch's files go; its files/ directory is then the collect spool")
    step.add_argument("--expect-files", type=int, help="the file count of the dry run; required with --apply")
    step.add_argument("--apply", action="store_true", help="make the change; without it nothing is written")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.step == "account":
            report, _ = account(args.spool.resolve(), args.campaign, time.time())
            emit({"event": "boinc_spool_account", **report})
            return 0
        return archive(args, time.time())
    except Refused as refused:
        emit({"event": f"boinc_spool_{args.step}", "refused": str(refused)}, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
