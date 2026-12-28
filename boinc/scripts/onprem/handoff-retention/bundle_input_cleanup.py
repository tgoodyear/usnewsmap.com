#!/usr/bin/env python3
"""Finds finished OCR bundle inputs (`<id>_pages`) in BOINC's download/ and, when told to with a
reviewed plan, deletes them.

A bundle workunit (`usnm_ocrb_<id>`) reads two download files: `<id>_ocr_bundle_json`, its
manifest, and `<id>_pages`, a copy of 2 to 32 kept scans end to end. file_deleter runs with
--preserve_wu_files, so nothing removes them, and that flag stays: this step deletes only
`<id>_pages`, and only when all of the conditions below hold. It never touches the manifest, a
single scan's `<id>_page`, any other app's input, or an original.

  bundle_input_cleanup.py --download DIR --root DIR --dispatch-jobs DIR --archive DIR
      [--archive DIR ...] --kept-root DIR [--kept-root DIR ...]
      --mysql-defaults-file FILE --database NAME
      [--download-pool NAME] [--kept-pool DIR=NAME ...]
      [--plan-out FILE] [--cursor FILE | --sample N [--seed S]] [--no-hash]
      [--max-examined N] [--max-checks N] [--max-read-mib-per-sec R] ...

  the same paths, and --apply --plan FILE --plan-sha256 HEX --journal FILE

Without --apply it changes nothing outside --plan-out and --cursor. It prints one JSON line of
totals: the bundles and bytes that every condition allows, and what was kept, by reason.

A file is eligible when all of these hold:
  1. its name is 64 hex digits and `_pages`, it is a regular file with one link in the directory
     dir_hier_path gives the name, at least --min-age-days old, and its manifest beside it in
     the hierarchy names this bundle (the id is recomputed from the member job ids) and lays its
     scans end to end over the whole file;
  2. there is exactly one workunit of that name and it is finished: assimilated, input deletion
     marked done, a canonical result or an error mask, no transition scheduled, and every result
     over (server_state 5) with its report deadline past. The last result came in, or its
     deadline passed with nothing sent back, at least --min-finished-days ago. The row comes from the database or,
     when the archive step has deleted it, from that step's own export (batches/NNNN/db/: a
     recorded chunk that names the row as deleted, whose files still have their recorded
     digests). A bundle with a row in neither place is kept: db_purge may have taken it;
  3. no other workunit's xml_doc names the file;
  4. every member page is settled: its dispatch record (live, or in an archive batch) is
     `published` or `failed` and not held, and no live bridge journal has it before
     `submitted`. A page that was put back and is on its way through another workunit
     keeps the bundle until it settles;
  5. for every scan, read now: its slice of the file hashes to the manifest's sha256, and so
     does a file of the same size in the kept store that is on another storage pool. A recorded
     digest is not proof and none is accepted, scan_confirm.py's list included: that list says
     a kept file has the indexed size and a sidecar naming the digest, and "the scan is not read".

Pools: a ZFS mount's pool is read from /proc/self/mountinfo by the device of the file that was
hashed. Any other mount (NFS, say) must be named: --download-pool NAME, --kept-pool DIR=NAME.
A kept copy whose pool is not known, or is the bundle file's, does not count.

Scope: --max-examined bundles are looked at and --max-checks of them read in one run. With
--cursor FILE the next run goes on past the last one, in directory and name order, and the
file is removed when the tree has been gone through. --sample N takes N bundles spread over the
directories instead. --no-hash stops before condition 5: a census that reads no scan and can
write no plan. Reads are slowed to --max-read-mib-per-sec, both copies counted.

--apply deletes what a reviewed plan lists and nothing else, at most --max-bundles and
--max-bytes. --plan-sha256 must be the plan file's digest. For each bundle every condition is
checked again, the scans are read again, then conditions 1 to 4 once more, the last thing before
the unlink, which is made through the open directory. It must be the same file the plan
describes. --journal gets a line before and after each unlink, both fsynced, and is locked for
the run. A replica (read_only) is refused with --apply: its rows can be late.

The database is only read, each query in a READ ONLY transaction. Credentials, host and TLS
settings come from --mysql-defaults-file. Every directory of the kept store is looked up, and
every scan read, by a time-limited child (`handoff_retention.py kept-digest`).
"""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import stat
import subprocess
import sys
import time

# By path: `python3 -I` leaves the script's directory off sys.path.
_spec = importlib.util.spec_from_file_location(
    "handoff_retention", os.path.join(os.path.dirname(os.path.abspath(__file__)), "handoff_retention.py"))
hr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hr)

