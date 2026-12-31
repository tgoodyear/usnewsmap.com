#!/usr/bin/env python3
"""Frees the bridge's held copy of each OCR bundle's scans (hand-off retention step).

`usnm-boinc submit-bundle` (crates/usnm-boinc/src/bundle/submit.rs) writes two files under
<hand-off root>/bundles/<id>/: `ocr_bundle.json`, the bundle's manifest, and `pages`, the
bundle's scans end to end. It then puts the same `pages` into the download tree, where
BOINC serves it, and runs create_work. Nothing reads the held `pages` after that: spool-out
splits an assimilated result with `ocr_bundle.json` only, and reconcile asks BOINC about
the workunit, not the file. `pages` is a copy of scans that also sit under keep/ of
/tank/ocr/scans, so it is derived data (rule of 11 November 2026: derived files may be
deleted once nothing uses them), and at 20 to 45 MB a bundle it was the largest thing that
grew on the BOINC host's root disk. The step frees only `pages`. It keeps `ocr_bundle.json`
(about 12 KB, needed while any page of the bundle is unspooled), every job journal under
jobs/ (durable recovery state: archive_history.py moves those, nothing deletes them), and
every scan, staged or not.

  handoff_retention.py prune-bundles --root DIR --journal FILE --confirmed FILE
      --kept-root DIR [--kept-root DIR ...] [--min-age-hours H]
      [--max-confirmed-age-hours H] [--commit SHA] [--delete] [--max-bundles N]
      [--max-bytes N] [--max-checks N] [--cursor FILE] [--kept-read-secs S]
      [--stall-secs S]

A bundle's `pages` goes only when:
  - the bundle's directory is a real directory named by a sha256, and `pages` in it is a
    regular file with one link, last written at least --min-age-hours (default 2) ago, so a
    submit that wrote it but has not yet saved the page journals is never caught;
  - no job journal under <root>/jobs names the bundle (`bundle`) in a stage before
    `submitted`: a `prepared`, `reserved` or `submitting` member is still being submitted.
    A bundle no journal names, because archive_history.py moved them, qualifies;
  - every scan in it is on the confirmation list. scan_confirm.py runs on the storage host
    and writes --confirmed: the sha256 of each scan it found under keep/ or buffer/ of
    /tank/ocr/scans or /cold/ocr-scans, matched to the fetcher's index-full.jsonl, with the
    file's size and sidecar digest. Here the bundle's ocr_bundle.json is read, it must lay
    its scans out end to end over the whole size of `pages`, and each scan's sha256 must be
    in --confirmed. A bundle with a scan not confirmed, a manifest that does not describe
    its `pages`, or no manifest is
    kept and, with --delete, journalled once as "kept: no other copy" (or the reason). A
    --confirmed file that is missing, malformed or older than --max-confirmed-age-hours
    (default 24) stops the run before anything is deleted. This is a cheap first test, and
    not the proof;
  - every scan in it is read, now, from the kept store (--kept-root: a directory holding
    keep/ and buffer/, as for prune-job-pages below, whose invariant this step shares: it
    never deletes a scan, only a copy of one, and no option overrides that). For each scan
    the manifest names, the kept copy at <kept root>/{keep,buffer}/<batch>/<lccn>/<date>/
    <edition>/<sequence>.{jp2,jpg} is opened and read, the scan's slice of `pages` is read
    again, and both sha256 values must equal the manifest's. A kept copy that is missing,
    unreadable, not a regular file, of another size, that resolves to a path inside --root
    (or its jobs/ or bundles/, wherever those lead) or into the scan staging tree, or that
    is the same inode as `pages` is not a second
    copy. A slice of `pages` that does not hash to the manifest's digest keeps the file as
    "pages differs from its manifest's scans" (the parent no longer reads `pages` itself).
    `pages` is looked up before and after the reads, and one whose inode, size or times
    changed meanwhile is kept. One scan without such a copy keeps the whole `pages`, counted and, with --delete,
    journalled once as "kept: no confirmed primary" with the digests that were not proven.
    The dry run makes the same reads. So the step needs the kept store readable where it
    runs: without --kept-root, or with one that holds neither keep/ nor buffer/ (a store
    that is not mounted), that cannot be resolved or that is the staging tree, the run ends
    with an error before anything is read or deleted.
The reads of `pages` slices and of the kept store are made by the `kept-digest` child under
--kept-read-secs (default 60) a scan. When one takes longer the run stops with that bundle and
every later one in place, prints its summary with `stopped` set to "kept store did not answer",
and exits 1. When an unlink fails for any reason, a `pages` that has gone included, the run
journals "unlink failed", prints its summary of the bundles that went before with `stopped`
set to "unlink failed", and exits 1. With --delete a watchdog kills a run that has not moved
on to the next scan or bundle for --stall-secs (default 300, more than --kept-read-secs): no
summary is printed and the journal lists what went. The watchdog is told the run is alive
after each job journal, each entry of bundles/ and each scan. The first looks at the kept
store (is each --kept-root there, and not the staging tree) are made by a child too, under
--kept-read-secs, for both prune steps. A bound is tested before a bundle's kept copies are
read. The summary's `checked` counts the bundles whose kept copies were read, and --max-checks
(default 1000) bounds them, freed or kept. A bundle kept for want of a kept copy is read again
on later runs, so with --cursor FILE a --delete run writes each bundle that is old enough and
submitted to that file before it reads anything of it (and puts the earlier value back when a
bound stops it before the reads), and the next run starts past it, in name order, and comes round to the rest last:
bundles that stay kept do not hold up the ones after them. A dry run reads the file and does
not write it. A --delete run holds a lock on the journal file until it ends: a second one at
the same time ends with an error and nothing deleted.
The journals are all read first; a job directory that is not a directory, or whose record.json
is missing, unreadable or not a job record (an object with a stage), stops the run before anything is deleted. Only a job directory that has
vanished, or vanishes within 30 seconds (the archive moves it), is skipped. Without --delete it changes nothing and reports what it would free. With --delete
it appends a journal line before each unlink and another after it, both fsynced, with the
--commit the run came from. --max-bundles (default 5000) and --max-bytes (default 200 GB)
bound a run; a file that would pass --max-bytes ends the run before it is touched. Run it as
root on the BOINC host, with the kept store mounted there read-only: the files are root's 0600.

  handoff_retention.py prune-job-pages --root DIR --dispatch-jobs DIR --archive DIR
      --kept-root DIR [--kept-root DIR ...] --confirmed FILE --journal FILE
      [--dispatch-archive DIR ...] [--min-age-days D] [--max-confirmed-age-hours H]
      [--lock-file FILE ...] [--lock-wait-mins M] [--commit SHA] [--delete]
      [--max-jobs N] [--max-bytes N] [--max-checks N] [--max-examined N]
      [--kept-read-secs S] [--stall-secs S] [--max-hold-secs S] [--allow-root-device]
      [--resume-after PLACE/ID]

Frees `page`, the bridge's copy of a job's scan (about 5 MB), in <root>/jobs/<id>/ and in the
archived job directories <archive>/batches/NNNN/bridge/jobs/<id>/ (#2508). It removes nothing
else: `request.json`, `record.json` and the sidecars stay, and so does the directory.

The invariant, which no option overrides: this step never deletes a scan, only a copy of one,
because a scan must never be fetched twice. Just before a `page` is unlinked, the copy in the
kept store (--kept-root: a directory holding keep/ and buffer/, as scan_confirm.py reads them)
is opened and read, the `page` is read, and both sha256 values are computed and must be equal
and equal to the digest the job's record names. The confirmation list, the record and the
sidecars are not trusted for this. A kept copy that is missing, unreadable, not a regular
file, that resolves to a path inside --root or --archive, or that is the same inode as the
`page` (a link to it, another name for its directory, or a hard link: none is a second copy)
keeps the `page`, counted as "kept: no confirmed primary". So does a copy in the scan staging
tree (the tree that holds `.stage-scans.lock` or `.stage-scans.pruned`), which is pruned after
four days: it is refused as --kept-root, and a kept path that resolves into it is not a primary.

A `page` goes only when all of these hold as well:
  - the bridge's journal (`record.json` beside it) is in stage `submitted`, and names no hold;
  - the job's dispatch record (<dispatch-jobs>/<id>/record.json, or for an archived job
    batches/NNNN/handoff/dispatch/jobs/<id>/record.json under --archive or a
    --dispatch-archive, which is read first) is in stage `published`, names no hold, and names
    the journal's plan and its whole queue message, `queued_at` included (a job id can come
    back under a later plan or a later message). A record that is there and cannot be looked
    up or read keeps the `page`: a later candidate does not stand in for it. So does a job
    directory or a record there that is a link leading nowhere. A `reserved` or
    `failed` job, a held one, and one with no dispatch record are never touched.
    The controller's archive step (`archive_history.py dispatch`) moves a published job's
    dispatch record into its batch, often long before the bridge's journal is archived. So a
    live job with no record under --dispatch-jobs is looked for in every batch of --archive and
    of each --dispatch-archive (batches/NNNN/handoff/dispatch/jobs/<id>/record.json), and the
    record found there meets the same tests. The batches are listed once in a run, one
    directory listing for each, before the locks are taken (under a watchdog of its own), and
    under the locks only the newest batch known and those made since are listed again, so the
    locks are not held for a walk of every batch. A run that starts past the live jobs lists
    none (with --cursor it still lists before the locks, since the file can change). The
    archive step does not hold the bridge's locks, so each time an archived record is looked
    for, the batches/ directory and the newest batch's records directory of each archive are
    looked up, and when either has changed the newest batches are listed again first: a copy
    made before the live record went is then read with the others, as far as the mount
    reports the change. A link that leads nowhere on the way to a batch's records ends the run. Every copy found is read: a
    copy that cannot be read, a job directory there with no record, and copies in two batches
    that are not the same record ("archived dispatch records disagree") each keep the `page`,
    and a batch whose records cannot be listed ends the run. The age of an archived record is
    the modification time of its newest copy, which is when it was archived. The summary's
    `dispatch_from_archive` counts the live jobs whose record was found this way. The runs
    that `archive_history.py reconcile` writes (reconcile/NNNN/) hold jobs that were given
    back, not published, and are not read;
  - the journal's stamp, the journal file, the dispatch record file and the `page` are all at
    least --min-age-days old (default 14, at least 5). The dispatch record has no collection
    time, so its file's modification time stands for when it was published. The controller
    draws a page for a spot check once, when its result is first seen back or published, and
    gives up a replay not made within 96 hours (NATIVE_SPOT_MAX_AGE and
    CONTAINER_SPOT_MAX_AGE in batch_scheduler.py); the replay reads `page` when it is made. A
    controller that published a page and then completed no tick for longer than the minimum
    age can still draw that page afterwards: its replay, like a host retry of a parent whose
    `page` is gone, then reads the scan from the kept store named by USNM_KEPT_SCANS and
    uses it only when its sha256 is the one in the job's request (crates/usnm-boinc/src/
    kept.rs). Where that variable is not set or the store is not mounted the replay is
    refused, so until it is set do not run this step while the controller has been stopped
    that long;
  - the scan's sha256 is on the --confirmed list, as for prune-bundles. This is a cheap first
    test; the read described above is the one that counts;
  - no archive batch whose bridge step is unfinished (a bridge-plan.json without
    receipts/bridge.json) names the job: that step checks each planned file when it resumes.

Without --delete it takes no lock, changes nothing and reports what it would free. With
--delete it holds the locks `archive_history.py bridge --apply` holds (--lock-file, default the
host's two step locks, then <root>/.lock, the bridge's own) for the whole run, so a `page`
cannot go between that step's plan and its moves, and no bridge step reads a job while its
`page` goes. A lock still held after --lock-wait-mins (default 10) ends the run with nothing
deleted. Each unlink is journalled before and after, as for prune-bundles. --max-jobs (default
2000) and --max-bytes (default 200 GB) bound what a run frees, and --max-checks (default 4000)
bounds the pages it reads, kept or freed, and --max-examined (default 50000) the jobs it looks
at, whatever came of them, and so the time the locks are held. --max-hold-secs (default 240,
under the 300 s other bridge steps wait for the locks; 0 for no limit) bounds that time itself:
a --delete run checks before each job, and again before it reads a job's kept copies, that one
slow read of the kept store (--kept-read-secs) cannot take it past the limit, and otherwise
stops there as at any other bound (exit 1 if no job was done); past the limit, counted from the
first lock, the watchdog ends the run. A run that stops
at a bound gives `last` in its summary; --resume-after with that value goes on past the jobs it
looked at. --cursor FILE does this without the operator: a run that stops writes `last` there,
the next run with the same file starts past it, and a run that reaches the end removes the file,
so the same command run again and again goes through every job and then starts over. A dry run
writes the file too: give it a file of its own. A --delete run reads the file again and
writes it while it holds the locks, so two runs with one file do not repeat each other. A missing <archive>/batches (an archive that is not mounted), a batch directory that
is a link, and a bridge receipt that is not the complete receipt of its batch's manifest and
plan each end the run with nothing deleted. The run reads every batch's receipt, manifest and
plan once before it takes the locks, and under them reads again only a batch whose files changed.
A receipt, manifest or plan that cannot be looked up for any reason other than not being there
ends the run with nothing deleted, and so does a --dispatch-archive with no batches/ directory.
So does an --archive or a --dispatch-archive on the root filesystem, as in archive-report.sh:
an archive that is not mounted leaves its mount point, and a `batches` left under it would
hide the plans and records. --allow-root-device accepts an archive that is kept there. A
staging mark that cannot be looked up ends the run or keeps the `page`.
The `page` is read and every look at the kept store is made by a child process (the
`kept-digest` subcommand, run with -I, which is not for operators) under a time limit: when
the two reads of one job's scan take longer than --kept-read-secs (default 60), the run stops
with that job's `page` and every later one in place, prints its summary with `stopped` set to
"kept store did not answer", and exits 1. When an unlink fails the run stops there too: it
journals "unlink failed", prints its summary of the pages that went before with `stopped` set
to "unlink failed", and exits 1. Its other reads (the journals, the dispatch records,
the directory listings) have no time limit of their own, so with --delete a watchdog process
kills the run when it has not moved on to the next job for --stall-secs (default 300, more
than --kept-read-secs): the locks are released with it, no summary is printed, and the journal
lists what went. A run that stops for any reason gives the --resume-after value it was started
with as `last` when it looked at no job past it.

The archive hard-links a job's files into its batch when both are on one filesystem, so a
`page` can have two names for a moment during a bridge step, and a copy otherwise. The summary
gives `bytes` (the size of every `page` unlinked) and `bytes_freed` (only those whose last link
went); `still_linked` counts the rest, whose space is freed when the other name goes. An
archived batch's `receipts/bridge.json` keeps the digest of the tree as it was archived
(`journals.archive_digest`); after this step that tree no longer holds the freed `page` files,
which the journal lists. `archive_history.py bridge --apply` on a batch whose receipt is written
gives that receipt again and does not look for the planned files.
"""
import argparse
import calendar
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time

