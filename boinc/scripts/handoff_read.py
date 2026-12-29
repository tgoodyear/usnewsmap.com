#!/usr/bin/env python3
"""Read-only steps over the hand-off root on the BOINC host (#1367), for a controller on another
host. onprem-step.sh runs these for `--target handoff --step read-object|read-journals`.

    handoff_read.py --root DIR read-object --object scheduler/inventory.json [--optional]
    handoff_read.py --root DIR [--max-journals N] [--settle-secs S] [--plan NAME] read-journals
                   [--changed-within SECS]

read-object prints the JSON document (at most 16 MiB), or `null` when --optional and it is absent.
--max-journals (10,000 by default, at most 500,000) is the most journals read-journals reads; a
larger one also raises read-object's limit by 16 MiB for each 10,000 or part of them, since the
inventory names every journal.
read-journals prints {"journals": {name: {"sha256": ..., "record": ...}}} for every
dispatch/jobs/<64 hex>/record.json, listed and checked again after reading. A round that finds one
changed reads again only the journals that are new or no longer the file read before, round after
round for up to --settle-secs (60 by default, and never fewer than 6 rounds), then refused, so
thousands of journals settle while other plans' collects rewrite a few.
--plan names the plan that reads (PLAN_SCOPE): from the SNAPSHOT_ATTEMPTS-th round on, a journal
of another named plan that is added or rewritten during the round is taken as it was read, and
the output then carries "tolerated": <count>. A journal of the reading plan, or of no plan, must
still be quiet.
--changed-within leaves out the journals last written more than SECS seconds before this read
began, by this host's clock, so a caller that holds an earlier full read pays for the few written
since and not for all of them. The limit on their number still counts every journal.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

MAX_OBJECT = 16 * 1024 * 1024
MAX_JOURNAL = 131072
MAX_JOBS = 10000
# The most --max-journals may raise MAX_JOBS to, as batch_scheduler.py's --max-journals.
MAX_JOURNALS_CEILING = 500000
# A collect or export on the host rewrites a journal now and then while a snapshot is read; the
# read checks again until a round finds nothing moved (#1367). A round after the first reads only
# what changed, so it costs a listing and a stat of each journal, not a read of all of them.
# With about ten plans collecting side by side, some journal moved in each of six rounds over
# about 5 s on 52 ticks of 11 Dec 2026, and each such tick was lost. The read now goes on for a
# time budget instead: at least SNAPSHOT_ATTEMPTS rounds, and more while SNAPSHOT_BUDGET seconds
# have not passed, with a pause that grows by SNAPSHOT_PAUSE a round up to SNAPSHOT_PAUSE_MAX.
SNAPSHOT_ATTEMPTS = 6
SNAPSHOT_BUDGET = 60.0
SNAPSHOT_BUDGET_CEILING = 600.0
SNAPSHOT_PAUSE = 0.25
SNAPSHOT_PAUSE_MAX = 2.0
# From this round on, a read for a plan takes other plans' moving journals as they were read
# (--plan). One plan's long collect (2,666 s on 12 Dec 2026, catching up after an outage) rewrote
# journals through the whole 60 s budget, and every other plan's read failed. The controller's
# REST read has tolerated the same since #2051: a plan's own journals change only in its own
# tick, and under the admission lock no other plan claims, exports or submits, so another plan's
# journal taken as it stood a moment ago can only keep a cap fuller than it is.
TOLERATE_FROM = SNAPSHOT_ATTEMPTS
PLAN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
OBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")
JOB = re.compile(r"[0-9a-f]{64}")


class ReadError(Exception):
    pass


class ChangedError(ReadError):
    """The journals changed while the snapshot was read; reading again can succeed."""


class GoneError(ChangedError):
    """A journal was removed while it was read (the archive or retention took its job)."""


def safe(root, name):
    if not OBJECT.fullmatch(name) or any(part in (".", "..") for part in name.split("/")):
        raise ReadError("invalid object path")
    path = root / name
    return path


def read_with_stat(path, limit):
    """The bytes of a regular file and the stat of the file they came from, opened once without
    following a link and read at most limit + 1 bytes, so a file swapped in after a size check
    cannot get past the limit."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ReadError("missing or unsafe object") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ReadError("missing or unsafe object")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ReadError("object exceeds limit")
    return data, info


def read_bounded(path, limit):
    return read_with_stat(path, limit)[0]


