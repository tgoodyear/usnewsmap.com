#!/usr/bin/env python3
"""Stage scans for the BOINC host's hand-off export by copying them on this machine.

push-boinc-scan.sh --to-onprem --onprem-stage <dir> runs this when the staging tree the BOINC
host reads (onprem-step.sh, USNM_BOINC_SCAN_STAGE) is also a directory here. Each line on stdin
is `<scan file><tab>keep/<batch>/<lccn>/<date>/<ed>/<seq>.<jp2|jpg>`. The scan and its `.json`
sidecar are copied to that name under --stage through a temporary name, as `--target scans
--step receive` writes them, so export finds the same files either way.

A line that ends in `<tab>in-place` is of a scan that the export can read where it is. It is
staged only if the stage has a file of that name, because the export takes the staged copy
first and that one may be older. The stage is looked at under the lock, so a copy that another
run was still writing when this one started counts too.

A last field `journaled=<digest>` (after `in-place`, if that is there) is of a scan whose page has a
job already; push-boinc-scan.sh describes the digest. The scan and sidecar are then checked as they
were copied, before either gets its name. If they are not the job's, both staged files stay as they
are, and `changed <name>` goes to stdout. `--match` only looks for such a scan: each line on stdin is
`<page><tab><digest><tab><scan file>`, and the first file of each page that is its job's is printed as
`<page><tab><scan file>`. In both cases a file over its size limit is never the job's.

The copy is copy_file_range(2): a file system that can share blocks between two files (ZFS with
block cloning, when the cache and the stage are in one pool) stages a scan without reading or
writing its data, and any other falls back to an ordinary copy. A staged file gets the time it
was staged, not the scan's, because the prune goes by that time.

Staged files older than 4 days are pruned by a run of its own, `--prune-only`, which
usnm-stage-scans-prune.timer starts every hour. It holds the lock for one batch directory at a
time, so a push waits for one directory at most. A push prunes only when no prune has finished a
walk that began in the last 6 hours: the walk reads the times of every staged file, and took 5
to 8 minutes of each controller round while a push did it hourly. The files and directories made
here are given the stage directory's owner, so the receive step on the BOINC host can still
prune them.

The receive step and this helper write and prune one tree from two machines, so both hold one
lock while they do: a POSIX lock (lockf) on `.stage-scans.lock` in the stage. An NFS server
applies a client's POSIX lock to its own processes and theirs to the client. It does not do
that for flock.

The BOINC host can write the stage too, and this helper may run as root, so nothing below the
stage is reached by a path: each directory is opened from its parent without following a
symbolic link, and files are made, renamed and deleted by name in an open directory. A
symbolic link put where a directory or a file goes is refused or replaced, never followed.
"""

import argparse
import concurrent.futures
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import sys
import time

# The names the receive step takes for a scan (boinc/scripts/onprem-step.sh).
NAME = re.compile(
    r"keep/[a-z]{2,10}_[A-Za-z0-9_]+/[A-Za-z0-9_-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{1,4}/[0-9]{1,5}\.(jp2|jpg)")
MARKS = re.compile(r"(in-place)?(?:(?:^|\t)journaled=([0-9a-f]{64}))?")
SCAN_CAP = 64 * 1024 * 1024
SIDECAR_CAP = 64 * 1024
WRITERS = 8
PRUNE_AFTER = 4 * 86400
# How old the last prune is before a push does one itself: the timer has stopped, or never ran.
PUSH_PRUNES_AFTER = 6 * 3600
# The longest the lock stays free between two directories of a --prune-only run, for a waiting push.
PRUNE_PAUSE = 0.05
PRUNE_TOPS = ("keep", "loc-alto", "line-boxes", "manifests")
LOCK = ".stage-scans.lock"
STAMP = ".stage-scans.pruned"
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# What copy_file_range answers when it cannot copy between these two files at all.
NO_RANGE_COPY = {errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM}


def copy_data(src, dst, size):
    """Copy `size` bytes from the start of src to dst; True when no data had to be read here."""
    done = 0
    try:
        while done < size:
            n = os.copy_file_range(src, dst, size - done)
            if n == 0:
                break
            done += n
    except OSError as err:
        if err.errno not in NO_RANGE_COPY or done:
            raise
    if done == size:
        return True
    if done:
        raise OSError(f"the copy stopped at {done} of {size} bytes")
    while True:
        block = os.read(src, 1024 * 1024)
        if not block:
            break
        view = memoryview(block)
        while view:
            view = view[os.write(dst, view):]
        done += len(block)
    if done != size:
        raise OSError(f"read {done} bytes of {size}")
    return False