BUNDLE_ID = re.compile(r"[0-9a-f]{64}")
PAGES = "pages"
# A journal in one of these stages has had its create_work call; anything earlier is still
# being submitted, so its bundle's inputs are not ours to drop.
SUBMITTED = {"submitted", "published", "failed"}
# How long the archive may take to remove a job's directory once its record is gone.
ARCHIVE_MOVE_SECS = 30.0
ARCHIVE_MOVE_POLL_SECS = 0.5


def journal_line(journal, record):
    journal.write(json.dumps(record, sort_keys=True) + "\n")
    journal.flush()
    os.fsync(journal.fileno())


GONE = object()  # not None: a record file can hold `null`, which is no job record


def job_record(directory, alive, poll=ARCHIVE_MOVE_POLL_SECS):
    """A job directory's record, or GONE once the directory is.

    The archive removes a job's files one by one and then its directory, and a hand-off makes
    the directory before it saves the record. So a directory without a record is looked at
    again for ARCHIVE_MOVE_SECS: it goes away, or its record appears. One that stays without
    a record is unreadable recovery state, not an archived job.
    """
    path = os.path.join(directory, "record.json")
    until = time.monotonic() + ARCHIVE_MOVE_SECS
    while True:
        try:
            with open(path) as f:
                return json.load(f)
        except FileNotFoundError as e:
            if file_look(directory) is None:
                return GONE
            if time.monotonic() >= until:
                sys.exit(f"error: {path} is unreadable ({e}); nothing deleted")
        except (OSError, ValueError) as e:
            sys.exit(f"error: {path} is unreadable ({e}); nothing deleted")
        alive()
        time.sleep(poll)


def bundle_stages(root, alive=time.time, poll=ARCHIVE_MOVE_POLL_SECS):
    """Which stages each bundle's job journals are in: {bundle id: {stage, ...}}."""
    jobs = os.path.join(root, "jobs")
    held = {}
    for name in sorted(os.listdir(jobs)):
        alive()
        directory = os.path.join(jobs, name)
        try:
            mode = os.lstat(directory).st_mode
        except FileNotFoundError:
            continue  # moved to the archive between the listing and now
        if not stat.S_ISDIR(mode):
            sys.exit(f"error: {directory} is not a directory; nothing deleted")
        path = os.path.join(directory, "record.json")
        record = job_record(directory, alive, poll)
        if record is GONE:
            continue  # moved to the archive while it was being read
        if not isinstance(record, dict) or not isinstance(record.get("stage"), str):
            sys.exit(f"error: {path} is not a job record; nothing deleted")
        bundle = record.get("bundle")
        if bundle is not None and not isinstance(bundle, str):
            sys.exit(f"error: {path} names a bundle that is not a string; nothing deleted")
        if bundle:
            held.setdefault(bundle, set()).add(str(record.get("stage")))
    return held