def identity(info):
    """Which file a journal is: a write makes a new file (renamed or linked into place, as
    LocalStore writes), and a change in place moves its size or times, so the same identity
    is the same bytes. The archive's ETag is the same device, inode, size and mtime."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def current(path):
    """The identity of the file at path now, or None when it is gone."""
    try:
        return identity(path.lstat())
    except FileNotFoundError:
        return None


def check_root(root):
    """The same root the runner demands before it mounts one: canonical, owned by the runner's
    user and mode 0700, so no other account can plant what the controller then trusts."""
    info = root.stat()
    if (not root.is_absolute() or root.resolve() != root or info.st_uid != os.geteuid()
            or info.st_mode & 0o777 != 0o700):
        raise ReadError("hand-off root must be canonical, owned by the runner user and mode 0700")


def object_limit():
    """read-object's limit: MAX_OBJECT for each 10,000 journals or part of them, so the
    inventory, which names every journal and workunit, still fits a larger --max-journals."""
    return MAX_OBJECT * max(1, -(-MAX_JOBS // 10000))


def read_object(root, name, optional=False):
    path = safe(root, name)
    if not path.exists() and not path.is_symlink():
        if optional:
            return "null"
        raise ReadError("missing or unsafe object")
    if path.resolve() != path:
        raise ReadError("missing or unsafe object")
    text = read_bounded(path, object_limit()).decode()
    json.loads(text)
    return text.strip()


def listing(root, since=None):
    """The journals' names; with `since` (seconds of this host's clock), those written from then on.
    A write is a rename, which sets the ctime, so an mtime that was carried over hides nothing."""
    jobs = root / "dispatch/jobs"
    if not jobs.is_dir() or jobs.resolve() != jobs:
        raise ReadError("dispatch inventory is missing or unsafe")
    names, count = [], 0
    with os.scandir(jobs) as entries:
        found = [entry for entry in entries if JOB.fullmatch(entry.name)]
    for entry in found:
        # From the directory itself, without a stat of each.
        if not entry.is_dir(follow_symlinks=False):
            if not os.path.lexists(entry.path):
                continue
            raise ReadError("unsafe job directory")
        try:
            info = os.lstat(f"{entry.path}/record.json")
        except FileNotFoundError:
            # No journal, or the job is gone since the directory was listed (the archive removes
            # emptied job directories), as a listing a moment later would show.
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ReadError("unsafe journal")
        count += 1
        if since is None or max(info.st_mtime, info.st_ctime) >= since:
            names.append(f"dispatch/jobs/{entry.name}/record.json")
    if count > MAX_JOBS:
        raise ReadError("dispatch inventory limit; reconcile drained journals")
    return sorted(names)


def read_journal(root, name):
    path = root / name
    try:
        data, info = read_with_stat(path, MAX_JOURNAL)
    except ReadError:
        # Only a journal that is gone changed; an oversized or unsafe one is refused as it is.
        if path.exists() or path.is_symlink():
            raise ReadError("invalid/oversized journal metadata") from None
        raise GoneError("journal changed during read") from None
    record = json.loads(data)
    if record["job"]["id"] != name.split("/")[2]:
        raise ReadError("journal filename/identity mismatch")
    return {"identity": identity(info), "sha256": hashlib.sha256(data).hexdigest(), "record": record}


def foreign(record, plan):
    """Whether a journal belongs to another named plan than `plan`; one with no plan never does."""
    owner = record.get("plan") if isinstance(record, dict) else None
    return plan is not None and isinstance(owner, str) and PLAN.fullmatch(owner) is not None and owner != plan


def snapshot_round(root, held, plan=None, tolerate=False, since=None):
    """One round over the journals: list them, read each that is new or no longer the file held
    from an earlier round, then list again and check every one is still the file read. Raises
    ChangedError when a journal was added or rewritten; `held` keeps what was read for the next
    round. A journal removed meanwhile is left out instead: removal is final (the archive or
    retention took the job), so the snapshot is the inventory as it stands at the second
    listing. Without this a long archive, which removes a job directory every second or so,
    failed every tick that read the journals while it ran.

    With `tolerate` (and a `plan`), a journal of another plan added or rewritten during the round
    is taken as it was read, each one whole and checked against its name, instead of failing the
    round; one of `plan` or of no plan still raises ChangedError. `since` is listing's."""
    names = listing(root, since)
    for name in set(held) - set(names):
        del held[name]
    for name in list(names):
        if name not in held or current(root / name) != held[name]["identity"]:
            try:
                held[name] = read_journal(root, name)
            except GoneError:
                held.pop(name, None)
    again = listing(root, since)
    tolerated = set()
    if set(again) - set(names) and not tolerate:
        raise ChangedError("journal inventory changed during read")
    # Added since the first listing, or listed again but gone when read: it came back, which
    # only a rewrite does.
    missing = [name for name in again if name not in held]
    if missing and not tolerate:
        raise ChangedError("journal changed during read")
    for name in missing:
        try:
            held[name] = read_journal(root, name)
        except GoneError:
            continue
        if not foreign(held[name]["record"], plan):
            raise ChangedError("journal changed during read")
        tolerated.add(name)
    if any(current(root / name) is not None for name in again if name not in held):
        # Gone when read but there again now: its plan is unknown, so it is not left out.
        raise ChangedError("journal changed during read")
    names = [name for name in again if name in held]
    for name in set(held) - set(names):
        del held[name]
    for name in names:
        now = current(root / name)
        if now is None:
            del held[name]
        elif now != held[name]["identity"]:
            if not (tolerate and foreign(held[name]["record"], plan)):
                raise ChangedError("journal changed during read")
            tolerated.add(name)
    names = [name for name in names if name in held]
    journals = {name: {"sha256": held[name]["sha256"], "record": held[name]["record"]} for name in names}
    out = {"journals": journals}
    if tolerated:
        out["tolerated"] = len(tolerated & set(names))
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