def is_journaled(scan, sidecar, journaled):
    """Whether the open files are a scan and sidecar that say what the job's journal does, which
    `journaled` is the digest of. Reads no more than the limits, also of a file that is growing."""
    if os.fstat(scan.fileno()).st_size > SCAN_CAP:
        return False
    side = sidecar.read(SIDECAR_CAP + 1)
    if len(side) > SIDECAR_CAP:
        return False
    try:
        side = json.loads(side)
        fields = [side["loc_url"], side["iiif_base"], side["sha256"], side["bytes"], side.get("md5") or ""]
        if hashlib.sha256("".join(f"{field}\n" for field in fields).encode()).hexdigest() != journaled:
            return False
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False
    size, sha256 = 0, hashlib.sha256()
    while block := scan.read(1024 * 1024):
        size += len(block)
        if size > SCAN_CAP:
            return False
        sha256.update(block)
    return (sha256.hexdigest(), size) == (side["sha256"], side["bytes"])


def match(lines):
    """--match: the first scan of each page that its job was made from."""
    found = set()
    for line in lines:
        page, journaled, path = line.rstrip("\n").split("\t")
        if page in found:
            continue
        with open(path, "rb") as scan, open(path + ".json", "rb") as sidecar:
            if is_journaled(scan, sidecar, journaled):
                found.add(page)
                print(f"{page}\t{path}")