def load_confirmed(path, max_age, now):
    """The confirmation list's sha256 values, as a set. Stops the run if it can't be trusted."""
    try:
        st = os.stat(path)
        with open(path) as f:
            first = f.readline()
            digests = {line.strip() for line in f}
    except OSError as e:
        sys.exit(f"error: the scan confirmation list {path} is unreadable ({e}); nothing deleted")
    if not first.startswith("# "):
        sys.exit(f"error: {path} is not a scan confirmation list; nothing deleted")
    try:
        header = json.loads(first[2:])
        if header["v"] != 1 or header["confirmed"] != len(digests):
            raise ValueError("version or count")
    except (ValueError, KeyError, TypeError) as e:
        sys.exit(f"error: {path} is torn or has an unreadable header ({e}); nothing deleted")
    if now - st.st_mtime > max_age:
        sys.exit(f"error: the scan confirmation list {path} is older than the limit "
                 f"({round((now - st.st_mtime) / 3600, 1)} h); nothing deleted")
    return digests


def bundle_scans(directory, pages_path, size):
    """The manifest's scans for a bundle, each (sha256, bytes, offset, job), after checking
    that they lay out a `pages` of this size. `pages` is not read here: `bundle_unproven`
    has each slice hashed by the time-limited child.

    Returns (scans, None), or (None, why not): no readable manifest, or one that does not
    describe a file of this size end to end.
    """
    try:
        with open(os.path.join(directory, "ocr_bundle.json")) as f:
            manifest = json.load(f)
        scans = [(p["job"]["scan"]["sha256"], p["job"]["scan"]["bytes"], p["offset"], p["job"])
                 for p in manifest["pages"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None, "no readable ocr_bundle.json to name its scans"
    if not scans or not all(isinstance(s, str) and BUNDLE_ID.fullmatch(s) and isinstance(n, int)
                            and isinstance(o, int) and isinstance(job, dict) for s, n, o, job in scans):
        return None, "ocr_bundle.json does not name its scans"
    # The manifest must account for every byte of `pages` exactly once: lengths above zero,
    # each scan starting where the last ended (the bundle contract's layout), so no byte of
    # `pages` goes unhashed and unconfirmed.
    expected = 0
    for _, n, offset, _ in scans:
        if n <= 0 or offset != expected:
            return None, "ocr_bundle.json does not lay its scans out end to end"
        expected += n
    if expected != size:
        return None, "pages is not the size its manifest gives"
    return scans, None


def candidates(root, min_age, now, alive=time.time, after=None, poll=ARCHIVE_MOVE_POLL_SECS):
    """(bundle id, path of its pages, bytes, why not) for each bundle with a pages file, in
    name order, starting past `after` and coming round to it last."""
    held = bundle_stages(root, alive, poll)
    base = os.path.join(root, "bundles")
    names = sorted(os.listdir(base))
    if after:
        names = [name for name in names if name > after] + [name for name in names if name <= after]
    for name in names:
        alive()
        if not BUNDLE_ID.fullmatch(name):
            continue
        directory = os.path.join(base, name)
        path = os.path.join(directory, PAGES)
        try:
            dst = os.lstat(directory)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(dst.st_mode):
            yield name, directory, 0, "bundle directory is not a directory"
            continue
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue  # already freed
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            yield name, path, 0, "pages is not a regular file with one link"
        elif now - st.st_mtime < min_age:
            yield name, path, st.st_size, "pages is newer than the minimum age"
        elif held.get(name, set()) - SUBMITTED:
            yield name, path, st.st_size, "a member is still before submitted"
        else:
            yield name, path, st.st_size, None


def journalled_keeps(path):
    """Bundles an earlier run already journalled as kept, so a timer does not repeat them."""
    seen = set()
    try:
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and str(r.get("action", "")).startswith("kept"):
                    seen.add((r.get("bundle"), r.get("action")))
    except FileNotFoundError:
        pass
    return seen


def own_trees(a):
    """The trees a kept copy must be outside: the hand-off root, and its jobs/ and bundles/,
    which may be links that lead out of it. The child resolves each."""
    return [a.root] + [path for path in (os.path.join(a.root, "jobs"), os.path.join(a.root, "bundles"))
                       if os.path.lexists(path)]


def read_cursor(path, pattern=None):
    """The point the last run ended at (a bundle, or for prune-job-pages a job as its summary's
    `last` names it), or None."""
    try:
        with open(path) as f:
            value = f.read().strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        sys.exit(f"error: --cursor {path} is unreadable ({e}); nothing deleted")
    return value if (pattern or BUNDLE_ID).fullmatch(value) else None


def write_cursor(path, bundle):
    """Puts the bundle in the cursor file, or takes the file away for None."""
    if bundle is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        return
    # A name of its own: a dry run or a second run never shares the temporary file.
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w") as f:
        f.write(bundle + "\n")
    os.replace(temporary, path)


PAGES_DIFFER = "pages differs from its manifest's scans"


def bundle_unproven(a, path, size, entries, alive):
    """Why the bundle's `pages` must stay, or None, and the digests of its scans that have no
    kept-store primary, read now: for each scan the manifest names, its slice of `pages` and a
    kept copy must both hash to the manifest's digest, and the kept copy must be a file this
    step cannot remove. Nothing recorded is trusted here. Every digest is returned when
    `pages` is not, before and after the reads, the one unchanged file that was examined."""
    digests = [sha for sha, _, _, _ in entries]

    def look():
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != size:
            return None
        return st

    def same(one, other):
        return all(getattr(one, name) == getattr(other, name)
                   for name in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"))

    st = look()
    if st is None:
        return NO_PRIMARY, digests
    differs, unproven = False, []
    for sha, n, offset, job in entries:
        alive()
        kept = list(kept_paths({"job": job}, a.kept_root))
        # With no place to look the slice is still read: a `pages` that differs is said to.
        page, copies = scan_digests(a, path, kept, n, own=own_trees(a), offset=offset)
        if isinstance(page, dict) and (page.get("dev"), page.get("ino")) == (st.st_dev, st.st_ino) \
                and (page.get("bytes"), page.get("sha256")) != (n, sha):
            differs = True
        elif page != {"dev": st.st_dev, "ino": st.st_ino, "bytes": n, "sha256": sha}:
            unproven.append(sha)  # the reader gave nothing, or read another file
        # The same inode as `pages` is not a second copy, whatever path led to it.
        elif not any(copy.get("sha256") == sha and copy.get("bytes") == n
                     and (copy.get("dev"), copy.get("ino")) != (st.st_dev, st.st_ino) for copy in copies):
            unproven.append(sha)
    # Bytes written to `pages` while it was read were hashed by no one: it is looked at again.
    after = look()
    if after is None or not same(st, after):
        return NO_PRIMARY, digests
    if differs:
        return PAGES_DIFFER, []
    return (NO_PRIMARY, unproven) if unproven else (None, [])


def prune_bundles(a):
    now = time.time()
    totals = {"bundles": 0, "bytes": 0, "kept": {}, "stopped": None, "checked": 0}
    confirmed = load_confirmed(a.confirmed, a.max_confirmed_age_hours * 3600, now)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    with contextlib.ExitStack() as stack:
        journal, seen = None, set()
        alive = time.time  # nothing watches a dry run
        # Well inside the watchdog's limit, however short that is.
        poll = min(ARCHIVE_MOVE_POLL_SECS, a.stall_secs / 4)
        if a.delete:
            alive = stack.enter_context(watched(a.stall_secs, "prune-bundles"))
            seen = journalled_keeps(a.journal)
            journal = stack.enter_context(open(a.journal, "a"))
            alive()
            try:
                # Held until the run ends: two runs that delete never work at once.
                fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                sys.exit(f"error: another run holds {a.journal}; nothing deleted")

        def keep_once(bundle, size, action, **more):
            if journal and (bundle, action) not in seen:
                journal_line(journal, dict({"time": stamp, "commit": a.commit, "bundle": bundle,
                                            "file": PAGES, "bytes": size, "action": action}, **more))
                seen.add((bundle, action))

        after = read_cursor(a.cursor) if a.cursor else None
        moves = bool(a.cursor and a.delete)
        for bundle, path, size, why in candidates(a.root, a.min_age_hours * 3600, now, alive, after, poll):
            alive()
            entries = None
            if not why:
                if moves:
                    # Before anything of the bundle is read: a run that is killed over it
                    # starts past it next time, and comes round to it after the others.
                    before, after = after, bundle
                    write_cursor(a.cursor, bundle)
                # After the cheap checks, so only a bundle otherwise ready to go reads its pages.
                entries, why = bundle_scans(os.path.dirname(path), path, size)
                if entries is not None:
                    scans = {sha for sha, _, _, _ in entries}
                    have = scans & confirmed
                    if have != scans:
                        why = "no other copy of a scan"
                        keep_once(bundle, size, "kept: no other copy", scans=len(scans),
                                  unconfirmed=len(scans - have), unconfirmed_sha256=sorted(scans - have))
                else:
                    keep_once(bundle, size, "kept: " + why)
            if why:
                totals["kept"][why] = totals["kept"].get(why, 0) + 1
                continue
            # Before the kept store is read: a bundle past the bound costs no read.
            if totals["bundles"] >= a.max_bundles or totals["bytes"] + size > a.max_bytes \
                    or totals["checked"] >= a.max_checks:
                totals["stopped"] = "bound reached"
                if moves:
                    write_cursor(a.cursor, before)  # not read: the next run starts with it
                break
            totals["checked"] += 1
            # Last, and at delete time: the only test that reads the kept copies.
            try:
                why, unproven = bundle_unproven(a, path, size, entries, alive)
            except KeptStoreSilent:
                # This bundle's pages stay, and so do every later one's.
                totals["stopped"] = "kept store did not answer"
                break
            if why == NO_PRIMARY:
                keep_once(bundle, size, NO_PRIMARY, scans=len(entries), unproven=len(unproven),
                          unproven_sha256=sorted(set(unproven)))
            elif why:
                keep_once(bundle, size, "kept: " + why)
            if why:
                totals["kept"][why] = totals["kept"].get(why, 0) + 1
                continue
            record = {"time": stamp, "commit": a.commit, "bundle": bundle, "file": PAGES,
                      "bytes": size}
            if a.delete:
                journal_line(journal, dict(record, action="deleting"))
                try:
                    os.unlink(path)
                except OSError as e:
                    # This bundle was not freed and is counted nowhere. The ones freed before
                    # it are: the run ends here with its summary.
                    journal_line(journal, dict(record, action="unlink failed", error=str(e)))
                    totals["stopped"] = "unlink failed"
                    break
                journal_line(journal, dict(record, action="deleted"))
            totals["bundles"] += 1
            totals["bytes"] += size
    summary = {"time": stamp, "step": "prune-bundles", "deleted": bool(a.delete),
               "bundles": totals["bundles"], "gib": round(totals["bytes"] / 2**30, 2),
               "kept": totals["kept"], "stopped": totals["stopped"], "checked": totals["checked"]}
    print(json.dumps(summary, sort_keys=True))
    return 1 if totals["stopped"] in STOPPED_FAILURES else 0


# --- prune-job-pages -------------------------------------------------------------------------

PAGE = "page"
BATCH_NAME = re.compile(r"[0-9]{4}")
PAGE_SLUG = re.compile(r"(?P<lccn>[A-Za-z0-9]+)/(?P<date>\d{4}-\d{2}-\d{2})/ed-(?P<ed>\d+)/seq-(?P<seq>\d+)")
SAFE = re.compile(r"[A-Za-z0-9_-]+")
STAMP = re.compile(r"\d{8}T\d{6}\d{6}Z")
KEPT_SETS = ("keep", "buffer")
# The locks `archive_history.py bridge --apply` holds besides <root>/.lock (DEFAULT_BRIDGE_LOCKS).
DEFAULT_STEP_LOCKS = ("/run/usnm-boinc-step.lock", "/run/usnm-boinc-handoff.lock")
LOCK_RETRY_SECS = 5
# Times how long prune-job-pages has held the locks (--max-hold-secs); tests replace it.
hold_clock = time.monotonic
NO_PRIMARY = "kept: no confirmed primary"
# A run that stops for one of these exits 1.
STOPPED_FAILURES = ("kept store did not answer", "unlink failed")
LIVE = "live"
CURSOR = re.compile(r"(live|[0-9]{4})/([0-9a-f]{64})")


# What a run reserves under --max-hold-secs besides one kept-store read: ending a reader that
# did not answer, the summary and the cursor.
HOLD_SLACK_SECS = 10.0
CHECKPOINT_SECS = 15.0


def cursor_key(place, job):
    """Orders a (place, job) as job_dirs yields them: the live jobs, then each batch."""
    return ("" if place == LIVE else place, job)
MAX_RECORD_BYTES = 4 << 20


@contextlib.contextmanager
def flocked(paths, existing, wait_secs, hold_limit=0.0, step=""):
    """A non-blocking exclusive flock on every path, tried again until wait_secs have passed.
    A try that finds one held lets go of those it took. The path in `existing` is never
    created: its absence means it is not the lock its holder uses. Yields the time.monotonic()
    at which this try took its first lock: the locks are held from then. With hold_limit, a
    watchdog started at that first lock ends the run when the locks have been held that long,
    whatever it is doing (opening the later locks too); a try that lets go stops it."""
    deadline = time.monotonic() + wait_secs
    while True:
        with contextlib.ExitStack() as stack:
            busy, taken = None, None
            for path in paths:
                if path == existing and not os.path.isfile(path):
                    sys.exit(f"error: {path} is missing: its holder would have created it; nothing deleted")
                handle = stack.enter_context(open(path, "a"))
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    busy = path
                    break
                stack.callback(fcntl.flock, handle, fcntl.LOCK_UN)
                if taken is None:
                    taken = time.monotonic()
                    if hold_limit:
                        # Entered after the unlock callback: it stops before the lock goes.
                        stack.enter_context(watched(hold_limit, step, " while it held the locks",
                                                    taken + hold_limit))
            if busy is None:
                yield taken
                return
        if time.monotonic() >= deadline:
            sys.exit(f"error: {busy} is locked: a controller tick or bridge step is running; nothing deleted")
        time.sleep(min(LOCK_RETRY_SECS, max(0.0, deadline - time.monotonic())))


def read_record(path):
    """A job record (an object with a stage and a job), or None when there is no usable one."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RECORD_BYTES:
            return None, None
        with open(path) as f:
            record = json.load(f)
    except (OSError, ValueError):
        return None, None
    if not isinstance(record, dict) or not isinstance(record.get("stage"), str) \
            or not isinstance(record.get("job"), dict):
        return None, None
    return record, st


ROOT_FILESYSTEM = "/"


def check_archives(a):
    """Ends the run unless every archive is there and, as archive-report.sh requires, not on the
    root filesystem: an archive that is not mounted leaves its mount point, and a `batches`
    left under it would hide the unfinished plans and the archived dispatch records."""
    for option, path in [("--archive", a.archive)] + [("--dispatch-archive", path) for path in a.dispatch_archive]:
        base = os.path.join(path, "batches")
        if os.path.islink(base) or not os.path.isdir(base):
            sys.exit(f"error: {option} {path} holds no batches/ directory: is it mounted? nothing deleted")
        try:
            on_root = os.stat(path).st_dev == os.stat(ROOT_FILESYSTEM).st_dev
        except OSError as e:
            sys.exit(f"error: {option} {path} cannot be looked up ({e}); nothing deleted")
        if on_root and not a.allow_root_device:
            sys.exit(f"error: {option} {path} is on the root filesystem: is it mounted? nothing deleted "
                     "(--allow-root-device when the archive is kept there)")


def batch_dirs(archive):
    base = os.path.join(archive, "batches")
    if os.path.islink(base) or not os.path.isdir(base):
        # An archive that is not mounted leaves its empty mount point: no plan could be read.
        sys.exit(f"error: {base} is not a directory: is the archive mounted? nothing deleted")
    batches = [os.path.join(base, name) for name in sorted(os.listdir(base)) if BATCH_NAME.fullmatch(name)]
    for batch in batches:
        # archive_history.py follows a link here, so its plan may be live: not one to pass over.
        if os.path.islink(batch) or not os.path.isdir(batch):
            sys.exit(f"error: {batch} is a link or not a directory; nothing deleted")
    return batches


# What stage_scans.py and the receive step leave at the top of the scan staging tree, whose
# keep/ is pruned after four days: a copy there is not a kept copy.
STAGE_MARKS = (".stage-scans.lock", ".stage-scans.pruned")


def staged(path):
    """Whether the resolved path is the scan staging tree or anything inside it. A mark that
    cannot be looked up, for a reason other than not being there, stops the caller: the tree
    is not known to be the kept store."""
    while True:
        if any(file_look(os.path.join(path, mark)) is not None for mark in STAGE_MARKS):
            return True
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent


FINISHED = {}  # batch -> (what its three files looked like, whether its bridge step is complete)


def bridge_finished(batch):
    """Whether the batch's bridge step is complete, judged as `archive_history.py bridge --apply`
    judges its receipt: complete, and of this batch, its manifest and its plan. False with no
    receipt; a receipt that fails this stops the run, since its plan may still be live."""
    receipt_path = os.path.join(batch, "receipts", "bridge.json")
    # The run reads every batch once before it takes the locks, and under them reads again only
    # a batch whose files changed since: the locks are not held for a walk of the whole archive.
    look = [file_look(path) for path in
            (receipt_path, os.path.join(batch, "manifest.json"), os.path.join(batch, "bridge-plan.json"))]
    if FINISHED.get(batch, (None,))[0] == look:
        return FINISHED[batch][1]
    FINISHED[batch] = (look, look[0] is not None and _bridge_finished(batch, receipt_path))
    return FINISHED[batch][1]


def file_look(path):
    """What the file looks like now, or None when no file has this name. Any other failure to
    look (an I/O error, no permission) stops the run: a file that cannot be seen is not absent,
    and an unfinished plan read as absent would let a job it names be freed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        sys.exit(f"error: {path} cannot be looked up ({e}); nothing deleted")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _bridge_finished(batch, receipt_path):
    try:
        with open(receipt_path) as f:
            receipt = json.load(f)
        digests = []
        for name in ("manifest.json", "bridge-plan.json"):
            with open(os.path.join(batch, name), "rb") as f:
                digests.append(file_sha256(f.fileno()))
        if not isinstance(receipt, dict) or receipt.get("complete") is not True \
                or receipt.get("step") != "bridge" or receipt.get("batch") != os.path.basename(batch) \
                or [receipt.get("manifest_sha256"), receipt.get("plan_sha256")] != digests:
            raise ValueError("it is not the complete receipt of this batch's manifest and plan")
    except (OSError, ValueError) as e:
        sys.exit(f"error: {receipt_path} is not usable ({e}); nothing deleted")
    return True


PLANNED = {}  # batch -> (what its unfinished plan looked like, the jobs it names)


def plan_look(batch):
    return file_look(os.path.join(batch, "bridge-plan.json"))


def unfinished_batch_jobs(archive):
    """The jobs of every archive batch whose bridge step planned and did not finish."""
    jobs = set()
    for batch in batch_dirs(archive):
        if batch in PLANNED and bridge_finished(batch) is False and PLANNED[batch][0] == plan_look(batch):
            jobs.update(PLANNED[batch][1])
            continue
        plan = os.path.join(batch, "bridge-plan.json")
        if bridge_finished(batch) or plan_look(batch) is None:
            continue
        try:
            with open(plan) as f:
                planned = json.load(f)["jobs"]
            if not isinstance(planned, dict):
                raise ValueError("jobs is not an object")
        except (OSError, ValueError, KeyError, TypeError) as e:
            sys.exit(f"error: {plan} is unreadable ({e}); nothing deleted")
        PLANNED[batch] = (plan_look(batch), set(planned))
        jobs.update(planned)
    return jobs


def job_dirs(a, after=None):
    """(place, job id, its directory, where its dispatch record may be) for the live jobs
    (place `live`), then the archived ones of each batch whose bridge step is complete (place:
    the batch's number), in an order that --resume-after can name a point in. With `after` (a
    cursor_key), the places wholly before it are not listed: a resumed run does not walk them
    again while it holds the locks."""
    live = os.path.join(a.root, "jobs")
    if after is None or after[0] == "":
        for name in sorted(os.listdir(live)):
            if BUNDLE_ID.fullmatch(name):
                yield LIVE, name, os.path.join(live, name), [os.path.join(a.dispatch_jobs, name, "record.json")]
    for batch in batch_dirs(a.archive):
        if after is not None and os.path.basename(batch) < after[0]:
            continue
        if not bridge_finished(batch):
            continue
        jobs = os.path.join(batch, "bridge", "jobs")
        if os.path.islink(jobs) or not os.path.isdir(jobs):
            continue
        number = os.path.basename(batch)
        for name in sorted(os.listdir(jobs)):
            if BUNDLE_ID.fullmatch(name):
                # The record archived with this batch first: the live one may be a later
                # dispatch of the same job.
                yield number, name, os.path.join(jobs, name), [
                    os.path.join(root, "batches", number, "handoff", "dispatch", "jobs", name, "record.json")
                    for root in [a.archive] + a.dispatch_archive] + [
                    os.path.join(a.dispatch_jobs, name, "record.json")]


def stamp_time(record):
    """The journal's stamp (`%Y%m%dT%H%M%S%6fZ`, UTC) as a time, or None."""
    stamp = record.get("stamp")
    if not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
        return None
    try:
        return calendar.timegm(time.strptime(stamp[:15], "%Y%m%dT%H%M%S"))
    except ValueError:
        return None


def examine(a, job, directory, dispatch_paths, unfinished, confirmed, now, archived=None):
    """(lstat of the page, the record's scan digest, None) for a page every recorded condition
    lets go, else (lstat or None, None, why it is kept). (None, None, None): no page here."""
    path = os.path.join(directory, PAGE)
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return None, None, "job directory is not a directory"
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None, None  # already freed, or moved by the archive
    if not stat.S_ISREG(st.st_mode):
        return None, None, "page is not a regular file"
    record, record_st = read_record(os.path.join(directory, "record.json"))
    if record is None or record["job"].get("id") != job:
        return st, None, "no readable journal for this job"
    if record["stage"] != "submitted":
        return st, None, f"journal stage is {record['stage']}"
    if record.get("held") is not None:
        return st, None, "held"
    dispatch = dispatch_mtime = None
    for candidate in dispatch_paths:
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            # A link that leads nowhere reads as absent, and the record behind it is not known:
            # no later candidate and no archived record stands in for it.
            if os.path.islink(candidate) or os.path.islink(os.path.dirname(candidate)):
                return st, None, "dispatch record is unreadable"
            continue
        except OSError:
            # Not known to be absent: a later candidate must not stand in for this record.
            return st, None, "dispatch record is unreadable"
        dispatch, dispatch_st = read_record(candidate)
        if dispatch is None or dispatch["job"].get("id") != job:
            return st, None, "dispatch record is unreadable"
        dispatch_mtime = dispatch_st.st_mtime
        break
    if dispatch is None and archived is not None:
        # A live job whose dispatch record the controller's archive step has moved to a batch.
        dispatch, dispatch_mtime, why = archived_dispatch(job, archived(job))
        if why:
            return st, None, why
    if dispatch is None:
        return st, None, "no dispatch record"
    if not same_dispatch(record, dispatch):
        return st, None, "dispatch record is of another dispatch"
    if dispatch["stage"] != "published":
        return st, None, f"dispatch record is {dispatch['stage']}"
    if dispatch.get("held") is not None:
        return st, None, "held"
    stamped = stamp_time(record)
    if stamped is None:
        return st, None, "journal has no readable stamp"
    if now - max(stamped, record_st.st_mtime, dispatch_mtime, st.st_mtime) < a.min_age_days * 86400:
        return st, None, "newer than the minimum age"
    if job in unfinished:
        return st, None, "in an unfinished archive batch"
    scan = record["job"].get("scan")
    sha, size = (scan.get("sha256"), scan.get("bytes")) if isinstance(scan, dict) else (None, None)
    if not isinstance(sha, str) or not BUNDLE_ID.fullmatch(sha) or size != st.st_size:
        return st, None, "page is not the scan its journal names"
    if sha not in confirmed:
        return st, None, NO_PRIMARY
    return st, sha, None


RECORDS_DISAGREE = "archived dispatch records disagree"


def archived_dispatch(job, paths):
    """(the record, the newest modification time of its copies, None) for a job whose archived
    dispatch record is at each of `paths`, (None, None, None) for no path, else (None, None, why
    the page is kept). Every copy is read: one that is not there or cannot be read keeps the
    page, and so do copies that are not the same record, since nothing says which one counts."""
    found = mtime = None
    for path in paths:
        record, record_st = read_record(path)
        if record is None or record["job"].get("id") != job:
            return None, None, "dispatch record is unreadable"
        if found is not None and record != found:
            return None, None, RECORDS_DISAGREE
        found, mtime = record, max(mtime or 0, record_st.st_mtime)
    return found, mtime, None


class ArchivedDispatch:
    """Where the archived dispatch record of each live job is: every
    batches/NNNN/handoff/dispatch/jobs/<id>/record.json under --archive and each
    --dispatch-archive, as `archive_history.py dispatch` writes them. `listed` reads one
    listing per batch, not one lookup per job and batch, and holds only the live jobs' ids. It
    is called before the locks are taken and again under them, when it lists only the newest
    batch it knew and those made since: the archive step adds records to no older batch.
    That step does not hold the bridge's locks, so each time a job's record is asked for, the
    batches/ directory and the newest batch's records directory of every archive are looked up,
    and a change in either lists the newest batches again before the answer is given: a copy
    the archive step made before it took the live record away is then among those read."""

    def __init__(self, a):
        self.a, self.index, self.newest, self.used, self.seen, self.alive = a, None, {}, 0, None, time.time

    def look(self):
        """What the directories a new archived record must change look like now."""
        seen = []
        for root in dict.fromkeys([self.a.archive] + self.a.dispatch_archive):
            base = os.path.join(root, "batches")
            for path in (base, os.path.join(base, self.newest.get(root, ""), "handoff", "dispatch", "jobs")):
                try:
                    st = os.stat(path)
                    seen.append((st.st_dev, st.st_ino, st.st_mtime_ns))
                except FileNotFoundError:
                    seen.append(None)
                except OSError as e:
                    sys.exit(f"error: {path} cannot be looked up ({e}); no page deleted after this")
        return seen

    def __call__(self, job):
        if self.look() != self.seen:
            self.listed(self.alive)
        paths = sorted(self.index.get(job, ()))
        self.used += bool(paths)
        return paths

    def listed(self, alive):
        live = {name for name in os.listdir(os.path.join(self.a.root, "jobs")) if BUNDLE_ID.fullmatch(name)}
        again, self.index, self.alive = self.index is not None, self.index or {}, alive
        # Before the listing: a change made while it runs shows in the next look.
        seen = self.look() if again else None
        before = dict(self.newest)
        for root in dict.fromkeys([self.a.archive] + self.a.dispatch_archive):
            batches = batch_dirs(root)
            for batch in batches:
                if again and os.path.basename(batch) < self.newest.get(root, ""):
                    continue
                alive()
                jobs = os.path.join(batch, "handoff", "dispatch", "jobs")
                try:
                    names = os.listdir(jobs)
                except FileNotFoundError:
                    # A batch with no dispatch records here, as in the bridge's archive. A link
                    # that leads nowhere is not that: the records behind it are not known.
                    for part in (os.path.dirname(os.path.dirname(jobs)), os.path.dirname(jobs), jobs):
                        if os.path.islink(part):
                            sys.exit(f"error: {part} is a link that leads nowhere; no page deleted after this")
                    continue
                except OSError as e:
                    # Not known to be empty: a record it holds could disagree with another batch's.
                    sys.exit(f"error: {jobs} cannot be listed ({e}); no page deleted after this")
                for name in live.intersection(names):
                    self.index.setdefault(name, set()).add(os.path.join(jobs, name, "record.json"))
            if batches:
                self.newest[root] = os.path.basename(batches[-1])
        # A first listing, or one that found a newer batch, looked at other directories than the
        # next look will: the next record asked for lists the newest batches once more.
        self.seen = seen if again and before == self.newest else None


def same_dispatch(record, dispatch):
    """Whether the dispatch record is of the dispatch the bridge's journal is of: the same plan
    (both name one, as a string) and the same queue message, whole. A job id does not cover the
    message's `queued_at`, so a later message for the same page and plan has the same id."""
    plan = record.get("plan")
    if not isinstance(plan, str) or not plan or dispatch.get("plan") != plan:
        return False
    mine, other = record["job"].get("message"), dispatch["job"].get("message")
    return isinstance(mine, dict) and isinstance(mine.get("page"), str) and mine == other


def kept_paths(record, roots):
    """Where the kept store can hold the job's scan, as scan_confirm.py lays it out."""
    message = record["job"].get("message")
    if not isinstance(message, dict):
        return
    m = PAGE_SLUG.fullmatch(str(message.get("page")))
    batch = message.get("batch")
    if not m or not isinstance(batch, str) or not SAFE.fullmatch(batch):
        return
    for root in roots:
        for set_ in KEPT_SETS:
            for ext in ("jp2", "jpg"):
                yield os.path.join(root, set_, batch, m["lccn"], m["date"], m["ed"], f"{m['seq']}.{ext}")


def file_sha256(fd):
    digest = hashlib.sha256()
    while True:
        block = os.read(fd, 1 << 20)
        if not block:
            return digest.hexdigest()
        digest.update(block)


def slice_sha256(fd, offset, size):
    """(bytes read, their sha256) for up to `size` bytes of the file from `offset`."""
    os.lseek(fd, offset, os.SEEK_SET)
    digest, left = hashlib.sha256(), size
    while left:
        block = os.read(fd, min(left, 1 << 20))
        if not block:
            break
        digest.update(block)
        left -= len(block)
    return size - left, digest.hexdigest()


def inside(path, directory):
    return os.path.commonpath([path, directory]) == directory


def primary_confirmed(a, directory, st, sha):
    """True only when, read now, a kept-store copy and the page both hash to `sha`, and the kept
    copy is a file this step cannot remove. Nothing recorded is trusted here."""
    record, _ = read_record(os.path.join(directory, "record.json"))
    if record is None:
        return False
    candidates = list(kept_paths(record, a.kept_root))
    if not candidates:
        return False
    page, copies = scan_digests(a, os.path.join(directory, PAGE), candidates, st.st_size)
    if page != {"dev": st.st_dev, "ino": st.st_ino, "bytes": st.st_size, "sha256": sha}:
        return False
    # The same inode as the page is not a second copy, whatever path led to it (a link to the
    # page, another name for its directory, a hard link): the page stays.
    return any(copy.get("sha256") == sha and copy.get("bytes") == st.st_size
               and (copy.get("dev"), copy.get("ino")) != (st.st_dev, st.st_ino)
               for copy in copies)


class KeptStoreSilent(Exception):
    """The page or the kept store did not answer within --kept-read-secs."""


# -I, as handoff-retention.sh runs this script: no PYTHONPATH, no user site, no script directory.
KEPT_READER = [sys.executable, "-I", os.path.abspath(__file__), "kept-digest"]
KEPT_CHECKER = KEPT_READER[:-1] + ["kept-check"]


def scan_digests(a, page, candidates, size, own=None, offset=None, within=()):
    """What `kept-digest` finds at the page and at the candidate paths: (the page, the kept
    copies). With `offset` the scan is the `size` bytes of the page file from there (a bundle's
    `pages`). `own` names the trees a kept copy must be outside (default: --root and --archive),
    and `within` the trees one of which it must be inside (default: anywhere). Both scans are read, and every look at the kept store is made (resolving the path,
    opening and reading the file), in a child process with a time limit: an archive or a kept
    store that stops answering must not hold this run, and so the bridge's locks, open. The
    child does not inherit the lock files."""
    argv = KEPT_READER + ["--bytes", str(size), "--page", page]
    if offset is not None:
        argv += ["--offset", str(offset)]
    for mine in own_trees(a) + [a.archive] if own is None else own:
        argv += ["--own", mine]
    for store in within:
        argv += ["--within", store]
    for candidate in candidates:
        argv += ["--candidate", candidate]
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, close_fds=True)
    try:
        out, _ = child.communicate(timeout=a.kept_read_secs)
    except subprocess.TimeoutExpired:
        child.kill()
        child.stdout.close()
        # A child stuck in the kernel may not die: give it a moment, then leave it.
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1)
        raise KeptStoreSilent() from None
    if child.returncode != 0:
        return None, []
    try:
        found = json.loads(out)
        page, copies = found["page"], found["copies"]
    except (ValueError, KeyError, TypeError):
        return None, []
    return page, [c for c in copies if isinstance(c, dict)] if isinstance(copies, list) else []


def kept_digest(a):
    """The child of `scan_digests`: one line with the device, inode, size and sha256 of the page
    (null when it is not a regular file that can be read) and of each candidate that is a
    regular file of the wanted size outside --own and the staging tree. With --offset the page
    is --bytes of the file from there, and `bytes` is how many of them could be read."""
    page = None
    try:
        fd = os.open(a.page, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and a.offset is None:
                page = {"dev": st.st_dev, "ino": st.st_ino, "bytes": st.st_size, "sha256": file_sha256(fd)}
            elif stat.S_ISREG(st.st_mode):
                count, sha = slice_sha256(fd, a.offset, a.bytes)
                page = {"dev": st.st_dev, "ino": st.st_ino, "bytes": count, "sha256": sha}
        finally:
            os.close(fd)
    except OSError:
        pass
    own = [os.path.realpath(path, strict=True) for path in a.own]
    within = [os.path.realpath(path, strict=True) for path in a.within]
    copies = []
    for candidate in a.candidate:
        try:
            # strict: a link that cannot be read is not taken for a plain name.
            real = os.path.realpath(candidate, strict=True)
            # A kept copy under the hand-off root or the archive is the page, or a link this
            # step could remove: it is not a primary.
            if any(inside(real, mine) for mine in own) or staged(os.path.dirname(real)):
                continue
            if within and not any(inside(real, store) for store in within):
                continue
            # Non-blocking: a named pipe here must not hold the read open.
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_size == a.bytes:
                copies.append({"dev": st.st_dev, "ino": st.st_ino, "bytes": st.st_size,
                               "sha256": file_sha256(fd)})
        except OSError:
            continue
        finally:
            os.close(fd)
    print(json.dumps({"page": page, "copies": copies}))
    return 0


# Ends the run (SIGKILL, which also ends a read that a dead network mount holds) when it has
# not said it is alive for the given time, or when it has run for the limit (0: none), and
# ends itself when the run ends. A killed run's locks are released with it.
WATCHDOG = [sys.executable, "-I", "-c", """
import os, select, signal, sys, time
pid, secs, step, held = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4]
# The limit's end on time.monotonic(), which is the same clock in every process on the host:
# the run's own start, not this process's.
end = float(sys.argv[5]) if len(sys.argv) > 5 and float(sys.argv[5]) else None
why = "did nothing for %g s" % secs
while True:
    if end is not None and time.monotonic() >= end:
        # Every time round: heartbeats that keep coming must not put the limit off.
        why = "reached its time limit"
        break
    wait = secs if end is None else min(secs, max(0.0, end - time.monotonic()))
    if not select.select([0], [], [], wait)[0]:
        if end is not None and time.monotonic() >= end:
            why = "reached its time limit"
        break
    if not os.read(0, 4096):
        sys.exit(0)
os.kill(pid, signal.SIGKILL)  # first: a message that cannot be written must not stop this
try:
    sys.stderr.write("error: %s %s%s: ended\\n" % (step, why, held))
    sys.stderr.flush()
except Exception:
    pass
os._exit(1)
"""]


@contextlib.contextmanager
def watched(secs, step, held="", until=0.0):
    """Yields the call that tells the watchdog the run is alive. The run reads the hand-off
    root and, for prune-job-pages, the archive while it holds the bridge's locks, and a read
    on a mount that stops answering has no time limit of its own."""
    dog = subprocess.Popen(WATCHDOG + [str(os.getpid()), str(secs), step, held, repr(until)],
                           stdin=subprocess.PIPE, close_fds=True)
    try:
        yield lambda: os.write(dog.stdin.fileno(), b".")
    finally:
        dog.stdin.close()
        dog.wait()


def prune_job_pages(a):
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    totals = {"pages": 0, "bytes": 0, "bytes_freed": 0, "still_linked": 0, "kept": {}, "stopped": None,
              "checked": 0, "examined": 0, "last": a.resume_after}
    confirmed = load_confirmed(a.confirmed, a.max_confirmed_age_hours * 3600, now)
    locks = list(a.lock_file or DEFAULT_STEP_LOCKS) + [os.path.join(a.root, ".lock")]
    archived = ArchivedDispatch(a)
    cursor_error = None

    def starts_live():
        return not a.resume_after or a.resume_after.startswith(LIVE)

    with contextlib.ExitStack() as stack:
        journal = None
        alive = time.time  # a dry run holds no lock: nothing watches it
        held_since = None  # when the locks were taken: a dry run holds none
        if a.cursor:
            # A first look, to know whether this run reads live jobs. Read again under the locks.
            a.resume_after = read_cursor(a.cursor, CURSOR)
        if a.delete:
            # Before the locks: read every batch's receipt, manifest and plan once, and list the
            # archived dispatch records, so that the locks are not held for a walk of every batch.
            unfinished_batch_jobs(a.archive)
            # With --cursor too: another run can take the file away before the locks are held.
            if a.cursor or starts_live():
                with watched(a.stall_secs, "prune-job-pages", " while it listed the archived batches") as listing:
                    archived.listed(listing)
            # Past --max-hold-secs from the first lock, flocked's watchdog ends the run, whatever
            # read it is in: the checks below stop it before then when they can.
            taken = stack.enter_context(flocked(locks, locks[-1], a.lock_wait_mins * 60,
                                                a.max_hold_secs, "prune-job-pages"))
            if taken is None:
                taken = time.monotonic()
            # From the first lock: opening the later ones took time under it.
            held_since = hold_clock() - (time.monotonic() - taken)
            alive = stack.enter_context(watched(a.stall_secs, "prune-job-pages", " while it held the locks"))
            check_archives(a)
            journal = stack.enter_context(open(a.journal, "a"))
            alive()
            if a.cursor:
                # Under the locks: another run with this file has written where it stopped.
                a.resume_after = read_cursor(a.cursor, CURSOR)
        totals["last"] = a.resume_after
        if starts_live():
            # Before any page goes. Under the locks this lists only the newest batches again.
            archived.listed(alive)
        # Read under the locks: the archive's bridge step writes its plan while it holds them.
        unfinished = unfinished_batch_jobs(a.archive)
        unlinked = {}  # (device, inode) -> names a dry run has counted as removed
        after = cursor_key(*CURSOR.fullmatch(a.resume_after).groups()) if a.resume_after else None

        def over_hold():
            # True when one slow kept-store read could take the time the locks are held past
            # --max-hold-secs. A dry run holds no lock.
            return held_since is not None and bool(a.max_hold_secs) \
                and hold_clock() - held_since + a.kept_read_secs + HOLD_SLACK_SECS > a.max_hold_secs

        written, checkpoint = a.resume_after, time.monotonic()
        for place, job, directory, dispatch_paths in job_dirs(a, after):
            alive()
            if a.delete and a.cursor and totals["last"] != written \
                    and time.monotonic() - checkpoint >= CHECKPOINT_SECS:
                # Every job before this one is done: a run the watchdog ends keeps that.
                # Best effort: the write after the loop decides whether the run reports an error.
                with contextlib.suppress(OSError):
                    write_cursor(a.cursor, totals["last"])
                    written = totals["last"]
                checkpoint = time.monotonic()
            # Before the cursor's jobs are skipped too: listing them takes time under the locks.
            # A resumed run starts with this job.
            if over_hold():
                totals["stopped"] = "hold limit reached"
                break
            if after is not None and cursor_key(place, job) <= after:
                continue
            # --max-examined counts every job looked at, whatever came of it: each one's records
            # are read while the locks are held.
            if totals["examined"] >= a.max_examined:
                totals["stopped"] = "bound reached"
                break
            totals["examined"] += 1
            before, totals["last"] = totals["last"], f"{place}/{job}"
            st, sha, why = examine(a, job, directory, dispatch_paths, unfinished, confirmed, now,
                                   archived if place == LIVE else None)
            if st is None and why is None:
                continue
            if why is None:
                # --max-checks counts every page read, kept or freed: the reads are what take
                # the time the locks are held.
                if totals["pages"] >= a.max_jobs or totals["bytes"] + st.st_size > a.max_bytes \
                        or totals["checked"] >= a.max_checks:
                    # This job's page was not read: a resumed run starts with it.
                    totals["stopped"], totals["last"] = "bound reached", before
                    break
                # Again: examine() read this job's records under the locks.
                if over_hold():
                    # This job's page was not read: a resumed run starts with it.
                    totals["stopped"], totals["last"] = "hold limit reached", before
                    break
                totals["checked"] += 1
                # Last, and at delete time: the only test that reads the scans.
                try:
                    if not primary_confirmed(a, directory, st, sha):
                        why = NO_PRIMARY
                except KeptStoreSilent:
                    # This job's page stays, and so does every later one: a resumed run
                    # starts with it.
                    totals["stopped"], totals["last"] = "kept store did not answer", before
                    break
            if why:
                totals["kept"][why] = totals["kept"].get(why, 0) + 1
                continue
            path = os.path.join(directory, PAGE)
            key = (st.st_dev, st.st_ino)
            last_link = st.st_nlink - unlinked.get(key, 0) <= 1
            record = {"time": stamp, "commit": a.commit, "job": job, "path": path, "file": PAGE,
                      "bytes": st.st_size, "sha256": sha, "last_link": last_link}
            if a.delete:
                journal_line(journal, dict(record, action="deleting"))
                try:
                    os.unlink(path)
                except OSError as e:
                    # This page was not freed and is counted nowhere. The pages freed before it
                    # are: the run ends here with its summary, and a resumed run starts with
                    # this job.
                    journal_line(journal, dict(record, action="unlink failed", error=str(e)))
                    totals["stopped"], totals["last"] = "unlink failed", before
                    break
                journal_line(journal, dict(record, action="deleted"))
            else:
                unlinked[key] = unlinked.get(key, 0) + 1
            totals["pages"] += 1
            totals["bytes"] += st.st_size
            if last_link:
                totals["bytes_freed"] += st.st_size
            else:
                totals["still_linked"] += 1
        if a.cursor:
            # While the locks are held, so that a run that waited for them reads it. A stopped
            # run leaves where the next one starts. A run that reached the end takes the file
            # away, so the next one starts again at the first job.
            try:
                write_cursor(a.cursor, totals["last"] if totals["stopped"] else None)
            except OSError as e:
                cursor_error = e
    summary = {"time": stamp, "step": "prune-job-pages", "deleted": bool(a.delete),
               "pages": totals["pages"], "bytes": totals["bytes"], "bytes_freed": totals["bytes_freed"],
               "gib_freed": round(totals["bytes_freed"] / 2**30, 2), "still_linked": totals["still_linked"],
               "kept": totals["kept"], "stopped": totals["stopped"], "checked": totals["checked"],
               "examined": totals["examined"],
               # The live jobs whose dispatch record was looked for in an archived batch and found.
               "dispatch_from_archive": archived.used,
               # With `stopped`: what --resume-after takes to go on past the jobs this run looked at.
               "last": totals["last"]}
    print(json.dumps(summary, sort_keys=True))
    if cursor_error:
        sys.exit(f"error: --cursor {a.cursor} cannot be written ({cursor_error}): the next run needs "
                 f"--resume-after with the summary's `last`")
    if totals["stopped"] == "hold limit reached" and totals["last"] == a.resume_after:
        # Nothing moved: the same run again would stop at the same place.
        print(f"error: --max-hold-secs {a.max_hold_secs:g} ran out before any job was done",
              file=sys.stderr)
        return 1
    return 1 if totals["stopped"] in STOPPED_FAILURES else 0


def check_kept_roots(a):
    """Ends the run unless every --kept-root is a kept store that is there. The looks are made
    by a child (`kept-check`) under --kept-read-secs: a store that stops answering must not
    hold the run, which no watchdog guards yet."""
    argv = list(KEPT_CHECKER)
    for path in a.kept_root:
        argv += ["--kept-root", path]
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, text=True, close_fds=True)
    try:
        _, said = child.communicate(timeout=a.kept_read_secs)
    except subprocess.TimeoutExpired:
        child.kill()
        child.stderr.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1)
        sys.exit(f"error: the kept store did not answer within {a.kept_read_secs:g} s when its "
                 "directories were looked up; nothing deleted")
    if child.returncode != 0:
        sys.exit(said.strip() or "error: the kept store could not be checked; nothing deleted")


