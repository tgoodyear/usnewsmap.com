#!/usr/bin/env python3
"""Archive a quiet `usnm_qwen` results spool that collect has covered (#1864, #2407).

`spool_account.py` counts one batch directory against the campaign roots that stage its units
and lists, under `blockers`, every condition of the archive rule the spool does not meet. The
rule was set on #1864: a batch's spool may be archived, never deleted, once collect accounts for
every file in it, its newest file is at least 30 days old and no campaign that reads it is on
hold. This tool is the archive step. It moves the whole batch directory's files into
--archive-dir, never part of it. A dry run unless --apply is given.

What it adds to the count:

- Every campaign given needs its collect's coverage record, `qwen-coverage.json`, beside the
  table given. A campaign without one is refused, even one with no file in the spool. Only the
  files a record covers, with the size and modification time the record lists, are planned. A
  file no record covers is refused.
- When more than one staged unit reads a page, every unit's files are archived, and the tables
  hold one unit's reading of the page at most. --apply writes those pages, with the units that
  have a result, to `<archive-dir>/shared-pages.json` before it moves anything. A dry run prints
  their count and a sample (#1864).
- An exclusive lock on `<archive-dir>/.lock`, taken before the intent or the receipt is read and
  held until the receipt is written. A second run while one holds it is refused.
- Before the first removal, on a first run and on a resume, the archive's `files/`, the archive
  directory and each of its ancestors are synced, so the copies and the directories that name
  them are on disk before any original goes.
- A campaign the scheduled feed collects is refused. The feed's runners read the batch directory by
  its fixed path, so after the archive they would read an emptied spool. The feed's list is on
  another host, so the operator gives it: --feed-campaign for each name, or --no-feed-campaigns.

Every file is copied, read back and compared by SHA-256, and only then removed from the spool.
The copy keeps each file's name and modification time under `<archive-dir>/files`, so a full
collect can still read it by naming that directory as its spool.

What this tool cannot see, and the operator checks before --apply: that the BOINC database
holds no unsent or in-progress workunit of the batch, and that every collect that reads the
batch directory is stopped. Collect stays stopped until `<archive-dir>/receipt.json` exists,
and only then is it pointed at `<archive-dir>/files`.

A step stopped half way is resumed by running it again with the same arguments: the intent
file names the files, and a file is removed only when its verified copy is in the archive.
A resume is refused while a campaign of the plan is on hold.

    spool_archive.py --spool <results>/8 --campaign <root>=<published table> [...] \\
        --feed-campaign <name> [...] --archive-dir <dir> \\
        [--recorded-path <project in the collect's container>=<project here>] [--expect-files N --apply]
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spool_account as counted  # noqa: E402

APP, HOLD_FILE, COVERAGE_FILE = counted.APP, counted.HOLD_FILE, counted.COVERAGE_FILE
Refused, require, emit, iso = counted.Refused, counted.require, counted.emit, counted.iso
list_spool, sha256_file = counted.list_spool, counted.sha256_file

SCHEMA_VERSION = 2
SHARED_PAGES = "shared-pages.json"
INTENT, MANIFEST, RECEIPT, FILES, LOCK = "intent.json", "manifest.json", "receipt.json", "files", ".lock"


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_ancestors(target):
    """`files/`, the archive directory and every ancestor up to `/`, as retain.rs does for
    retained evidence. An earlier run may have made any of them without syncing its parent."""
    fsync_dir(target / FILES)
    for directory in (target, *target.parents):
        fsync_dir(directory)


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
        # The time first, so the fsync below makes it durable with the data.
        os.utime(out.fileno(), ns=(mtime_ns, mtime_ns))
        os.fsync(out.fileno())
    os.replace(partial, path)


def take_lock(target):
    """An exclusive, non-blocking lock on `<archive-dir>/.lock`. Held while the file is open.
    Only an --apply run creates the file."""
    # Read-write even when it exists: an exclusive flock over NFS needs a writable descriptor.
    flags = os.O_RDWR if (target / LOCK).exists() else os.O_RDWR | os.O_CREAT
    return flock(os.open(target / LOCK, flags, 0o644), target / LOCK)


def flock(fd, what):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Refused(f"{what} is held by another archive run; nothing was read or changed")
    return fd


def check_holds(roots):
    held = sorted(root for root in roots if (Path(root) / HOLD_FILE).exists())
    require(not held, f"{', '.join(held[:1])} is on hold ({HOLD_FILE}); the archive is not resumed, "
                      "and collect stays stopped while the spool is half moved")


def feed_campaign_arg(text):
    """A name as the feed's units give it: NAME, or --native-campaign's NAME=COLLECTOR. Anything else,
    such as a root's path, is refused, because it would match no root and pass unseen."""
    name = text.partition("=")[0]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", name):
        raise argparse.ArgumentTypeError("a feed campaign is the bare name the feed's unit gives it, not a path")
    return name