class Stage:
    def __init__(self, root):
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        owner = os.fstat(self.fd)
        self.owner = (owner.st_uid, owner.st_gid)
        self.chown = self.owner != (os.geteuid(), os.getegid())

    def open_dir(self, parts):
        """Open the directory `parts` below the stage, making what is missing with the stage's owner."""
        fd = os.dup(self.fd)
        try:
            for part in parts:
                try:
                    below = os.open(part, DIRECTORY, dir_fd=fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                        made = True
                    except FileExistsError:
                        made = False
                    below = os.open(part, DIRECTORY, dir_fd=fd)
                    if made:
                        os.fchmod(below, 0o755)
                        if self.chown:
                            os.fchown(below, *self.owner)
                os.close(fd)
                fd = below
        except BaseException:
            os.close(fd)
            raise
        return fd

    def open_file(self, name):
        """Open the lock or the stamp at the top of the stage, making it with the stage's owner."""
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=self.fd)
        except FileExistsError:
            fd = os.open(name, flags, dir_fd=self.fd)
        else:
            os.fchmod(fd, 0o644)
            if self.chown:
                os.fchown(fd, *self.owner)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(f"{name} in the stage is not a regular file")
        return fd

    def lock(self, wait_mins):
        """Take the lock the receive step also takes, giving up after `wait_mins`."""
        def late(_signum, _frame):
            sys.exit(f"error: the stage was still locked after {wait_mins} minutes")
        fd = self.open_file(LOCK)
        signal.signal(signal.SIGALRM, late)
        signal.alarm(wait_mins * 60)
        fcntl.lockf(fd, fcntl.LOCK_EX)
        signal.alarm(0)
        return fd

    def copy(self, source, where, tmp, cap):
        """Copy one file to the new file `tmp` in the open directory `where`; returns its size and
        whether it was shared."""
        src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(src)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"{source} is not a regular file")
            if info.st_size > cap:
                raise OSError(f"{source} is over its size limit")
            dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o644, dir_fd=where)
            try:
                shared = copy_data(src, dst, info.st_size)
                os.fchmod(dst, 0o644)
                if self.chown:
                    os.fchown(dst, *self.owner)
            finally:
                os.close(dst)
        finally:
            os.close(src)
        return info.st_size, shared

    def put(self, source, name, journaled):
        """Copy a scan and its sidecar to their names in the stage; returns their size and how many
        were shared. With a `journaled` digest that the copies don't have, neither gets its name,
        and it returns None."""
        directory, _, base = name.rpartition("/")
        where = self.open_dir(directory.split("/"))
        # Names of their own that nothing else has: each file is made new or not at all.
        own = f".tmp-{os.getpid()}-{secrets.token_hex(8)}"
        tmp, tmp_side = base + own, f"{base}.json{own}"
        left = [tmp, tmp_side]

        def read(copied):
            return open(os.open(copied, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=where), "rb")
        try:
            size, shared = self.copy(source, where, tmp, SCAN_CAP)
            side_size, side_shared = self.copy(source + ".json", where, tmp_side, SIDECAR_CAP)
            if journaled:
                with read(tmp) as scan, read(tmp_side) as sidecar:
                    if not is_journaled(scan, sidecar, journaled):
                        return None
            # A rename replaces what has the name, a symbolic link included.
            for final in (base, base + ".json"):
                os.replace(left[0], final, src_dir_fd=where, dst_dir_fd=where)
                del left[0]
            return size + side_size, shared + side_shared
        finally:
            for made in left:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(made, dir_fd=where)
            os.close(where)

    def has(self, name):
        """Whether the stage has anything of this name. Makes no directory and follows no link: a
        name behind a link, or below something that is no directory, is not in the stage."""
        *parents, base = name.split("/")
        fd = os.dup(self.fd)
        try:
            for part in parents:
                below = os.open(part, DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = below
            os.stat(base, dir_fd=fd, follow_symlinks=False)
            return True
        except OSError as err:
            if err.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        finally:
            os.close(fd)

    def prune_due(self, now):
        """Whether the last whole prune is old enough for a push to do one."""
        try:
            return not 0 <= now - os.stat(STAMP, dir_fd=self.fd, follow_symlinks=False).st_mtime < PUSH_PRUNES_AFTER
        except FileNotFoundError:
            return True

    @staticmethod
    def prune_file(name, here, cutoff, unread):
        """Delete one old file; returns how many. A failure is noted, so the files after it still go."""
        try:
            if os.stat(name, dir_fd=here, follow_symlinks=False).st_mtime < cutoff:
                os.unlink(name, dir_fd=here)
                return 1
        except FileNotFoundError:
            pass
        except OSError as err:
            unread.append(err)
        return 0

    def prune_below(self, name, base, cutoff, unread):
        """Delete the old files and the empty directories in directory `name` of the open directory
        `base`, and `name` itself once it is empty; returns how many files."""
        pruned = 0
        try:
            top = os.open(name, DIRECTORY, dir_fd=base)
        except FileNotFoundError:
            return 0
        except OSError as err:
            unread.append(err)
            return 0
        try:
            # fwalk hands over each directory open, and does not go into a symbolic link.
            for _root, dirs, files, here in os.fwalk(
                    ".", topdown=False, onerror=unread.append, follow_symlinks=False, dir_fd=top):
                for file in files:
                    pruned += self.prune_file(file, here, cutoff, unread)
                # The directories below this one were walked first: the empty ones go.
                for below in dirs:
                    try:
                        os.rmdir(below, dir_fd=here)
                    except OSError:
                        pass
        finally:
            os.close(top)
        try:
            os.rmdir(name, dir_fd=base)
        except OSError:
            pass
        return pruned

    def prune_units(self, base, depth, cutoff, locked, unread):
        """Prune what is in the open directory `base`, `depth` levels above the directories that
        get the lock each. A directory that fails is noted, and the others are still pruned."""
        try:
            with os.scandir(base) as entries:
                found = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
        except OSError as err:
            unread.append(err)
            return 0
        pruned = 0
        for name, is_dir in found:
            if is_dir and depth:
                try:
                    below = os.open(name, DIRECTORY, dir_fd=base)
                except FileNotFoundError:
                    continue
                except OSError as err:
                    unread.append(err)
                    continue
                try:
                    pruned += self.prune_units(below, depth - 1, cutoff, locked, unread)
                finally:
                    os.close(below)
            # Not getting the lock ends the run: only the prune's own errors are noted.
            with locked():
                try:
                    if not is_dir:
                        pruned += self.prune_file(name, base, cutoff, unread)
                    elif not depth:
                        pruned += self.prune_below(name, base, cutoff, unread)
                    else:
                        try:
                            os.rmdir(name, dir_fd=base)
                        except OSError:
                            pass  # not empty
                except OSError as err:
                    unread.append(err)
        return pruned

    def prune(self, now, locked=contextlib.nullcontext):
        """Delete staged files older than 4 days; returns how many, and whether all of the stage
        was pruned. `locked` is entered once for each batch (under keep/) and each page (under
        line-boxes/ghn/)."""
        cutoff = now - PRUNE_AFTER
        pruned = 0
        unread = []
        for top in PRUNE_TOPS:
            try:
                base = os.open(top, DIRECTORY, dir_fd=self.fd)
            except FileNotFoundError:
                continue
            except OSError as err:
                unread.append(err)
                continue
            try:
                pruned += self.prune_units(base, 1 if top == "line-boxes" else 0, cutoff, locked, unread)
            finally:
                os.close(base)
        # Stamped only when the walk read every directory, so one that left some out is tried
        # again by the next run. The scans are staged either way.
        if unread:
            first = unread[0]
            print(f"warning: the prune failed at {len(unread)} places, the first "
                  f"{first.filename}: {first.strerror}; the next run prunes again", file=sys.stderr)
        else:
            stamp = self.open_file(STAMP)
            try:
                os.utime(stamp, (now, now))
            finally:
                os.close(stamp)
        return pruned, not unread


def read_pairs(lines):
    pairs = []
    seen = set()
    for line in lines:
        line = line.rstrip("\n")
        if not line:
            continue
        source, tab, name = line.partition("\t")
        name, _, rest = name.partition("\t")
        marks = MARKS.fullmatch(rest)
        if not marks:
            sys.exit(f"error: {line!r} ends in something other than `in-place` and `journaled=<sha256>`")
        if not tab or not os.path.isabs(source) or not NAME.fullmatch(name):
            sys.exit(f"error: {line!r} is not `<scan file><tab>keep/<batch>/<lccn>/<date>/<ed>/<seq>.<jp2|jpg>`")
        if name in seen:
            sys.exit(f"error: {name} is listed twice")
        seen.add(name)
        pairs.append((source, name, bool(marks[1]), marks[2]))
    return pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--stage", help="the staging tree the BOINC host's export reads")
    what.add_argument("--match", action="store_true", help="stage nothing: print each page's scan that its job has")
    parser.add_argument("--no-prune", action="store_true", help="leave the prune to another run")
    parser.add_argument("--prune-only", action="store_true",
                        help="stage nothing (stdin is not read): prune, taking the lock for one directory at a time")
    parser.add_argument("--wait-mins", type=int, default=30,
                        help="how long to wait for the stage's lock (default 30)")
    args = parser.parse_args()
    if args.match:
        match(sys.stdin)
        return
    root = args.stage.rstrip("/")
    if not os.path.isabs(root) or not os.path.isdir(root):
        sys.exit(f"error: --stage {args.stage} is not a directory here")
    if not 1 <= args.wait_mins <= 1440:
        sys.exit("error: --wait-mins is 1 to 1440")
    if args.prune_only:
        if args.no_prune:
            sys.exit("error: --prune-only and --no-prune exclude each other")
        stage = Stage(root)

        @contextlib.contextmanager
        def locked():
            # Closing the file gives the lock back.
            held = stage.lock(args.wait_mins)
            start = time.monotonic()
            try:
                yield
            finally:
                os.close(held)
            # As long as the lock was held, within bounds: there can be many small directories.
            time.sleep(min(max(time.monotonic() - start, 0.002), PRUNE_PAUSE))

        pruned, whole = stage.prune(time.time(), locked)
        print(f"pruned {pruned}", file=sys.stderr)
        if not whole:
            sys.exit(1)
        return
    pairs = read_pairs(sys.stdin)
    stage = Stage(root)
    if not pairs and (args.no_prune or not stage.prune_due(time.time())):
        return
    # One writer or prune at a time, here or on the BOINC host: a prune removes old files and
    # empty directories, and a run fills them. Held until this process ends.
    stage.lock(args.wait_mins)
    jobs = []
    for source, name, in_place, journaled in pairs:
        if in_place and not any(stage.has(n) for n in (name, name + ".json")):
            continue
        jobs.append((source, name, journaled))
    if not jobs and (args.no_prune or not stage.prune_due(time.time())):
        return
    total = shared = staged = 0
    failed = []
    with concurrent.futures.ThreadPoolExecutor(WRITERS) as pool:
        futures = {pool.submit(stage.put, *job): job for job in jobs}
        for future in concurrent.futures.as_completed(futures):
            try:
                done = future.result()
            except OSError as err:
                failed.append(f"{futures[future][1]}: {err}")
                continue
            if done is None:
                print(f"changed {futures[future][1]}")
                continue
            staged += 2
            total += done[0]
            shared += done[1]
    if failed:
        sys.exit(f"error: {len(failed)} of {len(jobs)} scans were not staged, the first {sorted(failed)[0]}")
    now = time.time()
    pruned = stage.prune(now)[0] if not args.no_prune and stage.prune_due(now) else 0
    print(f"staged {staged} files ({total} bytes, {shared} by copy_file_range), pruned {pruned}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