ID = re.compile(r"[0-9a-f]{64}")
PAGES_NAME = re.compile(r"([0-9a-f]{64})_pages")
PAGES_IN_XML = re.compile(rb"([0-9a-f]{64})_pages")
MANIFEST_SUFFIX = "_ocr_bundle_json"
WORKUNIT = "usnm_ocrb_"
MAX_MANIFEST = 16 << 20
MAX_PAGES = 32
VERSION = 1
CURSOR = re.compile(r"[0-9a-f]{1,8}/[0-9a-f]{64}")
CHUNK_FILE = re.compile(r"chunk-[0-9]{4}\.json")
# BOINC's values: sched_util / boinc_db_types.h.
RESULT_OVER, ASSIMILATE_DONE, FILE_DELETE_DONE, NO_TRANSITION = 5, 2, 2, 2**31 - 1
MAX_REFERENCES = 20_000
DB_BATCH = 100
MOUNTINFO = "/proc/self/mountinfo"
SETTLED = {"published", "failed"}


def die(message):
    sys.exit(f"error: {message}; nothing more deleted")


# --- the download tree -----------------------------------------------------------------------

def hier_dir(name, fanout):
    """BOINC's dir_hier_path: characters 1 to 7 of the name's md5, as hex, modulo the fanout."""
    return "%x" % (int(hashlib.md5(name.encode()).hexdigest()[1:8], 16) % fanout)


class Tree:
    """The download tree, each directory opened through the root without following a link."""

    def __init__(self, path, fanout):
        self.path, self.fanout = os.path.realpath(path), fanout
        self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    @contextlib.contextmanager
    def directory(self, name):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        try:
            yield fd
        finally:
            os.close(fd)

    def bundles(self, name):
        """The bundle ids with a `_pages` entry in one directory, in order; [] with none."""
        try:
            with self.directory(name) as fd, os.scandir(fd) as entries:
                return sorted(m[1] for e in entries if (m := PAGES_NAME.fullmatch(e.name)))
        except FileNotFoundError:
            return []
        except OSError as e:
            die(f"{self.path}/{name} cannot be listed as a plain directory ({e})")

    def stat(self, bundle):
        """(the lstat of the bundle's pages, None), or (None or the lstat, why it is kept)."""
        name = bundle + "_pages"
        try:
            with self.directory(hier_dir(name, self.fanout)) as fd:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None, "not in the download tree"
        except OSError:
            return None, "cannot be looked up"
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return st, "not a regular file with one link"
        return st, None

    def file(self, bundle):
        name = bundle + "_pages"
        return os.path.join(self.path, hier_dir(name, self.fanout), name)

    def manifest(self, bundle):
        """The bytes of the bundle's manifest, or None."""
        name = bundle + MANIFEST_SUFFIX
        try:
            with self.directory(hier_dir(name, self.fanout)) as directory:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as f:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        return None
                    data = f.read(MAX_MANIFEST + 1)
        except OSError:
            return None
        return data if len(data) <= MAX_MANIFEST else None

    def unlink(self, bundle, want):
        """Removes the bundle's pages if it is still the file `want` describes."""
        name = bundle + "_pages"
        with self.directory(hier_dir(name, self.fanout)) as fd:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or identity(st) != want:
                raise OSError("it is not the file that was checked")
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)


def identity(st):
    """What must not change between the plan and the unlink. Not the device: an anonymous one
    can be another number after a restart."""
    return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def scans_of(data, bundle, size):
    """([(sha256, bytes, offset, job)], None) from the manifest, or (None, why not). The ids and
    the layout are the bundle contract's (crates/usnm-ocr-contract/src/boinc.rs)."""
    try:
        manifest = json.loads(data) if data is not None else None
        scans = [(p["job"]["scan"]["sha256"], p["job"]["scan"]["bytes"], p["offset"], p["job"])
                 for p in manifest["pages"]]
        ids = [job["id"] for _, _, _, job in scans]
        if manifest["v"] != VERSION or manifest["id"] != bundle or not 2 <= len(scans) <= MAX_PAGES \
                or len(set(ids)) != len(ids) or not all(ID.fullmatch(i) for i in ids) \
                or not all(ID.fullmatch(s) and type(n) is int and type(o) is int for s, n, o, _ in scans):
            raise ValueError("contract")
    except (ValueError, KeyError, TypeError):
        return None, "no usable manifest"
    if hashlib.sha256(json.dumps([VERSION, ids], separators=(",", ":")).encode()).hexdigest() != bundle:
        return None, "the manifest is another bundle's"
    expected = 0
    for _, n, offset, _ in scans:
        if n <= 0 or offset != expected:
            return None, "the manifest does not lay its scans end to end"
        expected += n
    if expected != size:
        return None, "not the size its manifest gives"
    return scans, None


# --- pools -----------------------------------------------------------------------------------

def device_of(path, secs):
    """The device a kept directory is on, looked up by a time-limited child: the store can be a
    network mount that does not answer."""
    child = subprocess.Popen([sys.executable, "-I", "-c", "import os, sys; print(os.stat(sys.argv[1]).st_dev)", path],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        out, _ = child.communicate(timeout=secs)
    except subprocess.TimeoutExpired:
        child.kill()
        child.stdout.close()
        # A child stuck in the kernel may not die: leave it.
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1)
        die(f"{path} did not answer within {secs:g} s")
    if child.returncode != 0:
        die(f"{path} cannot be looked up")
    return int(out)