def campaign_arg(text):
    """`spool_account`'s campaign, and the root's path as it was given, which may be a symlink."""
    root, table = counted.campaign_arg(text)
    return root, table, os.path.abspath(text.partition("=")[0])


def fed_roots(roots, given, feed_campaigns):
    """The roots the scheduled feed collects: it reads `/project/qwen/<name>` for each name. `roots`
    are resolved, and `given` maps each to the paths it was given by. A root counts under the name
    of each of those paths, under its own, and under any symlink to it beside one of them."""
    names = set(feed_campaigns)

    def is_fed(root):
        paths = [Path(root), *map(Path, given.get(str(root), ()))]
        return any(path.name in names or any((path.parent / name).resolve() == Path(root) for name in names)
                   for path in paths)

    return sorted(str(root) for root in roots if is_fed(root))


def given_paths(campaigns):
    """Each campaign's resolved root to every path that names it on the command line."""
    given = {}
    for root, _, path in campaigns:
        given.setdefault(str(root), set()).add(path)
    return {root: sorted(paths) for root, paths in given.items()}


def fed_message(roots):
    return (f"{', '.join(roots)}: the scheduled feed collects this campaign and would read the emptied spool. "
            "Take it off the feed for good, or leave the spool where it is")


def check_files_dir(target):
    """`files/` has to be a real directory inside the archive, so the syncs reach its parents."""
    files = target / FILES
    require(not files.is_symlink() and files.is_dir(), f"{files} is not a directory of its own")


def inside(path, parent):
    return path == parent or parent in path.parents


def covered_files(spool, campaigns, recorded_paths=()):
    """Every file the campaigns' coverage records cover in `spool`, by name to (bytes, mtime_ns),
    and each campaign's pages that more than one staged unit reads. A campaign without a usable
    record is refused, whether or not it has files here."""
    covered, shared = {}, {}
    for root, table in campaigns:
        require(table is not None, f"{root}: no published table was given, so no coverage record can be read")
        try:
            files, _, _, shared[str(root)], _ = counted.read_coverage(table, root, spool, recorded_paths)
        except counted.NoRecord as missing:
            raise Refused(f"{root}: {missing}") from missing
        covered.update(files)
    return covered, shared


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
    if args.apply:
        target.mkdir(parents=True, exist_ok=True)
    elif not (target / LOCK).exists():
        # A dry run writes nothing. An --apply run makes the lock file before it writes anything
        # else, so with no lock file there is no intent or receipt to read.
        return plan(args, spool, target, now, None)
    lock = take_lock(target)
    try:
        # The spool too: two runs that archive one spool into two directories don't share a lock file.
        spool_lock = flock(os.open(spool, os.O_RDONLY), spool)
    except BaseException:
        os.close(lock)
        raise
    try:
        require(not (target / RECEIPT).exists(), f"{target / RECEIPT} exists: this archive is finished")
        if (target / INTENT).exists():
            return resume(args, spool, target)
        return plan(args, spool, target, now, lock)
    finally:
        os.close(spool_lock)
        os.close(lock)


def plan(args, spool, target, now, lock):
    campaigns = [(root, table) for root, table, _ in args.campaign]
    given = given_paths(args.campaign)
    report = counted.account(spool, campaigns, now, recorded_paths=args.recorded_path)
    summary = {"event": "boinc_spool_archive", "applied": False, "archive_dir": str(target), **report}
    covered, shared = covered_files(spool, campaigns, args.recorded_path)
    entries = list_spool(spool)
    if len(entries) != report["entries"]:
        report["blockers"].append("the spool changed while it was counted")
    fed = fed_roots([root for root, _ in campaigns], given, args.feed_campaign)
    if fed:
        report["blockers"].append(fed_message(fed))
    uncovered = sorted(name for name, entry in entries.items() if entry is None or covered.get(name) != entry)
    if uncovered:
        report["blockers"].append(f"{len(uncovered)} spool files are not covered by a coverage record "
                                  f"({', '.join(uncovered[:1])})")
    if report["blockers"] or not args.apply:
        emit(summary)
        return 1 if report["blockers"] else 0
    require(lock is not None, "an --apply run holds no lock")
    require(args.expect_files is not None, "--apply needs --expect-files, the file count of the dry run")
    require(args.expect_files == report["files"],
            f"--expect-files {args.expect_files} is not the {report['files']} files the spool holds now")
    require(entries, "the spool is empty")
    (target / FILES).mkdir(exist_ok=True)
    check_files_dir(target)
    require(not any((target / FILES).iterdir()), f"{target / FILES} is not empty and no intent file names its files")
    # Before the intent, so an archive that moved a file always has the list.
    write_json(target / SHARED_PAGES, {"schema": SCHEMA_VERSION, "spool": str(spool), "campaigns": shared})
    # Only what the records cover, as they list it. The spool was checked equal to that above. The
    # digest of the shared pages' list lets a resume tell it is the plan's.
    write_json(target / INTENT, {
        "schema": SCHEMA_VERSION, "spool": str(spool), "app": APP, "account": report, "given": given,
        "shared_pages_sha256": sha256_file(target / SHARED_PAGES),
        "files": {name: list(covered[name]) for name in sorted(entries)},
    })
    return move(spool, target, summary)


