#!/usr/bin/env python3
"""Lists the scans whose copy is confirmed on the storage host, for the hand-off retention step.

The BOINC server container never reads /tank/ocr, and the scan server's allow list does not
include it, so it cannot ask whether a scan it holds a second copy of still has its original.
This runs on the storage host, which sees /tank/ocr/scans (keep/ and buffer/) and
/cold/ocr-scans (where scan-cold-mover moves buffer batches, leaving symlinks), and writes the
sha256 of every scan it can confirm to a file the BOINC host can read. handoff_retention.py
prune-bundles frees a bundle's held `pages` only when each scan in it is in that file (rule of
8 November 2026: no scan is ever deleted; derived copies go once unused).

  scan_confirm.py publish --index FILE --root DIR [--root DIR ...] --out FILE [--state FILE]
      [--full-hours H] [--missing-hours H] [--max-drop-percent P] [--full] [--workers N]

A fetch-index row (index-full.jsonl: doc_id, batch, bytes, sha256, format) is confirmed when,
under some --root, keep/ or buffer/ holds <batch>/<lccn>/<date>/<ed>/<seq>.<jp2|jpg> (a
symlinked batch directory is followed) whose size is the row's bytes and whose `.json` sidecar
names the row's sha256. The scan is not read: its sidecar is the fetcher's record of its
digest. A scan the index lists that is not found (a buffer scan deleted before 8 November) is
left out, and the run reports how many.

With --state a run looks only at the rows it has to. The state file remembers which rows (all
five fields) were confirmed and which were missing. Every run looks up each batch's directory
under every root (a few stats a batch, none a scan). A row is checked on disk when:
  - it is not in the state, or the last look at it failed with an error;
  - its batch's directory went, came, was replaced (scan-cold-mover's symlink) or had an entry
    added or removed since the last run, under any root: the whole batch is checked again;
  - a row was added to the index for the same scan since the last run (a re-fetch, which may
    have replaced the file an older row describes);
  - it was missing and --missing-hours (default 24) have passed since the missing rows were
    last checked;
  - the pass is full: --full-hours (default 168) have passed since the last full pass began, or
    --full is given, or the state is missing, unreadable, of another version or made with
    other roots, or the part of the index read last time is not as it was. Without --state every
    pass is full.
The list is always made from the rows in the index now, so a row that left it leaves the list.

How old the evidence can be. Every sha256 on the list was checked at or after the header's
`last_full`. A single scan that goes while its batch's directory stays as it was is noticed only
by the next full pass: at most --full-hours, one timer interval and that pass later. A batch
directory that goes is noticed by the next run. When a full pass is due and cannot finish,
nothing is published, so the list's age stops the retention step after its own limit (24 hours):
with the unit's settings no entry it accepts is older than 8 days and 3 hours. The list's time says
when it was written, not when each scan was looked at. It is only the retention step's first test:
that step reads and hashes the kept copy itself before it frees anything.
A missing scan that appears is found by the next run if its batch's directory changes or the
index gains a row for it, and otherwise within --missing-hours, one timer interval and a run.

A run stops, and leaves the old list and the old state as they are, when a root holds no batch
directory in keep/ or buffer/ (not mounted, or empty) before or after the pass, when a root was
replaced during the pass, when more than --max-drop-percent (default 5) of the batches a root
held at the last run are gone from it, or when more than that share of the old list's entries
would not be on the new one, whatever was added (the state's rows are compared when the old
list cannot be read). When such a loss is real, run once with --max-drop-percent 100. A run
also stops when another one is working on the same --out: it holds a lock on that directory.

--out is written through a temporary name and renamed: a first line `# {json}` (version,
generated time, `last_full`, the index's size and row count, confirmed and missing counts, what
the pass checked), then the confirmed sha256 values, sorted, one per line. --state is written
the same way, before the list: a list never leaves out a scan that the state still confirms. It
reads only and writes only --out and --state.
"""
import argparse
import errno
import fcntl
import hashlib
import itertools
import json
import math
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

VERSION = 1
# Raise this when the meaning of the state, or of a confirmed row, changes: the next run is full.
STATE_VERSION = 1
STATE_MAGIC = "usnm-scan-confirm-state"
KEY_BYTES = 16
CHUNK = 4096  # rows checked at a time, so that the index is never held in memory
SHA256 = re.compile(r"[0-9a-f]{64}")
DOC_ID = re.compile(r"(?P<lccn>[A-Za-z0-9]+)_(?P<date>\d{4}-\d{2}-\d{2})_ed-(?P<ed>\d+)_seq-(?P<seq>\d+)")
SAFE = re.compile(r"[A-Za-z0-9_-]+")
SETS = ("keep", "buffer")
FIELDS = ("doc_id", "batch", "format", "sha256", "bytes")
ABSENT = (errno.ENOENT, errno.ENOTDIR)