class Pools:
    """Which storage pool a device is on: a ZFS mount's own, else the name the operator gave."""

    def __init__(self, download, download_pool, kept, secs):
        self.zfs, self.named = {}, {}
        with open(MOUNTINFO) as f:
            for line in f:
                left, _, right = line.partition(" - ")
                fields, tail = left.split(), right.split()
                if len(fields) > 2 and len(tail) > 1 and tail[0] == "zfs":
                    major, minor = fields[2].split(":")
                    self.zfs[os.makedev(int(major), int(minor))] = tail[1].split("/")[0]
        own = os.stat(download).st_dev
        for path, dev, name in ([(download, own, download_pool)] if download_pool else []) \
                + [(path, device_of(path, secs), name) for path, name in kept]:
            for known in (self.zfs.get(dev), self.named.get(dev)):
                if known not in (None, name):
                    die(f"{path} is on pool {known}, not {name}")
            self.named[dev] = name
        self.download = self.of(own)

    def of(self, dev):
        return self.zfs.get(dev) or self.named.get(dev)

    def apart(self, bundle, kept):
        """Whether the devices of a bundle's file and of a kept copy are on two known pools. The
        file's own device counts: a directory of the download tree can be a mount of its own."""
        return None not in (self.of(bundle), self.of(kept)) and self.of(bundle) != self.of(kept)


# --- the database ----------------------------------------------------------------------------

