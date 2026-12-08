#!/usr/bin/env python3
"""Stage scans for the BOINC host's hand-off export by copying them on this machine.

push-boinc-scan.sh --to-onprem --onprem-stage <dir> runs this when the staging tree the BOINC
host reads (onprem-step.sh, USNM_BOINC_SCAN_STAGE) is also a directory here. Each line on stdin
is `<scan file><tab>keep/<batch>/<lccn>/<date>/<ed>/<seq>.<jp2|jpg>`. The scan and its `.json`
sidecar are copied to that name under --stage through a temporary name, as `--target scans
--step receive` writes them, so export finds the same files either way.

The copy is copy_file_range(2): a file system that can share blocks between two files (ZFS with
block cloning, when the cache and the stage are in one pool) stages a scan without reading or
writing its data, and any other falls back to an ordinary copy. A staged file gets the time it
was staged, not the scan's, because the prune goes by that time.

Staged files older than 4 days are pruned at most once an hour, as the receive step does. The
files and directories made here are given the stage directory's owner, so the receive step on
the BOINC host can still prune them.
"""

import argparse
import concurrent.futures
import errno
import fcntl
import os
import re
import stat
import sys
import time

# The names the receive step takes for a scan (boinc/scripts/onprem-step.sh).
NAME = re.compile(
    r"keep/[a-z]{2,10}_[A-Za-z0-9_]+/[A-Za-z0-9_-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{1,4}/[0-9]{1,5}\.(jp2|jpg)")
SCAN_CAP = 64 * 1024 * 1024
SIDECAR_CAP = 64 * 1024
WRITERS = 8
PRUNE_AFTER = 4 * 86400
PRUNE_TOPS = ("keep", "loc-alto", "line-boxes", "manifests")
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


class Stage:
    def __init__(self, root):
        self.root = root
        owner = os.stat(root)
        self.owner = (owner.st_uid, owner.st_gid)
        self.chown = self.owner != (os.geteuid(), os.getegid())

    def own(self, target):
        if self.chown:
            os.chown(target, *self.owner)

    def make_dirs(self, directory):
        """Make the missing directories down to `directory`, each with the stage's owner."""
        missing = []
        while not os.path.isdir(directory):
            missing.append(directory)
            directory = os.path.dirname(directory)
        for path in reversed(missing):
            try:
                os.mkdir(path, 0o755)
            except FileExistsError:
                continue
            os.chmod(path, 0o755)
            self.own(path)

    def put(self, source, name, cap):
        """Copy one file to its name in the stage; returns its size and whether it was shared."""
        dest = os.path.join(self.root, name)
        tmp = f"{dest}.tmp-{os.getpid()}"
        src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(src)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"{source} is not a regular file")
            if info.st_size > cap:
                raise OSError(f"{source} is over its size limit")
            # The receive step on the BOINC host removes a directory its prune finds empty, so
            # one made here can be gone before the file is in it: make it again.
            for attempt in range(3):
                self.make_dirs(os.path.dirname(dest))
                try:
                    dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
                    break
                except FileNotFoundError:
                    if attempt == 2:
                        raise
            try:
                try:
                    shared = copy_data(src, dst, info.st_size)
                    os.fchmod(dst, 0o644)
                    if self.chown:
                        os.fchown(dst, *self.owner)
                finally:
                    os.close(dst)
                os.replace(tmp, dest)
            except BaseException:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                raise
        finally:
            os.close(src)
        return info.st_size, shared

    def prune(self, stamp, now):
        """Delete staged files older than 4 days, at most once an hour; returns how many."""
        try:
            if 0 <= now - os.stat(stamp).st_mtime < 3600:
                return 0
        except FileNotFoundError:
            pass
        cutoff = now - PRUNE_AFTER
        pruned = 0
        unread = []
        for top in PRUNE_TOPS:
            base = os.path.join(self.root, top)
            if not os.path.isdir(base):
                continue
            for root, _dirs, files in os.walk(base, topdown=False, onerror=unread.append):
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        if os.lstat(path).st_mtime < cutoff:
                            os.unlink(path)
                            pruned += 1
                    except FileNotFoundError:
                        pass
                if root != base:
                    try:
                        os.rmdir(root)
                    except OSError:
                        pass
        # Stamped only when the walk read every directory, so one that left some out is tried
        # again by the next run. The scans are staged either way.
        if unread:
            first = unread[0]
            print(f"warning: the prune could not read {len(unread)} directories, the first "
                  f"{first.filename}: {first.strerror}; the next run prunes again", file=sys.stderr)
        else:
            with open(stamp, "w"):
                pass
            os.utime(stamp, (now, now))
        return pruned


def read_pairs(lines):
    pairs = []
    seen = set()
    for line in lines:
        line = line.rstrip("\n")
        if not line:
            continue
        source, tab, name = line.partition("\t")
        if not tab or not os.path.isabs(source) or not NAME.fullmatch(name):
            sys.exit(f"error: {line!r} is not `<scan file><tab>keep/<batch>/<lccn>/<date>/<ed>/<seq>.<jp2|jpg>`")
        if name in seen:
            sys.exit(f"error: {name} is listed twice")
        seen.add(name)
        pairs.append((source, name))
    return pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--stage", required=True, help="the staging tree the BOINC host's export reads")
    parser.add_argument("--no-prune", action="store_true", help="leave the hourly prune to another run")
    args = parser.parse_args()
    root = args.stage.rstrip("/")
    if not os.path.isabs(root) or not os.path.isdir(root):
        sys.exit(f"error: --stage {args.stage} is not a directory here")
    pairs = read_pairs(sys.stdin)
    stage = Stage(root)
    # One run at a time: the prune removes empty directories, and a run fills them.
    lock = os.open(os.path.join(root, ".stage-scans.lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    fcntl.flock(lock, fcntl.LOCK_EX)
    jobs = []
    for source, name in pairs:
        jobs.append((source, name, SCAN_CAP))
        jobs.append((source + ".json", name + ".json", SIDECAR_CAP))
    total = shared = 0
    failed = []
    with concurrent.futures.ThreadPoolExecutor(WRITERS) as pool:
        futures = {pool.submit(stage.put, *job): job for job in jobs}
        for future in concurrent.futures.as_completed(futures):
            try:
                size, was_shared = future.result()
            except OSError as err:
                failed.append(f"{futures[future][1]}: {err}")
                continue
            total += size
            shared += was_shared
    if failed:
        sys.exit(f"error: {len(failed)} of {len(jobs)} files were not staged, the first {sorted(failed)[0]}")
    pruned = 0 if args.no_prune else stage.prune(os.path.join(root, ".stage-scans.pruned"), time.time())
    print(f"staged {len(jobs)} files ({total} bytes, {shared} by copy_file_range), pruned {pruned}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