def candidates(row, roots):
    """The paths the row's scan can be at: each root, each set, the row's format first."""
    m = DOC_ID.fullmatch(str(row.get("doc_id")))
    batch = row.get("batch")
    if not m or not isinstance(batch, str) or not SAFE.fullmatch(batch):
        return
    exts = ("jp2", "jpg") if row.get("format") == "jp2" else ("jpg", "jp2")
    for root in roots:
        for set_ in SETS:
            for ext in exts:
                yield os.path.join(root, set_, batch, m["lccn"], m["date"], m["ed"], f"{m['seq']}.{ext}")


def confirmed(row, roots):
    """True when a copy of the row's scan is under a root, with its size and recorded digest.
    False when there is none, None when there is none but a look at one failed, or its sidecar
    did not parse: that is not remembered as an answer."""
    sha, size = row.get("sha256"), row.get("bytes")
    if not isinstance(sha, str) or not SHA256.fullmatch(sha) or not isinstance(size, int):
        return False
    answer = False
    for path in candidates(row, roots):
        try:
            if os.stat(path).st_size != size:
                continue
            with open(path + ".json", "rb") as f:
                sidecar = json.load(f)
        except OSError as e:
            if e.errno not in ABSENT:
                answer = None
            continue
        except ValueError:
            answer = None
            continue
        if isinstance(sidecar, dict) and sidecar.get("sha256") == sha:
            return True
    return answer


def row_key(row):
    """The row's identity in the state: a digest of all the fields the check reads."""
    fields = json.dumps([row.get(k) for k in FIELDS])
    return hashlib.blake2b(fields.encode(), digest_size=KEY_BYTES).digest()


def scan_name(row):
    return str(row.get("batch")), str(row.get("doc_id"))


def index_rows(f, start, end, digest=None):
    """(offset after the line, row) for each whole line from start to end, adding the lines to
    `digest`. The fetcher may be mid-append: a last line without its newline is not a row yet,
    and is read next time."""
    f.seek(start)
    offset = start
    for line in f:
        offset += len(line)
        if offset > end or not line.endswith(b"\n"):
            return
        if digest:
            digest.update(line)
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        yield offset, row if isinstance(row, dict) else None


def root_ids(roots):
    """Each root's identity. Stops the run if one holds no batch: a root that is not mounted
    leaves an empty mount point, and every scan under it would look gone."""
    ids = []
    for r in roots:
        found = False
        for set_ in SETS:
            try:
                with os.scandir(os.path.join(r, set_)) as entries:
                    found = found or any(SAFE.fullmatch(e.name) and e.is_dir() for e in entries)
            except OSError as e:
                if e.errno not in ABSENT:
                    sys.exit(f"error: {r}/{set_} cannot be read ({e}); nothing written")
        if not found:
            sys.exit(f"error: {r} holds no batch in keep/ or buffer/ (not mounted?); nothing written")
        st = os.stat(r)
        ids.append((st.st_dev, st.st_ino))
    return ids


def batch_places(batch, roots):
    """What is at the batch's directory in each root and set: None, or [the real path, inode,
    modification time]. The device is left out: a remount changes it. None in all when a look
    failed, which is never equal to a remembered value."""
    places = []
    for root in roots:
        for set_ in SETS:
            path = os.path.join(root, set_, batch)
            try:
                st = os.stat(path)
                places.append([os.path.realpath(path), st.st_ino, st.st_mtime_ns])
            except OSError as e:
                if e.errno not in ABSENT:
                    return None
                places.append(None)
    return places


def in_root(places, number):
    """Whether batch_places found the batch in the root of that number."""
    return any(places[number * len(SETS):(number + 1) * len(SETS)])


def write_atomic(path, mode, chunks):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".scan-confirmed-")
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in chunks:
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_state(path, meta, found, missing):
    """A line with the version and the digest of the rest, a line of JSON, then the keys."""
    line = json.dumps(dict(meta, keys=[len(found), len(missing)]), sort_keys=True).encode() + b"\n"
    digest = hashlib.sha256(line)
    digest.update(found)
    digest.update(missing)
    first = f"{STATE_MAGIC} {STATE_VERSION} {digest.hexdigest()}\n".encode()
    write_atomic(path, 0o600, (first, line, found, missing))