class Database:
    """Read-only queries with the mysql client, one process and one transaction each."""

    def __init__(self, a, alive):
        if not re.fullmatch(r"[A-Za-z0-9_]+", a.database):
            die("--database is not a plain name")
        self.argv = [a.mysql, f"--defaults-file={a.mysql_defaults_file}", f"--database={a.database}",
                     "--batch", "--raw", "--skip-column-names", "--execute"]
        self.secs, self.alive, self.primary = a.db_secs, alive, a.apply

    def query(self, sql):
        """The rows of one SELECT, as lists of bytes. Ends the run when it fails, and with
        --apply when the server that answered it is read-only: each query is a connection, and
        a failover can put a replica behind any of them."""
        text = ("SET SESSION TRANSACTION READ ONLY; START TRANSACTION READ ONLY; "
                f"SELECT @@global.read_only; {sql}; COMMIT")
        try:
            child = subprocess.Popen(self.argv + [text], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            die("the mysql client could not run")
        end = time.monotonic() + self.secs
        while True:
            self.alive()
            try:
                out, _ = child.communicate(timeout=5)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > end:
                    child.kill()
                    die("the database did not answer in time")
        if child.returncode != 0:
            die("a database query failed")
        read_only, *rows = [line.split(b"\t") for line in out.split(b"\n") if line] or [None]
        if self.primary and read_only not in ([b"0"], [b"OFF"]):
            die("the database is read-only, so a replica whose rows can be late: use the primary")
        return rows

    def workunits(self, bundles):
        """{bundle: [workunit row, ...]} for the bundles' own workunits, each with its results.
        One statement reads both: the archive step can delete them at any time."""
        found = {}
        for i in range(0, len(bundles), DB_BATCH):
            names = ", ".join(f"'{WORKUNIT}{b}'" for b in bundles[i:i + DB_BATCH] if ID.fullmatch(b))
            for row in self.query(
                    "SELECT w.id, w.name, w.canonical_resultid, w.error_mask, w.assimilate_state, w.file_delete_state, "
                    f"w.transition_time, "
                    f"LOCATE(CONCAT(SUBSTRING(w.name, {len(WORKUNIT) + 1}), '_pages'), w.xml_doc) > 0, "
                    "COALESCE(r.server_state, -1), COALESCE(r.report_deadline, -1), COALESCE(r.received_time, -1) "
                    f"FROM workunit w LEFT JOIN result r ON r.workunitid = w.id WHERE w.name IN ({names})"):
                units = found.setdefault(row[1].decode()[len(WORKUNIT):], {})
                unit = units.setdefault(int(row[0]), {
                    "id": int(row[0]), "canonical": int(row[2]), "error": int(row[3]), "assimilate": int(row[4]),
                    "file_delete": int(row[5]), "transition": int(row[6]), "names_file": row[7] == b"1",
                    "results": []})
                if row[8] != b"-1":
                    unit["results"].append((int(row[8]), int(row[9]), int(row[10])))
        return {bundle: list(units.values()) for bundle, units in found.items()}

    def references(self):
        """The bundles whose file a workunit other than their own names. The own name is taken
        out of a bundle workunit's xml_doc, so what comes back is only the odd rows, and one
        pass of the table serves every bundle."""
        own = f"CONCAT(SUBSTRING(name, {len(WORKUNIT) + 1}), '_pages')"
        rows = self.query(
            "SELECT name, HEX(xml_doc) FROM workunit WHERE LOCATE('_pages', xml_doc) > 0 AND LOCATE('_pages', "
            f"CASE WHEN SUBSTRING(name, 1, {len(WORKUNIT)}) = '{WORKUNIT}' AND LENGTH(name) = {len(WORKUNIT) + 64} "
            f"THEN REPLACE(xml_doc, {own}, '') ELSE xml_doc END) > 0 LIMIT {MAX_REFERENCES + 1}")
        if len(rows) > MAX_REFERENCES:
            die("too many workunits name a _pages file that is not their own")
        named = set()
        for name, doc in rows:
            named |= {f.decode() for f in PAGES_IN_XML.findall(bytes.fromhex(doc.decode()))
                      if name.decode() != WORKUNIT + f.decode()}
        return named


# --- the archive -----------------------------------------------------------------------------

def directory_look(batch, *parts):
    """What a batch's directory looks like now, through links, or None when the batch has none.
    A link that leads nowhere on the way ends the run: what is behind it is not known."""
    path = os.path.join(batch, *parts)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        for n in range(1, len(parts) + 1):
            if os.path.islink(part := os.path.join(batch, *parts[:n])):
                die(f"{part} is a link that leads nowhere")
        return None
    except OSError as e:
        die(f"{path} cannot be looked up ({e})")
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns


class Archive:
    """What archive_history.py moved out: the dispatch records of archived jobs, and the rows of
    archived workunits, from every --archive's batches/NNNN/."""

    def __init__(self, a, alive, throttle):
        self.roots, self.alive, self.throttle = list(dict.fromkeys(a.archive)), alive, throttle
        self.records = {}  # a batch's records directory: (its look, the jobs in it)
        self.chunks = None  # an export's record: (its look, {bundle: [workunit row, ...]})
        self.refresh()

    def refresh(self):
        """Lists again what has changed: the archive step goes on while this one runs."""
        self.batches = [batch for root in self.roots for batch in hr.batch_dirs(root)]
        records = {}
        for batch in self.batches:
            self.alive()
            jobs = os.path.join(batch, "handoff", "dispatch", "jobs")
            look = directory_look(batch, "handoff", "dispatch", "jobs")
            if look is None:
                continue
            known = self.records.get(jobs)
            if known is None or known[0] != look:
                try:
                    known = look, {bytes.fromhex(name) for name in os.listdir(jobs) if ID.fullmatch(name)}
                except OSError as e:
                    die(f"{jobs} cannot be listed ({e})")
            records[jobs] = known
        self.records = records
        if self.chunks is not None:
            self._exports()

    def dispatch(self, job):
        wanted = bytes.fromhex(job)
        return [os.path.join(jobs, job, "record.json") for jobs, (_, there) in self.records.items() if wanted in there]

    def workunits(self, bundle, again=False):
        """The bundle's exported rows. With `again` their exports are read and tested again."""
        if self.chunks is None:
            self._exports()
        if again:
            for path, (_, rows) in list(self.chunks.items()):
                if bundle in rows:
                    self.chunks[path] = hr.file_look(path), self._export(path)
        return [unit for _, rows in self.chunks.values() for unit in rows.get(bundle, ())]

    def _exports(self):
        chunks = {}
        for batch in self.batches:
            directory = os.path.join(batch, "db")
            if directory_look(batch, "db") is None:
                continue
            for name in sorted(filter(CHUNK_FILE.fullmatch, os.listdir(directory))):
                self.alive()
                path = os.path.join(directory, name)
                look, known = hr.file_look(path), (self.chunks or {}).get(path)
                chunks[path] = known if known and known[0] == look else (look, self._export(path))
        self.chunks = chunks

    def _export(self, path):
        """{bundle: [workunit row, ...]} of one chunk: every attempt's export of every row the
        chunk's record says was deleted, so one attempt that does not pass keeps the bundle."""
        try:
            with open(path) as f:
                chunk = json.load(f)
            # A row an attempt exported but did not delete is not in either list.
            gone = set(chunk["deleted"]) | set(chunk["deleted_earlier"])
            digests = dict(chunk["files"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            die(f"{path} is not a usable export record ({e})")
        rows, results = {}, {}
        for part, digest in sorted(digests.items()):
            for row in self._table(os.path.dirname(path), part, digest):
                if not part.endswith("workunit.tsv"):
                    results.setdefault(int(row["workunitid"]), []).append(
                        (int(row["server_state"]), int(row["report_deadline"]), int(row.get("received_time", -1))))
                elif int(row["id"]) in gone and row["name"].startswith(WORKUNIT):
                    bundle = row["name"][len(WORKUNIT):]
                    rows.setdefault(bundle, []).append({
                        "id": int(row["id"]), "canonical": int(row["canonical_resultid"]),
                        "error": int(row["error_mask"]), "assimilate": int(row["assimilate_state"]),
                        "file_delete": int(row["file_delete_state"]), "transition": int(row["transition_time"]),
                        "names_file": bundle + "_pages" in row["xml_doc"]})
        for units in rows.values():
            for unit in units:
                unit["results"] = results.get(unit["id"], [])
        return rows

    def _table(self, directory, part, digest):
        path = os.path.join(directory, part)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            die(f"{path} is unreadable ({e})")
        self.throttle(len(data))
        if hashlib.sha256(data).hexdigest() != digest:
            die(f"{path} is not the export its record describes")
        lines = data.decode("utf-8", "surrogateescape").split("\n")
        header = lines[0].split("\t")
        for line in lines[1:]:
            if line:
                fields = line.split("\t")
                if len(fields) != len(header):
                    die(f"{path} has a row of another width")
                yield dict(zip(header, fields))


# --- the conditions --------------------------------------------------------------------------

def finished_at(results):
    """When the last of a workunit's results was over: the time the server received it, or the
    deadline of one that never came back. One that was never sent has neither and does not count.
    None when that leaves no result, or a row does not say when it was received."""
    if any(received < 0 for _, _, received in results):
        return None
    return max((received or deadline for _, deadline, received in results), default=0) or None


def unfinished(units, now, min_days):
    """Why the bundle's workunit is not known to be finished for good, and for `min_days`, or None."""
    if not units:
        return "no workunit row in the database or the archive"
    if len({unit["id"] for unit in units}) != 1:
        return "more than one workunit has its name"
    for unit in units:
        if not unit["names_file"]:
            return "its workunit does not name the file"
        if unit["assimilate"] != ASSIMILATE_DONE or not (unit["canonical"] > 0 or unit["error"] != 0):
            return "its workunit is not assimilated"
        if any(state != RESULT_OVER for state, _, _ in unit["results"]):
            return "a result is not over"
        if any(deadline >= now for _, deadline, _ in unit["results"]):
            return "a result's deadline has not passed"
        if unit["canonical"] > 0 and not unit["results"]:
            return "its canonical result has no row"
        if unit["file_delete"] != FILE_DELETE_DONE:
            return "file_deleter has not marked its workunit"
        if unit["transition"] != NO_TRANSITION:
            return "a transition is scheduled"
        ended = finished_at(unit["results"])
        if ended is None:
            return "when its workunit finished is not known"
        if now - ended < min_days * 86400:
            return "its workunit finished too recently"
    return None


def unsettled(a, archive, scans):
    """Why a member page may still need the bundle, or None."""
    for directory in (os.path.join(a.root, "jobs"), a.dispatch_jobs):
        # Gone or a link that leads nowhere, it would make every live record read as absent.
        if not os.path.isdir(directory):
            die(f"{directory} is not a directory now")
    for _, _, _, job in scans:
        paths = [os.path.join(root, job["id"], "record.json")
                 for root in (os.path.join(a.root, "jobs"), a.dispatch_jobs)]
        # A directory without its record, or a link, is not an archived job.
        there = [hr.file_look(os.path.dirname(path)) is not None for path in paths]
        journal, dispatch = [hr.read_record(path)[0] if known else None for path, known in zip(paths, there)]
        if there[0]:
            if journal is None or journal["job"].get("id") != job["id"]:
                return "a page's bridge journal is unreadable"
            if journal.get("held") is not None:
                return "a page is held"
            # Put back, it names no bundle, and an older dispatch record can still be there.
            if journal["stage"] not in hr.SUBMITTED:
                return "a page is still being submitted"
        if there[1]:
            if dispatch is None or dispatch["job"].get("id") != job["id"]:
                return "a page's dispatch record is unreadable"
        else:
            dispatch, _, why = hr.archived_dispatch(job["id"], archive.dispatch(job["id"]))
            if why:
                return "a page's archived dispatch record is unreadable or disputed"
            if dispatch is None:
                return "a page has no dispatch record"
        if dispatch.get("held") is not None:
            return "a page is held"
        if there[0] and not hr.same_dispatch(journal, dispatch):
            return "a page was dispatched again since its settled record"
        if dispatch["stage"] not in SETTLED:
            return "a page's result is not collected"
    return None


class Throttle:
    def __init__(self, mib_per_sec, alive):
        self.rate, self.alive, self.until, self.bytes = mib_per_sec * 2**20, alive, 0.0, 0

    def __call__(self, count):
        self.bytes += count
        self.alive()
        if self.rate:
            self.until = max(self.until, time.monotonic()) + count / self.rate
        while (left := self.until - time.monotonic()) > 0:
            self.alive()
            time.sleep(min(left, 5.0))


def unproven(a, tree, pools, throttle, bundle, st, scans):
    """Why a scan has no proven original on another pool, or None. Both copies are read."""
    # A cleanup step can remove a copy in any of these. A link can lead out of them and back
    # into a kept path, so a kept copy must also be inside a kept store itself.
    own = [tree.path, *hr.own_trees(a), a.dispatch_jobs, *a.archive]
    for sha, n, offset, job in scans:
        page, copies = hr.scan_digests(a, tree.file(bundle), list(hr.kept_paths({"job": job}, a.kept_root)),
                                       n, own=own, offset=offset, within=a.kept_root)
        throttle(n * (1 + len(copies)))
        if page is None or (page.get("dev"), page.get("ino")) != (st.st_dev, st.st_ino):
            return "it could not be read"
        if (page.get("bytes"), page.get("sha256")) != (n, sha):
            return "its bytes are not its manifest's scans"
        same = [copy.get("dev") for copy in copies if copy.get("sha256") == sha and copy.get("bytes") == n]
        if not same:
            return "a scan has no matching original in the kept store"
        if not any(pools.apart(st.st_dev, dev) for dev in same):
            return "a scan's original is on the same or an unknown pool"
    return None


class Checker:
    def __init__(self, a, alive):
        self.a, self.tree, self.now = a, Tree(a.download, a.fanout), time.time
        self.pools = Pools(a.download, a.download_pool, a.kept_pool, a.kept_read_secs)
        if self.pools.download is None:
            die("the download tree's storage pool is not known: name it with --download-pool")
        hr.check_kept_roots(a)
        hr.check_archives(argparse.Namespace(archive=a.archive[0], dispatch_archive=a.archive[1:],
                                             allow_root_device=a.allow_root_device))
        for option, path in (("--root", os.path.join(a.root, "jobs")), ("--dispatch-jobs", a.dispatch_jobs)):
            if not os.path.isdir(path):
                die(f"{option}: {path} is not a directory")
        self.throttle = Throttle(a.max_read_mib_per_sec, alive)
        self.db, self.archive = Database(a, alive), Archive(a, alive, self.throttle)
        self.referenced = self.db.references()

    def cheap(self, bundle, units, again=False):
        """(the file's lstat, its scans, why it is kept): conditions 1 to 4."""
        st, why = self.tree.stat(bundle)
        if why:
            return st, None, why
        if self.now() - st.st_mtime < self.a.min_age_days * 86400:
            return st, None, "newer than the minimum age"
        scans, why = scans_of(self.tree.manifest(bundle), bundle, st.st_size)
        # The archive's rows are read only for a bundle the database does not have.
        why = why or unfinished(units or self.archive.workunits(bundle, again), self.now(),
                                self.a.min_finished_days) \
            or ("another workunit names it" if bundle in self.referenced else None) \
            or unsettled(self.a, self.archive, scans)
        return st, scans, why

    def read(self, bundle, st, scans):
        """Condition 5, with the file unchanged over the reads."""
        why = unproven(self.a, self.tree, self.pools, self.throttle, bundle, st, scans)
        after, gone = self.tree.stat(bundle)
        if gone or identity(after) != identity(st):
            return "it changed while it was read"
        return why

    def again(self, bundle, last=False):
        """Conditions 1 to 4 as they are now. The `last` look before an unlink goes through the
        whole workunit table for the file's name and reads an archived row's export again."""
        if last:
            self.referenced = self.db.references()
        self.archive.refresh()
        return self.cheap(bundle, self.db.workunits([bundle]).get(bundle), again=last)


# --- the two runs ----------------------------------------------------------------------------

def walk(tree, after):
    """Every bundle past `after` as (directory, bundle), in directory and name order."""
    at, last = after.split("/") if after else ("0", "")
    for number in range(int(at, 16), tree.fanout):
        name = "%x" % number
        for bundle in tree.bundles(name):
            if name != at or bundle > last:
                yield name, bundle


def sample(tree, count, seed):
    """`count` bundles, one at random from each directory in a random order, then a second from
    each and so on: a spread that does not need the whole tree listed first."""
    rng = random.Random(seed)
    names = ["%x" % n for n in range(tree.fanout)]
    rng.shuffle(names)
    listed, turn = {}, 0
    while names:
        for name in list(names):
            if turn == 0:
                listed[name] = tree.bundles(name)
                rng.shuffle(listed[name])
            if turn >= len(listed[name]):
                names.remove(name)
                continue
            yield name, listed[name][turn]
            count -= 1
            if not count:
                return
        turn += 1


class Totals:
    def __init__(self):
        self.bundles = self.bytes = self.examined = self.checked = 0
        self.kept, self.stopped = {}, None

    def keep(self, why, size):
        row = self.kept.setdefault(why, {"bundles": 0, "bytes": 0})
        row["bundles"] += 1
        row["bytes"] += size

    def report(self, checker, **more):
        print(json.dumps(dict({
            "step": "bundle-input-cleanup", "bundles": self.bundles, "bytes": self.bytes,
            "gib": round(self.bytes / 2**30, 2), "examined": self.examined, "checked": self.checked,
            "kept": self.kept, "read_bytes": checker.throttle.bytes, "stopped": self.stopped}, **more),
            sort_keys=True))
        return 1 if self.stopped in hr.STOPPED_FAILURES else 0


def batched(items, size):
    batch = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def dry_run(a):
    if a.plan_out and os.path.lexists(a.plan_out):
        die(f"--plan-out {a.plan_out} is there already")
    checker, totals, entries = Checker(a, lambda: None), Totals(), []
    after = hr.read_cursor(a.cursor, CURSOR) if a.cursor else None
    found = sample(checker.tree, a.sample, a.seed) if a.sample else walk(checker.tree, after)
    last, stop = after, False
    # A small batch: the rows are read just before the bundles they are for.
    for batch in batched(found, DB_BATCH):
        checker.archive.refresh()
        rows = checker.db.workunits([bundle for _, bundle in batch])
        for name, bundle in batch:
            if totals.examined >= a.max_examined or totals.checked >= a.max_checks:
                totals.stopped, stop = "bound reached", True
                break
            st, why = checker.tree.stat(bundle)
            size = st.st_size if st else 0
            if hier_dir(bundle + "_pages", a.fanout) != name:
                why = "not in the directory its name gives"
            else:
                st, scans, why = checker.cheap(bundle, rows.get(bundle))
            if not why and not a.no_hash:
                totals.checked += 1
                try:
                    why = checker.read(bundle, st, scans)
                except hr.KeptStoreSilent:
                    totals.stopped, stop = "kept store did not answer", True
                    break
            totals.examined += 1
            last = f"{name}/{bundle}"
            if why:
                totals.keep(why, size)
                continue
            totals.bundles += 1
            totals.bytes += size
            entries.append({"bundle": bundle, "bytes": size, "file": identity(st), "scans": len(scans)})
        if stop:
            break
    more = {"mode": "census" if a.no_hash else "dry-run", "complete": not stop and not a.sample, "last": last}
    if a.plan_out:
        header = {"v": VERSION, "step": "bundle-input-cleanup", "download": checker.tree.path,
                  "generated": int(time.time()), "bundles": totals.bundles, "bytes": totals.bytes}
        data = "".join(json.dumps(x, sort_keys=True) + "\n" for x in [header] + entries).encode()
        with os.fdopen(os.open(a.plan_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        more["plan_sha256"] = hashlib.sha256(data).hexdigest()
    if a.cursor:
        # After the plan: a run that dies before here is done again, and loses no entry.
        hr.write_cursor(a.cursor, last if stop else None)
    return totals.report(checker, **more)


def load_plan(a, tree):
    """The reviewed plan's entries. Ends the run unless the file is the one named by its digest."""
    try:
        with open(a.plan, "rb") as f:
            data = f.read()
    except OSError as e:
        die(f"--plan {a.plan} is unreadable ({e})")
    if hashlib.sha256(data).hexdigest() != a.plan_sha256:
        die("--plan is not the file --plan-sha256 names")
    try:
        header, *entries = [json.loads(line) for line in data.splitlines()]
        if header["v"] != VERSION or header["step"] != "bundle-input-cleanup" \
                or header["bundles"] != len(entries) or header["bytes"] != sum(e["bytes"] for e in entries) \
                or len({e["bundle"] for e in entries}) != len(entries) \
                or not all(ID.fullmatch(e["bundle"]) and len(e["file"]) == 4 for e in entries):
            raise ValueError("contents")
        generated, download = header["generated"], header["download"]
    except (ValueError, KeyError, TypeError) as e:
        die(f"--plan is not a plan of this step ({e})")
    if download != tree.path:
        die("--plan is of another download tree")
    if time.time() - generated > a.max_plan_age_hours * 3600:
        die("--plan is older than --max-plan-age-hours")
    return entries


def apply(a):
    with contextlib.ExitStack() as stack:
        alive = stack.enter_context(hr.watched(a.stall_secs, "bundle-input-cleanup"))
        journal = stack.enter_context(open(a.journal, "a"))
        try:
            fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            die(f"another run holds {a.journal}")
        checker, totals = Checker(a, alive), Totals()
        entries = load_plan(a, checker.tree)
        for entry in entries:
            alive()
            bundle, size = entry["bundle"], entry["bytes"]
            if checker.tree.stat(bundle)[0] is None:
                totals.keep("not in the download tree", 0)  # freed by an earlier run of this plan
                continue
            if totals.bundles >= a.max_bundles or totals.bytes + size > a.max_bytes \
                    or totals.checked >= a.max_checks:
                totals.stopped = "bound reached"
                break
            totals.examined += 1
            st, scans, why = checker.again(bundle)
            if not why and identity(st) != entry["file"]:
                why = "not the file the plan describes"
            if not why:
                totals.checked += 1
                try:
                    why = checker.read(bundle, st, scans)
                except hr.KeptStoreSilent:
                    totals.stopped = "kept store did not answer"
                    break
            if not why:
                # The reads took a while: everything recorded is looked at once more.
                st, _, why = checker.again(bundle, last=True)
            if why:
                totals.keep(why, size)
                continue
            record = {"commit": a.commit, "plan_sha256": a.plan_sha256, "bundle": bundle,
                      "file": bundle + "_pages", "bytes": size}

            def note(action, **more):
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                hr.journal_line(journal, dict(record, time=stamp, action=action, **more))

            note("deleting")
            try:
                checker.tree.unlink(bundle, entry["file"])
            except OSError as e:
                note("unlink failed", error=str(e))
                totals.stopped = "unlink failed"
                break
            note("deleted")
            totals.bundles += 1
            totals.bytes += size
        return totals.report(checker, mode="apply", plan_sha256=a.plan_sha256)


def kept_pool(value):
    path, sep, name = value.rpartition("=")
    if not sep or not path or not name:
        raise argparse.ArgumentTypeError("takes DIR=NAME")
    return path, name


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--download", required=True, help="the project's download directory (not a link)")
    ap.add_argument("--fanout", type=int, default=1024, help="uldl_dir_fanout in the project's config.xml")
    ap.add_argument("--root", required=True, help="the hand-off root: holds jobs/, the bridge's journals")
    ap.add_argument("--dispatch-jobs", required=True, help="the dispatch root's jobs directory")
    ap.add_argument("--archive", action="append", required=True,
                    help="an archive directory that holds batches/NNNN/ (repeat for each)")
    ap.add_argument("--allow-root-device", action="store_true",
                    help="accept an --archive on the root filesystem")
    ap.add_argument("--kept-root", action="append", required=True,
                    help="a kept-store directory holding keep/ and buffer/ (repeat for each)")
    ap.add_argument("--download-pool", help="the download tree's storage pool, when it is not a ZFS mount")
    ap.add_argument("--kept-pool", action="append", default=[], type=kept_pool, metavar="DIR=NAME",
                    help="the storage pool of a kept directory's mount, when it is not ZFS (repeat)")
    ap.add_argument("--mysql", default="mysql")
    ap.add_argument("--mysql-defaults-file", required=True,
                    help="host, user, password and TLS settings, for an account that can only read")
    ap.add_argument("--database", required=True)
    ap.add_argument("--db-secs", type=float, default=1800.0, help="give up a query after this long")
    ap.add_argument("--min-age-days", type=float, default=7.0, help="the file's own age")
    ap.add_argument("--min-finished-days", type=float, default=7.0,
                    help="days since the workunit's last result came in, or passed its deadline unreturned")
    ap.add_argument("--max-checks", type=int, default=100, help="bundles to read in one run")
    ap.add_argument("--max-read-mib-per-sec", type=float, default=20.0,
                    help="every scan and export read is counted; 0: no limit")
    ap.add_argument("--kept-read-secs", type=float, default=60.0,
                    help="end the run when one scan's reads take longer than this")
    ap.add_argument("--stall-secs", type=float, default=300.0,
                    help="with --apply, kill the run when it does not move on for this long")
    dry = ap.add_argument_group("dry run")
    dry.add_argument("--plan-out", help="write the eligible bundles here (a new file)")
    dry.add_argument("--max-examined", type=int, default=5000)
    dry.add_argument("--cursor", help="a file that holds where the last run ended")
    dry.add_argument("--sample", type=int, default=0, help="look at this many bundles, spread over the tree")
    dry.add_argument("--seed", type=int, default=0)
    dry.add_argument("--no-hash", action="store_true", help="a census: read no scan, write no plan")
    act = ap.add_argument_group("deletion")
    act.add_argument("--apply", action="store_true", help="delete what --plan lists")
    act.add_argument("--plan")
    act.add_argument("--plan-sha256")
    act.add_argument("--journal")
    act.add_argument("--commit", default="unknown")
    act.add_argument("--max-bundles", type=int, default=25)
    act.add_argument("--max-bytes", type=int, default=10 * 10**9)
    act.add_argument("--max-plan-age-hours", type=float, default=72.0)
    a = ap.parse_args(argv)
    numbers = (a.min_age_days, a.min_finished_days, a.max_read_mib_per_sec, a.max_plan_age_hours, a.kept_read_secs,
               a.stall_secs, a.db_secs, a.max_checks, a.max_examined, a.sample, a.max_bundles, a.max_bytes)
    if not all(math.isfinite(n) and n >= 0 for n in numbers) or a.fanout < 1:
        ap.error("limits are finite and not negative")
    if not 0 < a.kept_read_secs < a.stall_secs:
        ap.error("--kept-read-secs is more than 0 and less than --stall-secs")
    if a.apply:
        if not (a.plan and a.plan_sha256 and a.journal):
            ap.error("--apply needs --plan, --plan-sha256 and --journal")
        if a.plan_out or a.cursor or a.sample or a.no_hash:
            ap.error("--plan-out, --cursor, --sample and --no-hash are for a dry run")
        return apply(a)
    if a.plan or a.plan_sha256 or a.journal:
        ap.error("--plan, --plan-sha256 and --journal are for --apply")
    if a.cursor and a.sample:
        ap.error("--cursor and --sample are two ways to choose: give one")
    if a.no_hash and a.plan_out:
        ap.error("--no-hash can write no plan: nothing was proven")
    return dry_run(a)


if __name__ == "__main__":
    sys.exit(main())