def kept_check(a):
    """The child of `check_kept_roots`: one that is not mounted holds neither directory, and
    the staging tree is pruned."""
    for path in a.kept_root:
        if not any(os.path.isdir(os.path.join(path, set_)) for set_ in KEPT_SETS):
            sys.exit(f"error: --kept-root {path} holds neither keep/ nor buffer/: is it mounted? "
                     "nothing deleted")
        try:
            real = os.path.realpath(path, strict=True)
        except OSError as e:
            sys.exit(f"error: --kept-root {path} cannot be resolved ({e}); nothing deleted")
        if staged(real):
            sys.exit(f"error: --kept-root {path} is the scan staging tree, which is pruned: "
                     "name the kept store")
    return 0


def check_numbers(a, more):
    for option, value in more + [("--kept-read-secs", a.kept_read_secs), ("--stall-secs", a.stall_secs),
                                 ("--max-confirmed-age-hours", a.max_confirmed_age_hours)]:
        if not math.isfinite(value) or value < 0:
            sys.exit(f"error: {option} takes a finite number, not {value}")
    if not 0 < a.kept_read_secs < a.stall_secs:
        sys.exit("error: --kept-read-secs is more than 0 and less than --stall-secs")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pb = sub.add_parser("prune-bundles")
    pb.add_argument("--root", required=True, help="the hand-off root: holds jobs/ and bundles/")
    pb.add_argument("--journal", required=True)
    pb.add_argument("--confirmed", required=True,
                    help="scan_confirm.py's list of the scans with another copy")
    pb.add_argument("--min-age-hours", type=float, default=2.0)
    pb.add_argument("--max-confirmed-age-hours", type=float, default=24.0)
    pb.add_argument("--commit", default="unknown")
    pb.add_argument("--delete", action="store_true")
    pb.add_argument("--max-bundles", type=int, default=5000)
    pb.add_argument("--max-bytes", type=int, default=200 * 10**9)
    pb.add_argument("--max-checks", type=int, default=1000,
                    help="stop after reading the kept copies of this many bundles, freed or kept")
    pb.add_argument("--cursor", help="a file that holds the bundle the last --delete run's reads "
                    "reached: the next run starts past it and comes round, so kept bundles do not hold up later ones")
    # Not required by the parser, so that a run without it ends with the message below.
    pb.add_argument("--kept-root", action="append", default=[],
                    help="a kept-store directory holding keep/ and buffer/ (repeat for each); needed")
    pb.add_argument("--kept-read-secs", type=float, default=60.0,
                    help="end the run when the kept store takes longer than this over one scan")
    pb.add_argument("--stall-secs", type=float, default=300.0,
                    help="with --delete, kill the run when it does not move on for this long")
    pj = sub.add_parser("prune-job-pages")
    pj.add_argument("--root", required=True, help="the hand-off root: holds jobs/ and .lock")
    pj.add_argument("--dispatch-jobs", required=True,
                    help="the dispatch root's jobs directory: <id>/record.json for each job")
    pj.add_argument("--archive", required=True,
                    help="the archive directory the bridge step writes: holds batches/NNNN/")
    pj.add_argument("--dispatch-archive", action="append", default=[],
                    help="another archive directory that holds batches/NNNN/handoff/dispatch/jobs (repeat)")
    pj.add_argument("--kept-root", action="append", required=True,
                    help="a kept-store directory holding keep/ and buffer/ (repeat for each)")
    pj.add_argument("--confirmed", required=True,
                    help="scan_confirm.py's list of the scans with another copy")
    pj.add_argument("--journal", required=True)
    pj.add_argument("--min-age-days", type=float, default=14.0)
    pj.add_argument("--max-confirmed-age-hours", type=float, default=24.0)
    pj.add_argument("--lock-file", action="append",
                    help=f"a bridge step lock to hold (default: {', '.join(DEFAULT_STEP_LOCKS)})")
    pj.add_argument("--lock-wait-mins", type=float, default=10.0)
    pj.add_argument("--commit", default="unknown")
    pj.add_argument("--delete", action="store_true")
    pj.add_argument("--max-jobs", type=int, default=2000)
    pj.add_argument("--max-bytes", type=int, default=200 * 10**9)
    pj.add_argument("--max-checks", type=int, default=4000,
                    help="stop after reading this many pages and their kept copies, freed or kept")
    pj.add_argument("--kept-read-secs", type=float, default=60.0,
                    help="end the run when the kept store takes longer than this over one job's scan")
    pj.add_argument("--allow-root-device", action="store_true",
                    help="accept an --archive or --dispatch-archive on the root filesystem")
    pj.add_argument("--stall-secs", type=float, default=300.0,
                    help="with --delete, kill the run when it does not move on to the next job for this long")
    pj.add_argument("--max-hold-secs", type=float, default=240.0,
                    help="with --delete, start no job that a slow kept-store read could take past this "
                         "many seconds of holding the locks (0: no limit)")
    pj.add_argument("--max-examined", type=int, default=50000,
                    help="stop after looking at this many jobs, whatever came of them")
    pj.add_argument("--resume-after", help="go on after this job: the `last` value of a stopped run's summary")
    pj.add_argument("--cursor", help="a file that holds the `last` value of this run when it stops: the next "
                    "run with the same file goes on from there, and a run that reaches the end removes it")
    kd = sub.add_parser("kept-digest", help="internal: the prune steps run it to read the kept store")
    kd.add_argument("--bytes", type=int, required=True)
    kd.add_argument("--offset", type=int)
    kd.add_argument("--page", required=True)
    kd.add_argument("--own", action="append", default=[])
    kd.add_argument("--within", action="append", default=[])
    kd.add_argument("--candidate", action="append", default=[])
    kc = sub.add_parser("kept-check", help="internal: the prune steps run it to look up the kept store")
    kc.add_argument("--kept-root", action="append", default=[])
    a = ap.parse_args(argv)
    if a.cmd == "kept-digest":
        return kept_digest(a)
    if a.cmd == "kept-check":
        return kept_check(a)
    if a.cmd == "prune-job-pages":
        if os.path.islink(a.root) or not os.path.isdir(os.path.join(a.root, "jobs")):
            sys.exit(f"error: {a.root} is not a hand-off root (a real directory with jobs/)")
        for option, path in (("--dispatch-jobs", a.dispatch_jobs), ("--archive", a.archive)):
            if not os.path.isdir(path):
                sys.exit(f"error: {option} {path} is not a directory")
        # Not mounted, a dispatch archive's records would read as absent, and a live record of a
        # later dispatch could stand in for a held or unpublished one archived there.
        check_archives(a)
        check_numbers(a, [("--min-age-days", a.min_age_days), ("--lock-wait-mins", a.lock_wait_mins),
                          ("--max-hold-secs", a.max_hold_secs)])
        if a.delete and a.max_hold_secs and not a.max_hold_secs > a.kept_read_secs + HOLD_SLACK_SECS:
            sys.exit(f"error: --max-hold-secs ({a.max_hold_secs:g}) must be 0 or more than "
                     f"--kept-read-secs ({a.kept_read_secs:g}) + {HOLD_SLACK_SECS:g}")
        check_kept_roots(a)
        if a.cursor and a.resume_after:
            sys.exit("error: --cursor and --resume-after both name where to start: give one")
        if a.resume_after and not CURSOR.fullmatch(a.resume_after):
            sys.exit("error: --resume-after takes the `last` value of a summary (live/<id> or NNNN/<id>)")
        if not a.min_age_days >= 5:
            sys.exit("error: --min-age-days is at least 5 (a spot-check replay can be made up to "
                     "96 hours after its page is published)")
        return prune_job_pages(a)
    if os.path.islink(a.root) or not os.path.isdir(os.path.join(a.root, "jobs")) \
            or not os.path.isdir(os.path.join(a.root, "bundles")):
        sys.exit(f"error: {a.root} is not a hand-off root (a real directory with jobs/ and bundles/)")
    check_numbers(a, [("--min-age-hours", a.min_age_hours)])
    if a.min_age_hours < 0.5:
        sys.exit("error: --min-age-hours is at least 0.5")
    if not a.kept_root:
        sys.exit("error: prune-bundles needs --kept-root, the kept store (a directory holding keep/ "
                 "and buffer/), mounted where this runs: a bundle's pages go only when each scan "
                 "is read there and matches. nothing read or deleted")
    check_kept_roots(a)
    return prune_bundles(a)


if __name__ == "__main__":
    sys.exit(main())