def load_state(path, roots):
    """(the state, None), or (None, why it can't be used)."""
    if not path:
        return None, "no --state"
    try:
        with open(path, "rb") as f:
            first = f.readline(200).decode("ascii", "replace").split()
            rest = f.read()
    except FileNotFoundError:
        return None, "no state yet"
    except OSError as e:
        return None, f"state unreadable ({e.strerror})"
    if len(first) != 3 or first[0] != STATE_MAGIC:
        return None, "state is not a state file"
    if first[1] != str(STATE_VERSION):
        return None, "state of another version"
    if hashlib.sha256(rest).hexdigest() != first[2]:
        return None, "state is damaged"
    # The digest matches, so this is what save_state wrote.
    line, _, keys = rest.partition(b"\n")
    state = json.loads(line)
    if state["roots"] != roots:
        return None, "state made with other roots"
    state["found"], state["missing"] = keys[:state["keys"][0]], keys[state["keys"][0]:]
    return state, None


def key_set(keys):
    return {keys[i:i + KEY_BYTES] for i in range(0, len(keys), KEY_BYTES)}


def prefix_digest(f, end):
    """The digest of the file's first `end` bytes, as index_rows adds them up."""
    digest = hashlib.sha256()
    f.seek(0)
    while end > 0 and (block := f.read(min(end, 1 << 20))):
        digest.update(block)
        end -= len(block)
    return digest


def why_full(a, state, now, index, size):
    """Why the pass has to look at every row, or None. Then state["digest"] is that of the part of
    the index read last time, for the rows after it to be added to."""
    if a.full:
        return "--full"
    # A last pass in the future (the clock was set back) says nothing about its age.
    if not 0 <= now - state["last_full"] < a.full_hours * 3600:
        return "due"
    if size < state["index_end"]:
        return "the index is shorter"
    state["digest"] = prefix_digest(index, state["index_end"])
    if state["digest"].hexdigest() != state["index_sha256"]:
        return "the index was rewritten"
    return None