def read_journals(root, budget=SNAPSHOT_BUDGET, attempts=None, pause=SNAPSHOT_PAUSE,
                  sleep=time.sleep, clock=time.monotonic, plan=None, since=None):
    """snapshot_round, again while a journal changed during the read; any other failure is
    raised at once. Rounds go on while fewer than SNAPSHOT_ATTEMPTS have run or `budget` seconds
    have not passed since the first began, and stop at `attempts` rounds when that is given; the
    last change is raised. The pause between rounds grows by `pause` a round, up to
    SNAPSHOT_PAUSE_MAX, and never runs past the budget. A journal unchanged since an earlier
    round is not read again, so a later round costs a listing and a stat of each journal, and
    only the few another plan rewrote meanwhile are read. Every round checks the whole set, so a
    snapshot is returned only when one round found every journal still the file it read and the
    inventory unchanged, except that with a `plan`, rounds from TOLERATE_FROM on take another
    plan's added or rewritten journals as they were read (snapshot_round). With `since`, only journals written from then on count."""
    held = {}
    deadline = clock() + budget
    attempt = 0
    while True:
        attempt += 1
        try:
            return snapshot_round(root, held, plan, plan is not None and attempt >= TOLERATE_FROM, since)
        except ChangedError:
            left = deadline - clock()
            if attempts is not None and attempt >= attempts:
                raise
            if attempt >= SNAPSHOT_ATTEMPTS and left <= 0:
                raise
            # The minimum rounds run even with the budget spent, but without a pause past it.
            sleep(max(0.0, min(pause * attempt, SNAPSHOT_PAUSE_MAX, left)))


def main(argv=None):
    global MAX_JOBS
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--max-journals", type=int, default=None, metavar="N",
                        help=f"read at most N journals (default {MAX_JOBS}, at most {MAX_JOURNALS_CEILING})")
    parser.add_argument("--settle-secs", type=float, default=SNAPSHOT_BUDGET, metavar="S",
                        help=f"read-journals: read again while journals move for up to S seconds "
                             f"(default {SNAPSHOT_BUDGET:g}, at most {SNAPSHOT_BUDGET_CEILING:g}; "
                             f"at least {SNAPSHOT_ATTEMPTS} rounds in any case)")
    parser.add_argument("--plan", default=None, metavar="NAME",
                        help="read-journals: the reading plan; other plans' moving journals are "
                             "taken as read once the first rounds have not settled")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("read-object")
    one.add_argument("--object", required=True)
    one.add_argument("--optional", action="store_true")
    many = sub.add_parser("read-journals")
    many.add_argument("--changed-within", type=int, default=None, metavar="SECS",
                      help="only journals written in the SECS seconds before this read, or during it")
    args = parser.parse_args(argv)
    if args.max_journals is not None and not 1 <= args.max_journals <= MAX_JOURNALS_CEILING:
        print(f"error: --max-journals is 1 to {MAX_JOURNALS_CEILING}", file=sys.stderr)
        return 1
    if not 0 <= args.settle_secs <= SNAPSHOT_BUDGET_CEILING:
        print(f"error: --settle-secs is 0 to {SNAPSHOT_BUDGET_CEILING:g}", file=sys.stderr)
        return 1
    if args.plan is not None and not PLAN.fullmatch(args.plan):
        print("error: --plan is a plan name: lower-case letters, digits and dashes", file=sys.stderr)
        return 1
    since = None
    if args.command == "read-journals" and args.changed_within is not None:
        if args.changed_within < 1:
            print("error: --changed-within is at least 1 second", file=sys.stderr)
            return 1
        since = time.time() - args.changed_within
    default = MAX_JOBS
    if args.max_journals is not None:
        MAX_JOBS = args.max_journals
    try:
        if not args.root.is_dir() or args.root.is_symlink():
            raise ReadError("hand-off root is not a directory")
        check_root(args.root)
        if args.command == "read-object":
            print(read_object(args.root, args.object, args.optional))
        else:
            print(read_journals(args.root, budget=args.settle_secs, plan=args.plan, since=since))
    except (ReadError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    finally:
        MAX_JOBS = default
    return 0

if __name__ == "__main__":
    sys.exit(main())