def resume(args, spool, target):
    intent = json.loads((target / INTENT).read_text())
    require(intent.get("schema") == SCHEMA_VERSION and intent.get("spool") == str(spool),
            f"{target / INTENT} is another spool's or another version's")
    shared = target / SHARED_PAGES
    require(shared.is_file() and not shared.is_symlink()
            and sha256_file(shared) == intent.get("shared_pages_sha256"),
            f"{shared} is not the list of shared pages {target / INTENT} was written with; the archive is not resumed")
    summary = {"event": "boinc_spool_archive", "applied": False, "archive_dir": str(target), "resumed": True,
               **intent["account"]}
    # The plan's own roots, not this run's --campaign: a hold set after the plan stops the rest of
    # the move too, and a dry run says so.
    check_holds(intent["account"]["campaigns"])
    # Likewise a campaign put on the feed since the plan, under any path the plan or this run gives.
    given = given_paths(args.campaign)
    for root, paths in intent.get("given", {}).items():
        given[root] = sorted({*paths, *given.get(root, ())})
    fed = fed_roots(intent["account"]["campaigns"], given, args.feed_campaign)
    require(not fed, fed_message(fed) + ". The archive is not resumed, and collect stays stopped while the "
                                        "spool is half moved")
    if not args.apply:
        emit(summary)
        return 0
    return move(spool, target, summary)


def move(spool, target, summary):
    """Copy, verify, sync, then remove. Only the files the intent names, and only while the spool
    holds nothing else and none of them changed. The caller holds the lock."""
    intent = json.loads((target / INTENT).read_text())
    wanted = {name: tuple(entry) for name, entry in intent["files"].items()}
    require(wanted, f"{target / INTENT} names no file")
    roots = intent["account"]["campaigns"]
    check_files_dir(target)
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
    write_json(manifest_path, {"schema": SCHEMA_VERSION, "spool": str(spool), "files": digests})
    # On a first run and on a resume alike: nothing is removed until the copies' directories are
    # durable all the way up.
    sync_ancestors(target)

    there = check_spool()
    removed = 0
    for name in sorted(there):
        # A hold set while the files were copied, or while they are removed, stops the rest.
        check_holds(roots)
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
    check_holds(roots)
    receipt = {"schema": SCHEMA_VERSION, "spool": str(spool), "files": len(wanted),
               "bytes": sum(entry[0] for entry in wanted.values()), "finished": iso(time.time())}
    write_json(target / RECEIPT, receipt)
    emit({**summary, "applied": True, "copied": copied, "removed": removed, "archived_files": len(wanted),
          "collect_spool": str(target / FILES)})
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--spool", type=Path, required=True, help="one batch directory under the project's results/")
    top.add_argument("--campaign", type=campaign_arg, action="append", required=True,
                     metavar="ROOT=TABLE",
                     help="a campaign's staging root and the table its collect publishes (pages.parquet, or "
                          "ocr_outputs.jsonl from qwen page-collect, with qwen-coverage.json beside it). "
                          "Once per campaign that reads this spool")
    counted.add_recorded_path(top)
    feed = top.add_mutually_exclusive_group(required=True)
    feed.add_argument("--feed-campaign", type=feed_campaign_arg, action="append", metavar="NAME",
                      help="a campaign the scheduled feed collects, once per name in CAMPAIGN, NATIVE_QWEN_ARGS and "
                           "X08_QWEN_ARGS of the feed's /etc/usnm/quality-results*.env files. A --campaign root "
                           "of that name is refused")
    feed.add_argument("--no-feed-campaigns", action="store_const", const=[], dest="feed_campaign",
                      help="the scheduled feed collects no campaign: its units are stopped and disabled")
    top.add_argument("--archive-dir", type=Path, required=True,
                     help="where this batch's files go; its files/ directory is then the collect spool")
    top.add_argument("--expect-files", type=int, help="the file count of the dry run; required with --apply")
    top.add_argument("--apply", action="store_true", help="make the change; without it nothing is written")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return archive(args, time.time())
    except Refused as refused:
        emit({"event": "boinc_spool_archive", "refused": str(refused)}, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