def lost_from(path, shas):
    """(entries of the list to be replaced, how many of them are not in shas), or None when
    there is no list to read."""
    try:
        with open(path) as f:
            before = int(json.loads(f.readline()[2:])["confirmed"])
            return before, before - sum(bytes.fromhex(line.strip()) in shas for line in f)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def publish(a):
    now = time.time()
    # One run at a time, the timer's or one by hand: an older run must not put its answers over
    # a newer one's. The lock goes with the process.
    lock = os.open(os.path.dirname(os.path.abspath(a.out)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        roots = [os.path.realpath(r) for r in a.root]
        ids = root_ids(roots)
        # Opened once: an index put in its place meanwhile is the next run's.
        with open(a.index, "rb") as index:
            return publish_locked(a, now, roots, ids, index)
    except BlockingIOError:
        sys.exit("error: another run is working on this list; nothing written")
    finally:
        os.close(lock)


def publish_locked(a, now, roots, ids, index):
    size = os.fstat(index.fileno()).st_size
    state, reason = load_state(a.state, roots)
    if state:
        reason = why_full(a, state, now, index, size)
    full = reason is not None
    was = state["batches"] if state else {}

    # Before any row: which of the remembered batches changed. Taken before the rows are
    # checked, so that a change made meanwhile is seen by the next run.
    batches = {}
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        batches.update(zip(was, pool.map(lambda b: batch_places(b, roots), was, chunksize=64)))
    vanished = set()
    for n, root in enumerate(roots):
        held = [b for b in was if in_root(was[b], n)]
        gone = [b for b in held if batches[b] is not None and not in_root(batches[b], n)]
        vanished.update(gone)
        if len(gone) * 100 > len(held) * a.max_drop_percent:
            sys.exit(f"error: {len(gone)} of {len(held)} batches are gone from {root}; nothing written")
    if vanished:
        print(f"batches gone from a root since the last run: {len(vanished)}, "
              f"such as {', '.join(sorted(vanished)[:5])}", file=sys.stderr)

    known, absent, fresh = set(), set(), set()
    retry = True
    if not full:
        known = key_set(state["found"])
        retry = not 0 <= now - state["last_missing"] < a.missing_hours * 3600
        absent = set() if retry else key_set(state["missing"])
        fresh = {scan_name(row) for _, row in index_rows(index, state["index_end"], size, state["digest"])
                 if row}

    found_keys, missing_keys = bytearray(), bytearray()
    shas, missing, seen = set(), set(), {}
    counts = {"rows": 0, "checked": 0, "unreadable": 0}

    def settle(row, key, ok):
        sha = row.get("sha256")
        if ok:
            found_keys.extend(key)
            shas.add(bytes.fromhex(sha))  # half the memory, and it sorts as the text does
        else:
            if ok is None:
                counts["unreadable"] += 1  # not remembered: the next run looks again
            else:
                missing_keys.extend(key)
            valid = isinstance(sha, str) and SHA256.fullmatch(sha)
            missing.add(bytes.fromhex(sha) if valid else str(sha))

    def unchanged(row):
        """Whether the row's batch is as it was at the last run."""
        batch = row.get("batch")
        if not isinstance(batch, str) or not SAFE.fullmatch(batch):
            return True  # no path is made from it, so nothing on disk can change the answer
        if batch not in seen:
            seen[batch] = batches[batch] if batch in batches else batch_places(batch, roots)
        return seen[batch] is not None and seen[batch] == was.get(batch)

    end, digest = 0, hashlib.sha256()
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        pending = []

        def check():
            counts["checked"] += len(pending)
            answers = pool.map(lambda p: confirmed(p[0], roots), pending, chunksize=64)
            for (row, key), ok in zip(pending, answers):
                settle(row, key, ok)
            pending.clear()

        for end, row in index_rows(index, 0, size, digest):
            if row is None:
                continue
            counts["rows"] += 1
            row = {k: row.get(k) for k in FIELDS}
            key = row_key(row)
            same = unchanged(row) and not full and scan_name(row) not in fresh
            if same and key in known:
                settle(row, key, True)
            elif same and key in absent:
                settle(row, key, False)
            else:
                pending.append((row, key))
                if len(pending) >= CHUNK:
                    check()
        check()

    if root_ids(roots) != ids:
        sys.exit("error: a root was replaced during the pass; nothing written")
    # `fresh` came from an earlier read: the rows used are the ones it was made from.
    if not full and digest.hexdigest() != state["digest"].hexdigest():
        sys.exit("error: the index was rewritten during the pass; nothing written")
    before, lost = lost_from(a.out, shas) or (0, 0)
    if not before and state:
        held = key_set(state["found"])
        before, lost = len(held), len(held - key_set(bytes(found_keys)))
    if lost * 100 > before * a.max_drop_percent:
        sys.exit(f"error: the list would lose {lost} of its {before} scans; nothing written")
    # A digest the index lists twice (a re-fetch) counts once, and once any copy is confirmed
    # it is confirmed.
    missing -= shas
    last_full = now if full else state["last_full"]
    last_missing = now if retry else state["last_missing"]
    header = dict(counts, v=VERSION, generated=utc(time.time()), index_bytes=size, confirmed=len(shas),
                  missing=len(missing), full=full, last_full=utc(last_full),
                  last_missing_check=utc(last_missing), batches=len(seen),
                  batches_vanished=len(vanished),
                  batches_changed=sum(seen[b] is None or seen[b] != was[b] for b in seen if b in was))
    # Before the list: were it after, a state that could not be written would still confirm a
    # scan this list leaves out, and the next run would list it again unchecked.
    if a.state:
        # A batch whose look failed keeps its last known places, so that its loss still counts.
        # Its rows were checked by this run.
        places = {b: was.get(b) if p is None else p for b, p in seen.items()}
        save_state(a.state, {"roots": roots, "last_full": last_full, "last_missing": last_missing,
                             "index_end": end, "index_sha256": digest.hexdigest(), "confirmed": len(shas),
                             "batches": {b: p for b, p in places.items() if p is not None}},
                   found_keys, missing_keys)
    first = "# " + json.dumps(header, sort_keys=True) + "\n"
    lines = itertools.chain([first], (sha.hex() + "\n" for sha in sorted(shas)))
    write_atomic(a.out, 0o644, map(str.encode, lines))
    print(json.dumps(dict(header, step="scan-confirm", full_reason=reason), sort_keys=True))
    return 0


def hours(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("a number of hours above 0")
    return value


def percent(text):
    value = float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("a number from 0 to 100")
    return value


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--index", required=True, help="the fetcher's index-full.jsonl")
    p.add_argument("--root", action="append", required=True,
                   help="a directory holding keep/ and buffer/ (repeat for each)")
    p.add_argument("--out", required=True)
    p.add_argument("--state", help="what earlier runs found; without it every pass is full")
    p.add_argument("--full-hours", type=hours, default=168.0,
                   help="look at every row again this long after the last full pass began")
    p.add_argument("--missing-hours", type=hours, default=24.0,
                   help="look for the missing scans again this long after the last time")
    p.add_argument("--max-drop-percent", type=percent, default=5.0,
                   help="write nothing when more than this share of a root's batches or of the list is gone")
    p.add_argument("--full", action="store_true", help="make this pass a full one")
    p.add_argument("--workers", type=int, default=16)
    a = ap.parse_args(argv)
    return publish(a)


if __name__ == "__main__":
    sys.exit(main())
