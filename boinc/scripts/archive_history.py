#!/usr/bin/env python3
"""Archive drained OCR history out of the batch controller's stores, in lockstep (#1483).

With --include-held, a page whose result a held trust scope kept from publication (#835) is
archived too, quarantined result and all, and a small `archived_held` entry stays in the
controller state so a re-claim of its message doesn't start another job. `restore-held` puts
such pages back, exactly as they were, for `collect` to publish once the hold is lifted.

With --include-failed, a page whose job failed for good and was dead-lettered is archived too
(#2725), so that its records leave the BOINC server and stop blocking a new job for the page.

With --include-penn-state, a Penn State page (#1592) whose checked result waits in the job's
`accepted/` directory is archived too, whichever plan exported it. Those `accepted/` files are the
only copy of the reading, so they stay in the hand-off as they are, and the manifest lists them as
`kept_blobs`. `restore-penn-state` puts the rest back beside them.

The controller, the bridge and the BOINC database each cap their history at 10,000 jobs
(docs/boinc/server/batch-scheduler.md#archive-drained-history-1483). This tool moves the oldest
fully published pages' history out of every store, one batch at a time, into a retained
archive directory. Nothing is deleted without a verified copy in the archive first. Every
step is a dry run unless --apply is given, and the dry run only reads.

Three steps, each on the host that holds its stores, in this order for every batch:

  dispatch  On the controller host. Plans the batch (oldest published pages first), then
            archives the pages' controller state (claims, selected, held_since,
            dead_lettered) and then all of their hand-off blobs (dispatch/jobs/<id>/,
            dispatch/quarantine/<id>/ and spool/<id>/). The controller is paused for all of it.
            Three options move most of that time out of the pause; without them nothing changes:
            --pre-copy, with the controller running, copies the blobs of the pages it would plan
            now into <archive>/staging. --apply --short-pause plans again from live state, takes a
            staged copy where it is still the planned blob (ETag, size and sha256) and copies the
            rest as always, then stops once the blobs are deleted, with a marker
            (dispatch-drained.json) and no receipt. --finish, with the controller running again,
            checks the whole batch and writes the receipt. A batch with the marker is only ever
            finished, by --finish or by the next --apply, with or without --short-pause.
  bridge    On the BOINC host. Archives the batch's bridge journals ($HANDOFF_DIR/jobs/<id>)
            and their spool outputs under the project's results/. With --leave-kept-pages, a
            job's `page` (its copy of the scan) is removed and not archived when the kept store
            holds the same bytes, compared at that moment (#2508). With --slice-secs the
            controller may tick meanwhile: the batch is read without the locks, checked again
            under them, and moved a few seconds' worth at a time with the locks let go between.
            `bridge-locks`, also there, only waits until the locks this step's apply takes
            are free, so the controller host can wait for them before it pauses (#2118).
  db        Where the mysql client reaches the BOINC database. Exports, then deletes, the
            batch's finished workunit rows and their result rows.

  restore-held  On the controller host. Uploads an archived batch's held pages' hand-off blobs
            again, then puts their controller state back (the bridge and database steps need
            no undoing: `collect` reads only the hand-off container).

  restore-penn-state  On the controller host. Uploads an archived batch's Penn State records and
            their other hand-off blobs again, after checking that the `accepted/` files that
            stayed are the ones the batch left. No controller state is involved.

  reconcile  On the controller host. Gives back a draining plan's stranded claimed pages (#1685):
            dead-lettered pages, claims without a journal and exported jobs that never reached
            BOINC. Their state entries and hand-off blobs are archived as dispatch archives a
            batch's, once every plan given accepts its journals afterwards (owned_records).
            --kind stranded-retry, alone, gives back reviewed retries journaled under a plan
            that has no claim of their page (#1981): the reserved child that never reached BOINC
            and the failed parents written back beside it. No state entry is involved.
            --expect-left-refusing N lets that kind apply while pages it leaves alone, which
            a plan refused before as well, are still refused afterwards (#2339).

--pre-copy and --finish take no --apply: the first writes only below <archive>/staging, the second
only the receipt of a batch whose blobs are already archived and deleted.

Each step writes an intent file before it changes anything and a receipt when it is done, so
a step stopped half way is resumed by running it again with the same arguments.

Where the hand-off is. dispatch, restore-held and reconcile work on the hand-off container in
Azure, or, since the on-prem move (#1367), on the hand-off root on the BOINC host, which the plan's
controller reads over ssh (`--ssh-reads` in its flags file). --handoff auto (the default) follows
the flags file beside --config (boinc-priority-controller[.PLAN].flags); azure and onprem force
either. On the BOINC host the same operations go through the host's step runner (handoff_ssh.py,
`step_command` in the config): the controller's local lock stands where the container's blob lease
did, and a blob's ETag is the file's identity, size and modification time. The tool needs
handoff_ssh.py beside it there; the bridge step, on the BOINC host, never does.
"""

import argparse
import base64
import collections
import concurrent.futures
import contextlib
import ctypes
import datetime
import email.utils
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path


SCHEMA_VERSION = 1
ID = re.compile(r"[0-9a-f]{64}")
BATCH_NAME = re.compile(r"[0-9]{4}")
CONTAINER = "boinc-handoff"
STORAGE_VERSION = "2023-11-03"
LEASE_BLOB = "scheduler/controller.lock"
JOB_ROOTS = ("dispatch/jobs/", "dispatch/quarantine/", "spool/")
JOB_BLOB = re.compile(r"(?:dispatch/jobs|dispatch/quarantine|spool)/([0-9a-f]{64})/[^/].*")
RECORD_BLOB = re.compile(r"dispatch/jobs/([0-9a-f]{64})/record\.json")
# What import (crates/usnm-boinc/src/lib.rs) says of a Penn State result it has checked and kept
# (#1592), and the files it kept, the last written last.
PENN_STATE_BATCH = "psu_"
PENN_STATE_RESULT = ("text.txt", "layout.xml", "result.json")
# The limits of ResultManifest::matches (crates/usnm-ocr-contract/src/boinc.rs), for result_matches.
MAX_RESULT_TEXT = 512 << 10
MAX_RESULT_LAYOUT = 32 << 20
RFC3339 = re.compile(r"(\d{4}-\d\d-\d\d)[Tt ](\d\d:\d\d:\d\d)(?:\.\d+)?(?:[Zz]|[+-]([01]\d|2[0-3]):[0-5]\d)", re.ASCII)
# Once one Penn State page's result was refused, how many pages past the batch are read with those
# that take the refused ones' places, so that many bad ones in a row don't cost a round trip each.
PENN_STATE_AHEAD = 100
RETRIES_ROOT = "dispatch/retries/"
RETRY_BLOB = re.compile(r"dispatch/retries/([0-9a-f]{64})(\.intent)?\.json")
REQUESTS = 16
DEFAULT_PAGES = 1000
MAX_PAGES = 20000
DEFAULT_MIN_AGE_HOURS = 24
DEFAULT_FAILED_MIN_AGE_HOURS = 168  # a week in which a failed job can still be retried
DEFAULT_GOLD_WAIT_PAGES = 20000
# Why usnm-boinc kept a result whose host had no gold report yet (Trust::refuse_job in
# crates/usnm-boinc/src/trust/gate.rs). Such a page needs no operator once its host has one.
WAITS_FOR_GOLD = re.compile(r"host \d+ has no gold report for \S+ with CER <= \S+ in scope [^/\s]+/\S+")
MAX_RECORD_BYTES = 131072
STAGES = {"prepared", "reserved", "submitting", "submitted", "published", "failed"}
# The bridge's copy of a job stays `submitted` once its result is spooled out; `published` is
# the hand-off's word. Anything earlier means the server has not finished with the job.
DRAINED_SERVER_STAGES = {"submitted", "published", "failed"}
# How the marker begins of a job given up without a workunit (REFUSED_NOTE in usnm-boinc's bundle/spool.rs).
GIVEN_UP_NOTE = b"written by usnm-boinc on the server: its job checks refused the job every time, last because "
GIVEN_UP_END = "; reservation {}; settled as failed without a workunit\n"
STATE_KEYS = ("claims", "selected", "held_since", "dead_lettered")
# Pages archived while held (#835), kept in the controller state (batch_scheduler.QueueFeed).
ARCHIVED_HELD = "archived_held"
UNIT = "usnm-boinc-priority-controller@main"
# The controller host's switch for plans that tick side by side (controller-tick.sh).
SIDE_BY_SIDE_FILE = "/etc/usnm/boinc-priority-controller.side-by-side"
# Blob lease states a new lease can be taken in.
FREE_LEASE_STATES = ("available", "expired", "broken")
# The bridge steps' locks on the BOINC host (boinc/scripts/onprem-step.sh).
DEFAULT_BRIDGE_LOCKS = ("/run/usnm-boinc-step.lock", "/run/usnm-boinc-handoff.lock")
# Other steps (the quality feed's collector and submit, a controller tick) hold the bridge locks
# for minutes; the bridge step waits this long for them (#835), well inside its 60-minute step.
DEFAULT_BRIDGE_LOCK_WAIT_MINS = 30
LOCK_RETRY_SECS = 5
# Steps that share the hand-off lock can overlap for ever, so onprem-step.sh's takers pass a gate
# (<lock>.gate) first. A taker at the gate looks again after this many seconds.
HANDOFF_LOCK = "usnm-boinc-handoff.lock"
GATE_RETRY_SECS = 0.5
# While the gate is held no shared step can start. A holder of the hand-off lock can run for
# minutes, so a waiting taker keeps the gate for this long, then leaves it open for a time. Long
# steps that start in every open spell would starve it, so after GATE_PATIENCE_SECS, or half its
# wait if that is shorter, it keeps the gate until it has the lock.
GATE_HOLD_SECS = 60
GATE_OPEN_SECS = 60
GATE_PATIENCE_SECS = 600
# How long a sliced bridge step (--slice-secs) lets the locks go before each slice, and the
# longest slice: the host's other steps wait a few minutes at most for them. The gap is not shorter
# because the step holds the gate while it waits for the hand-off lock. With a very short one it is
# back at the gate before the next shared step has come, so an export and a collect run one after the
# other. It is not longer because every slice pays for it: at 60 seconds the gaps were the largest
# part of a 5,000-page batch's bridge step (28 December 2026).
DEFAULT_SLICE_GAP_SECS = 20
MAX_SLICE_SECS = 90
# In the directory of the batches: one bridge step at a time, held for the whole step.
BRIDGE_RUN_LOCK = ".bridge.lock"
# Files hashed, copied or moved at a time, each with its own fsyncs. They mostly wait for the disk's
# journal, and files synced side by side share a commit: 8 moved about 4 jobs a second (29 Dec 2026).
FILE_WORKERS = 32
# The dispatch step's jobs copied and then deleted together (job_groups).
GROUP_BLOBS = 6000
GROUP_BYTES = 256 << 20
# dispatch --pre-copy's copies, in the archive directory: blobs/<name>, sha256/<name>.sha256 as in a
# batch, and index/<job>.json, the ETag each of the job's blobs had when it was copied.
STAGING = "staging"
STAGING_PARTS = ("blobs", "sha256", "index")
# Held by --pre-copy, by a dispatch that takes copies from the staging, and by --finish.
STAGING_LOCK = ".staging.lock"
# In a batch whose blobs are all archived and deleted, but whose whole-batch check is still to come.
DRAINED = "dispatch-drained.json"
# The plan is read while the controller ticks, so a read can fail; and how many groups of blobs
# may fail to copy before the pre-copy gives up.
PRE_COPY_PLANS = 3
PRE_COPY_FAILURES = 3
# bridge --leave-kept-pages (#2508). The kept store's layout is scan_confirm.py's, and the rules
# for a kept copy are handoff_retention.py's (kept_paths, kept_digest, primary_confirmed).
PAGE = "page"
PAGE_SLUG = re.compile(r"(?P<lccn>[A-Za-z0-9]+)/(?P<date>\d{4}-\d{2}-\d{2})/ed-(?P<ed>\d+)/seq-(?P<seq>\d+)", re.ASCII)
KEPT_BATCH = re.compile(r"[A-Za-z0-9_-]+")
KEPT_SETS = ("keep", "buffer")
KEPT_ROOT = re.compile(r"/[A-Za-z0-9._/-]{1,200}")
MAX_KEPT_ROOTS = 8
# Where a step's container has its other mounts or its own system files (onprem-step.sh's
# STEP_PATHS): no retry can be given a kept directory there.
STEP_PATHS = re.compile(
    r"^/((project|handoff-state|retry-journal|scans|lake-state|bin|dev|etc|lib|lib64|proc|run|sbin|sys|usr"
    r"|var/opt/azcmagent)(/.*)?|tmp|var|var/opt)?$")
# What stage_scans.py leaves at the top of the scan staging tree, which is pruned after four
# days: a copy there is not a kept copy.
STAGE_MARKS = (".stage-scans.lock", ".stage-scans.pruned")
# One answer from the kept store, and all of a run's answers together: past either, the rest of
# the batch's pages are archived, so a slow store does not hold the step's locks.
KEPT_READ_SECS = 60
KEPT_TOTAL_SECS = 900
# Pages compared with their kept copies at a time, each by a child of its own. One at a time was
# most of a bridge step: every other worker waited for it, slice after slice.
KEPT_READERS = 12
# The same limit in a sliced bridge step, or half a slice if that is less. A slice starts no read
# with less time than this left, so a long limit would leave the end of every slice unused.
SLICED_READ_SECS = 15
SPOOL_FILE = re.compile(
    r"usnm_([0-9a-f]{64})(__file_(result\.json|text\.txt|layout\.xml)|_error|_no_output_files)")
BUNDLE_SPOOL_FILE = re.compile(
    r"usnm_ocrb_([0-9a-f]{64})(__file_(results\.json|texts|layouts)|_error|_no_output_files)")
WORKUNIT = re.compile(r"usnm_(ocrb_)?[0-9a-f]{64}")
DB_CHUNK = 500


class Refused(RuntimeError):
    """The archive can't go on safely; nothing further was changed."""


def require(ok, message):
    if not ok:
        raise Refused(message)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fsync_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path, data):
    """Writes the bytes to a sibling, fsyncs it, then renames it into place: a file under its
    final name is always complete."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial = path.with_name(path.name + ".partial")
    # A .partial left by a crash of an older tool may be a hard link to the file being archived:
    # opening it for writing would truncate the source too.
    partial.unlink(missing_ok=True)
    with open(partial, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, path)
    fsync_dir(path.parent)


def sync_tree(path):
    """Makes everything renamed below `path` durable: one syncfs of its filesystem, or, where there
    is none, an fsync of every directory. A failure raises, so nothing is deleted after it."""
    syncfs = getattr(ctypes.CDLL(None, use_errno=True), "syncfs", None)
    if syncfs is not None:
        fd = os.open(path, os.O_RDONLY)
        try:
            if syncfs(fd) != 0:
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code))
        finally:
            os.close(fd)
        return
    for directory, _, _ in os.walk(path, topdown=False):
        fsync_dir(directory)
    fsync_dir(path.parent)


def copy_atomic(source, path):
    """write_atomic for a file's contents, copied a chunk at a time."""
    partial = path.with_name(path.name + ".partial")
    partial.unlink(missing_ok=True)
    with open(source, "rb") as data, open(partial, "wb") as out:
        shutil.copyfileobj(data, out, 1 << 20)
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, path)
    fsync_dir(path.parent)


def dump(payload):
    return (json.dumps(payload, sort_keys=True, indent=1) + "\n").encode()


def write_json(path, payload):
    write_atomic(path, dump(payload))


def read_json(path):
    require(path.is_file() and not path.is_symlink(), f"{path} must be a regular file, not missing or a symlink")
    return json.loads(path.read_text())


def tree_digest(entries):
    """One digest for a set of archived files: sha256 over their sorted path, size and sha256."""
    lines = "".join(f"{entry['path']}\t{entry['size']}\t{entry['sha256']}\n"
                    for entry in sorted(entries, key=lambda entry: entry["path"]))
    return sha256_bytes(lines.encode())


def archived_entries(root):
    if not root.is_dir():
        return []
    paths = [path for path in sorted(root.rglob("*")) if path.is_file() and not path.name.endswith(".partial")]
    return in_parallel(lambda path: {"path": str(path.relative_to(root)), "size": path.stat().st_size,
                                     "sha256": sha256_file(path)}, paths, FILE_WORKERS)


def emit(payload, stream=None):
    print(json.dumps(payload, sort_keys=True), file=stream or sys.stdout, flush=True)


def progress(message):
    emit({"event": "boinc_archive_progress", "message": message}, sys.stderr)


def lock_event(phase, path, secs, step="archive", plan=""):
    """Lock telemetry (host locking design, stage 0), as onprem-step.sh writes it: one JSON line
    to the host journal (`logger -t usnm-boinc-lock`), or appended to USNM_BOINC_LOCK_LOG (tests).
    USNM_BOINC_LOCK_TELEMETRY=0 turns it off. Never to stdout, whose last line is the step's
    receipt, and best effort: a failing sink never fails the step."""
    if os.environ.get("USNM_BOINC_LOCK_TELEMETRY", "1") == "0":
        return
    line = json.dumps({"event": "boinc_lock", "phase": phase, "lock": Path(path).name,
                       "path": str(path), "mode": "exclusive", "target": "archive", "step": step,
                       "plan": plan or "", "pid": os.getpid(), "secs": round(secs, 3)})
    try:
        log = os.environ.get("USNM_BOINC_LOCK_LOG")
        if log:
            with open(log, "a") as handle:
                handle.write(line + "\n")
        else:
            subprocess.run(["logger", "-t", "usnm-boinc-lock", "--", line], check=False, timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def try_lock(path):
    """An open handle with the exclusive flock on `path`, or None when another holds it."""
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException as error:
        handle.close()
        if isinstance(error, BlockingIOError):
            return None
        raise
    return handle


def unlock(handle):
    fcntl.flock(handle, fcntl.LOCK_UN)
    handle.close()


def queued_lock(path, wait_secs):
    """An open handle with the exclusive flock on `path`, or None when it stays held for wait_secs.
    This queues in the kernel as onprem-step.sh's steps do. Python has no flock with a time limit,
    so flock(1) takes it on this handle, whose lock stays when that process ends. It gets none of
    this process's streams, which it would keep open if this process were stopped meanwhile."""
    handle = open(path, "a")
    try:
        code = subprocess.run(["flock", "-x", "-w", f"{max(0.0, wait_secs):.3f}", str(handle.fileno())],
                              pass_fds=[handle.fileno()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False).returncode
        require(code in (0, 1), f"flock on {path} failed with exit code {code}")
    except BaseException:
        handle.close()
        raise
    if code == 0:
        return handle
    handle.close()
    return None


@contextlib.contextmanager
def flocked(paths, existing=(), wait_secs=0, step="archive", plan="", gated=False):
    """Holds a non-blocking exclusive flock on every path: a running holder makes this refuse.
    With wait_secs, a held lock is tried again every few seconds until then. A try that finds a
    lock held lets go of the ones it took, so between tries a waiting step holds none of them.
    Every holder creates its lock file as it takes it, so a missing one is created, except one
    in `existing`: its absence means the path isn't the one its holder uses.

    With `gated`, the hand-off lock is taken before the others, as onprem-step.sh takes it: its gate
    first, kept while this waits for the hand-off lock itself, so that no new shared step gets in
    ahead. A step that already holds the lock can last for minutes, so at first the gate is kept for
    GATE_HOLD_SECS, then left open for GATE_OPEN_SECS, in turn; after GATE_PATIENCE_SECS it is queued
    for if it isn't free, and kept.
    Until it has both, a try touches no other lock. The gate is let go when another lock is
    the one held, and once every lock is taken. That other lock is then queued for with nothing else
    held: steps that take it one after another, each queued before the last lets go, leave no moment
    in which a try now and then would find it free. The next try starts with it in hand. No order can
    deadlock: a wait holds the gate or nothing, and a try that finds a lock held lets go of the rest.

    Telemetry (lock_event, named by `step` and `plan`): each lock taken, with the time since it
    was first found held since it was last taken (0 for one that was free), and each let go,
    after its unlock, with how
    long it was held, so a try that lets go of the locks it took logs those too; a lock still
    held at the deadline is refused, with the time since it was first found held."""
    if gated:
        paths = sorted(paths, key=lambda path: path.name != HANDOFF_LOCK)
    started = time.monotonic()
    deadline = started + wait_secs
    patient_until = started + min(GATE_PATIENCE_SECS, wait_secs / 2)
    waited_before = False
    first_busy = {}
    gate = None  # (path, handle, when it was taken) while held
    ready = None  # the same, of the lock that was queued for, until the next try has it

    def take(path):
        handle = try_lock(path)
        now = time.monotonic()
        if handle is None:
            first_busy.setdefault(path, now)
        else:
            lock_event("acquired", path, now - first_busy.pop(path, now), step, plan)
        return handle

    def open_gate():
        nonlocal gate
        if gate:
            path, handle, at = gate
            gate = None
            unlock(handle)
            lock_event("released", path, time.monotonic() - at, step, plan)

    try:
        while True:
            stack = contextlib.ExitStack()
            taken = []
            busy = None
            in_hand = None
            if ready:
                in_hand, handle, at = ready
                ready = None
                stack.callback(unlock, handle)
                taken.append((in_hand, at))
            try:
                for path in paths:
                    require(path.parent.is_dir(), f"{path.parent} is missing: is {path} the right lock?")
                    require(path not in existing or path.is_file(),
                            f"{path} is missing: its holder would have created it; is the path right?")
                    if gated and path.name == HANDOFF_LOCK and gate is None:
                        turnstile = path.with_name(path.name + ".gate")
                        handle = take(turnstile)
                        if handle is None:
                            busy = turnstile
                            break
                        gate = (turnstile, handle, time.monotonic())
                    if path == in_hand:
                        continue
                    handle = take(path)
                    if handle is None:
                        busy = path
                        break
                    stack.callback(unlock, handle)
                    taken.append((path, time.monotonic()))
                if busy is None:
                    open_gate()
                    yield
                    return
            finally:
                # Unlocked first, so the events' own time is not held under the locks.
                stack.close()
                now = time.monotonic()
                for path, at in taken:
                    lock_event("released", path, now - at, step, plan)
            at_gate = gated and busy.name in (HANDOFF_LOCK, HANDOFF_LOCK + ".gate")
            if not at_gate:
                open_gate()
            if time.monotonic() >= deadline:
                lock_event("refused", busy, time.monotonic() - first_busy[busy], step, plan)
                raise Refused(f"{busy} is locked: a controller tick or bridge step is running")
            if not waited_before:
                progress(f"{busy} is locked; waiting up to {wait_secs / 60:g} minutes")
                waited_before = True
            if gated and not at_gate:
                handle = queued_lock(busy, deadline - time.monotonic())
                if handle is not None:
                    now = time.monotonic()
                    ready = (busy, handle, now)
                    lock_event("acquired", busy, now - first_busy.pop(busy), step, plan)
                continue
            now = time.monotonic()
            if gated and gate is None and busy.name == HANDOFF_LOCK + ".gate" and now >= patient_until:
                # Queued for too: a try now and then could go on missing it while shared steps queue.
                handle = queued_lock(busy, deadline - now)
                if handle is not None:
                    now = time.monotonic()
                    gate = (busy, handle, now)
                    lock_event("acquired", busy, now - first_busy.pop(busy), step, plan)
                continue
            pause = GATE_RETRY_SECS if at_gate else LOCK_RETRY_SECS
            if gate and now < patient_until and now - gate[2] >= GATE_HOLD_SECS:
                open_gate()
                pause = min(GATE_OPEN_SECS, patient_until - now)
            time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
    finally:
        open_gate()


def minutes(text):
    """argparse type: a whole number of minutes, zero or more."""
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"{text} is negative")
    return value


def slice_length(text):
    """argparse type: a few seconds, well under the time other bridge steps wait for the locks."""
    value = int(text)
    if not 1 <= value <= MAX_SLICE_SECS:
        raise argparse.ArgumentTypeError(f"{text} is not 1 to {MAX_SLICE_SECS}")
    return value


def unit_state(unit):
    """systemctl is-active's answer for a unit (it only reads)."""
    try:
        done = subprocess.run(["systemctl", "is-active", unit], check=False, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return done.stdout.strip() or "unknown"


def controller_stopped(units):
    """The timer must not be active, and the service must not be running a tick."""
    return units["timer"] in ("inactive", "failed") and units["service"] in ("inactive", "failed")


def require_apply(args, units=None):
    require(args.confirm_controller_paused,
            "--apply needs --confirm-controller-paused: stop the controller's timer first "
            "(docs/boinc/server/batch-scheduler.md#archive-drained-history-1483)")
    if units is not None:
        require(controller_stopped(units),
                f"the controller is not paused (timer {units['timer']}, service {units['service']}): "
                f"systemctl stop {args.controller_unit}.timer and wait for {args.controller_unit}.service "
                "to be inactive")


# --- The hand-off container ------------------------------------------------------------------


def bare_etag(etag):
    """An ETag as a listing gives it: the header form is the same value in quotes."""
    return etag.strip('"') if etag else etag


class RestContainer:
    """The hand-off container over the storage REST API, with az's token for the identity it
    is logged in with (as the controller's --rest-journals). The token never leaves a header."""

    parallel = REQUESTS
    excludes_retries = False  # nothing keeps an operator's retry out while an archive runs (list_retries)

    def __init__(self, account):
        self.base = f"https://{account}.blob.core.windows.net/{CONTAINER}"
        self._token = None

    def token(self):
        if self._token is None or self._token[1] < time.time() + 600:
            try:
                done = subprocess.run(
                    ["az", "account", "get-access-token", "--resource", "https://storage.azure.com/",
                     "--query", "{token:accessToken,expires:expires_on}", "-o", "json"],
                    check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)
                token = json.loads(done.stdout)
                self._token = (token["token"], int(token["expires"]))
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                raise RuntimeError("could not get a storage token from az") from None
        return self._token[0]

    def request(self, method, name="", query=None, headers=None, absent=(404,), body=None):
        url = self.base + ("/" + urllib.parse.quote(name) if name else "")
        if query:
            url += "?" + urllib.parse.urlencode(query)
        sent = {"Authorization": "Bearer " + self.token(), "x-ms-version": STORAGE_VERSION, **(headers or {})}
        data = body if body is not None else (b"" if method == "PUT" else None)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=sent, method=method),
                                            timeout=120) as response:
                    return response.status, response.headers, response.read()
            except urllib.error.HTTPError as error:
                if error.code in absent or (error.code < 500 and error.code != 429):
                    return error.code, error.headers, b""
                failure = f"HTTP {error.code}"
            except OSError as error:
                failure = type(error).__name__
            if attempt == 2:
                raise RuntimeError(f"hand-off storage {method} failed: {failure}") from None
            time.sleep(1 + attempt)
        raise AssertionError("unreachable")

    def list(self, prefix):
        entries, marker = [], ""
        while True:
            status, _, body = self.request("GET", query={
                "restype": "container", "comp": "list", "maxresults": 5000, "prefix": prefix, "marker": marker})
            require(status == 200, f"listing {prefix} failed: HTTP {status}")
            root = ET.fromstring(body)
            for blob in root.iterfind("./Blobs/Blob"):
                properties = blob.find("Properties")
                entries.append({
                    "name": blob.findtext("Name"),
                    "etag": bare_etag(properties.findtext("Etag")),
                    "size": int(properties.findtext("Content-Length") or 0),
                    "md5": properties.findtext("Content-MD5") or None,
                    "modified": properties.findtext("Last-Modified"),
                })
            marker = root.findtext("NextMarker") or ""
            if not marker:
                return entries

    def get(self, name):
        status, headers, body = self.request("GET", name)
        require(status == 200, f"reading {name} failed: HTTP {status}")
        return body, bare_etag(headers.get("ETag"))

    def lease_state(self, name):
        status, headers, _ = self.request("HEAD", name)
        if status == 404:
            return "absent"
        require(status == 200, f"reading {name} failed: HTTP {status}")
        return headers.get("x-ms-lease-state", "unknown")

    def acquire(self, name):
        lease = str(uuid.uuid4())
        status, _, _ = self.request("PUT", name, {"comp": "lease"}, {
            "x-ms-lease-action": "acquire", "x-ms-lease-duration": "-1", "x-ms-proposed-lease-id": lease})
        require(status == 201, f"could not lease {name} (HTTP {status}): a controller tick holds it")
        return lease

    def release(self, name, lease):
        status, _, _ = self.request("PUT", name, {"comp": "lease"}, {
            "x-ms-lease-action": "release", "x-ms-lease-id": lease})
        require(status == 200, f"could not release the lease on {name} (HTTP {status})")

    def upload(self, name, data, md5=None):
        """Writes a blob only where none is (If-None-Match: *), with the archived Content-MD5,
        which the service checks. False if a blob is already there (a retried or resumed write)."""
        headers = {"x-ms-blob-type": "BlockBlob", "If-None-Match": "*",
                   "Content-Type": "application/octet-stream"}
        if md5:
            headers["Content-MD5"] = md5
        status, _, _ = self.request("PUT", name, headers=headers, body=data)
        if status in (409, 412):
            return False
        require(status == 201, f"writing {name} failed: HTTP {status}")
        return True

    def delete(self, name, etag):
        """Deletes the blob only while it is still the version that was archived."""
        status, _, _ = self.request("DELETE", name, headers={"If-Match": f'"{bare_etag(etag)}"'})
        if status == 404:
            return False
        require(status != 412, f"{name} changed after it was archived; nothing more was deleted")
        require(status == 202, f"deleting {name} failed: HTTP {status}")
        return True


@contextlib.contextmanager
def leased(container, name):
    """The controller's own blob lease, held for the whole step, so no tick can start."""
    lease = container.acquire(name)
    try:
        yield
    finally:
        container.release(name, lease)


def load_handoff_ssh():
    path = Path(__file__).with_name("handoff_ssh.py")
    require(path.is_file(), f"no {path}: the hand-off root on the BOINC host is reached through it")
    spec = importlib.util.spec_from_file_location("handoff_ssh", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def open_container(args, config_path, config):
    """The hand-off store the plan's controller uses: the Azure container, or the hand-off root
    on the BOINC host over its step runner (see the module's "Where the hand-off is")."""
    if args.handoff == "azure":
        return RestContainer(config["account"])
    if args.handoff == "auto" and not Path(config_path).with_suffix(".flags").is_file():
        return RestContainer(config["account"])
    ssh = load_handoff_ssh()
    on_host, _ = ssh.detect(config_path, args.side_by_side_file)
    if args.handoff == "auto" and not on_host:
        return RestContainer(config["account"])
    require("handoff_root" not in config, "a plan with a local handoff_root reads it from this host: not supported here")
    return ssh.SshHandoff(config, plan_scope=Path(args.side_by_side_file).exists())


def workers_for(container):
    """How many requests to have in flight: the container's own limit, if it has one."""
    return getattr(container, "parallel", REQUESTS)


# BatchGuard.look: journals to a call, and calls at a time where the locks are not held.
LOOK_PART = 2000
LOOK_WORKERS = 8


def in_parallel(function, items, workers=REQUESTS, on_stop=lambda: None):
    """[function(item) for each item], `workers` at a time. A stop waits for the calls under way;
    on_stop() is called before that wait, for a function that would take more work meanwhile."""
    errors = []
    results = [None] * len(items)
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        try:
            index = {pool.submit(function, item): i for i, item in enumerate(items)}
            for future in concurrent.futures.as_completed(index):
                try:
                    results[index[future]] = future.result()
                except Exception as error:  # every worker finishes; the first failure is raised
                    errors.append(error)
        except BaseException:  # a stop: finish what has started, drop the rest, let the locks go
            on_stop()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    if errors:
        raise errors[0]
    return results


def list_job_blobs(container):
    """Every blob under the per-job prefixes, one list per prefix and leading hex digit."""
    prefixes = [root + digit for root in JOB_ROOTS for digit in "0123456789abcdef"]
    if hasattr(container, "token"):
        container.token()  # before the threads, so they share one
    listed = in_parallel(container.list, prefixes, workers_for(container))
    blobs = {}
    for entries in listed:
        for entry in entries:
            match = JOB_BLOB.fullmatch(entry["name"] or "")
            if match:
                require(entry["etag"], f"{entry['name']} has no ETag")
                blobs[entry["name"]] = {**entry, "job": match[1]}
    return blobs


def fetch_blobs(container, items, workers=1):
    """{name: (data, etag)} for (name, size) pairs: several to a request where the store takes
    them (the BOINC host's), else one each, `workers` at a time."""
    if hasattr(container, "get_many"):
        return container.get_many(items)
    names = [name for name, _ in items]
    return dict(zip(names, in_parallel(container.get, names, workers)))


def read_records(container, blobs, moving=False):
    """Every journal. One that changed since it was listed stops the step, or, with `moving` (a
    pre-copy, beside a running controller), is taken as read and its listing entry put right."""
    names = sorted(name for name in blobs if RECORD_BLOB.fullmatch(name))
    got = fetch_blobs(container, [(name, blobs[name]["size"]) for name in names]) \
        if hasattr(container, "get_many") else {}

    def read(name):
        data, etag = got[name] if name in got else container.get(name)
        require(len(data) <= MAX_RECORD_BYTES, f"{name} is over its size limit")
        if moving:
            blobs[name].update(etag=etag, size=len(data))
        require(etag == blobs[name]["etag"], f"{name} changed while it was read; nothing was changed")
        record = json.loads(data)
        require(isinstance(record, dict) and isinstance(record.get("job"), dict)
                and record["job"].get("id") == RECORD_BLOB.fullmatch(name)[1]
                and record.get("stage") in STAGES and isinstance(record.get("plan"), str)
                and isinstance(record["job"].get("message"), dict)
                and isinstance(record["job"]["message"].get("page"), str),
                f"{name} is not a valid dispatch journal")
        return record

    return in_parallel(read, names, workers_for(container))


# --- Choosing the batch ----------------------------------------------------------------------


def lineage(history):
    """A page's journals in retry order, as owned_records follows them, or None if they don't
    form one chain."""
    roots = [record for record in history if not record.get("retry")]
    if len(roots) != 1:
        return None
    chain = [roots[0]]
    remaining = [record for record in history if record.get("retry")]
    while remaining:
        current = chain[-1]
        children = [record for record in remaining
                    if isinstance(record["retry"], dict)
                    and record["retry"].get("previous_job") == current["job"]["id"]]
        if len(children) != 1 or current["stage"] != "failed":
            return None
        remaining.remove(children[0])
        chain.append(children[0])
    return chain


def claimed_pages(state):
    """The page list a queue-fed tick restores from its claims (QueueFeed.restore)."""
    return [{"page": page, "batch": claim["batch"],
             **({"supersedes": claim["supersedes"]} if claim.get("supersedes") else {})}
            for page, claim in sorted(state.get("claims", {}).items()) if claim.get("scan")]


def outstanding(scheduler, config, state, records, conflicts=None):
    """The pages a tick would export or submit: allocated pages without a journal of their own,
    or whose journal is only prepared, or still the dead-lettered one a deadline retry
    supersedes (#1417). A queue-fed tick allocates its claimed pages, a fixed plan its
    configured ones. owned_records' refusals are raised as they are.

    Given a dict as `conflicts`, a queue-fed plan passes over a claimed page another plan's
    journal is for, as its tick does (#1685): owned_records leaves the page out and fills in
    `conflicts`, and the page isn't outstanding, since the tick exports nothing for it. A fixed
    page list still refuses, as its tick does."""
    queue = config.get("source") == "queue"
    if queue:
        config = {**config, "pages": claimed_pages(state)}
    found = conflicts if queue else None
    owned = scheduler.owned_records(config, records, state.get("deadline_retries"), found)
    passed = set(found or ())
    return {page["page"] for page in config["pages"]
            if page["page"] not in passed
            and (page["page"] not in owned or owned[page["page"]]["stage"] == "prepared"
                 or (owned[page["page"]]["stage"] == "failed"
                     and page.get("supersedes") == owned[page["page"]]["job"]["id"]))}


def disputed(conflicts):
    """The conflicted pages a tick reports (#1685): those not settled in another plan."""
    return sorted(page for page, entry in conflicts.items() if not entry["settled_elsewhere"])


def modified_at(blob):
    try:
        return email.utils.parsedate_to_datetime(blob["modified"]).timestamp()
    except (TypeError, ValueError):
        return None


def kept_result(blobs):
    """The jobs with a kept result in the container: blobs under both dispatch/quarantine/<id>/
    (what collect kept) and spool/<id>/ (the outputs collect reads again)."""
    found = {}
    for name, blob in blobs.items():
        for root in ("dispatch/quarantine/", "spool/"):
            if name.startswith(root):
                found.setdefault(blob["job"], set()).add(root)
    return {job for job, roots in found.items() if len(roots) == 2}


def retry_requested(blobs):
    """The jobs an operator has asked to run again: a superseding letter (#1328) or a deadline
    retry (#1417) beside the job's record."""
    return {blob["job"] for name, blob in blobs.items() if "/superseding/" in name or "/deadline-retry/" in name}


def list_retries(container):
    """The jobs the controller's retry step (`usnm-boinc controller-retry`) has worked on, as
    (begun, retried). It writes dispatch/retries/<parent>.intent.json before it reserves the child
    and dispatch/retries/<parent>.json once the child is exported: `begun` has only the first, so
    its child may exist nowhere else yet. `retried` is job -> when its index was written: a later
    run's retry replaces it, nothing removes it. An intent written after the index is of a later
    run's retry, begun too. On the BOINC host the listing waits for an operator's step that is
    running, and none starts while the archive has the controller's lock (onprem-step.sh), so read
    this before the journals and requests: they then have whatever such a step wrote."""
    require(getattr(container, "excludes_retries", False),
            "failed pages are archived only from the hand-off root on the BOINC host, with this version's "
            "handoff_ssh.py: nothing keeps an operator's retry out of the Azure container meanwhile")
    intents, retried = {}, {}
    for entry in container.list(RETRIES_ROOT):
        if match := RETRY_BLOB.fullmatch(entry["name"] or ""):
            if match[2]:
                intents[match[1]] = modified_at(entry)
            else:
                retried[match[1]] = modified_at(entry)

    def begun(job):
        intent, index = intents[job], retried.get(job)
        return job not in retried or intent is None or index is None or intent > index

    return frozenset(filter(begun, intents)), retried


def reserved_at(stamp):
    """When a journal's job was exported, from its `stamp`, or None."""
    try:
        return datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def retry_under_way(jobs, stamp, retries):
    """Whether a chain of failed jobs has a retry the journals don't show: one begun for any of its
    jobs, or a finished one of its last job, whose child would be the chain's end. An index written
    before the last job was exported (`stamp`) is about an earlier run under the same job id; one
    whose time or stamp can't be read counts."""
    begun, retried = retries
    if not begun.isdisjoint(jobs):
        return True
    if jobs[-1] not in retried:
        return False
    written, exported = retried[jobs[-1]], reserved_at(stamp)
    # The listing's times are in whole seconds.
    return written is None or exported is None or written >= int(exported)


def asked_again(state, page, jobs, stamp, requested, retries):
    """Whether an operator asked for a failed page's job to run again: `supersedes` on its claim,
    a deadline retry in the state, a request beside a record (retry_requested) or the retry step."""
    claim = state.get("claims", {}).get(page)
    return bool((isinstance(claim, dict) and claim.get("supersedes")) or not requested.isdisjoint(jobs)
                or any(job in state.get("deadline_retries", {}) for job in jobs)
                or retry_under_way(jobs, stamp, retries))


def failed_for_good(state, page, chain, requested, retries):
    """Why a chain that ends `failed` can't be archived yet, or None (#2725). The controller
    records a job in `dead_lettered` only once its queue message was ended, so nothing of the
    page is still to be done unless an operator asked for a retry."""
    jobs = [record["job"]["id"] for record in chain]
    if jobs[-1] not in state.get("dead_lettered", {}):
        return "failed_not_dead_lettered"
    if asked_again(state, page, jobs, chain[-1].get("stamp"), requested, retries):
        return "failed_retried_or_superseded"
    return None


def accepted_root(job):
    """Where import keeps a job's checked result."""
    return f"dispatch/jobs/{job}/accepted/"


def penn_state_result(record):
    """Whether the journal is of a Penn State page whose checked result import kept (#1592): held,
    with exactly what import writes for this page of this batch (crates/usnm-boinc/src/lib.rs)."""
    batch, page = record["job"]["message"].get("batch"), record["job"]["message"]["page"]
    return (str(batch).startswith(PENN_STATE_BATCH) and record["stage"] not in ("published", "failed")
            and record.get("held") == f"Penn State page {page.replace('/', '_')} of {batch} is not ingested yet (#1592)")


def take_checked(candidates, pages, check):
    """The first `pages` candidates with every Penn State page among them checked, as (chosen, left,
    wrong): check(pages) gives the jobs whose results are not good, and the next candidates take
    their places. `left` is the candidates without those. With fewer than `pages` chosen, every
    Penn State page was checked, so no refused one is counted in `left`."""
    good, wrong, ahead = set(), set(), 0
    while True:
        left = [page for page in candidates if wrong.isdisjoint(page["jobs"])]
        if all(page["jobs"][0] in good for page in left[:pages] if page.get("penn_state")):
            return left[:pages], left, wrong
        ask = [page for page in left[:pages + ahead] if page.get("penn_state") and page["jobs"][0] not in good]
        wrong |= check(ask)
        good |= {page["jobs"][0] for page in ask} - wrong
        ahead = PENN_STATE_AHEAD


def choose(config, state, records, blobs, now, *, pages, min_age_hours, include_held=False,
           include_penn_state=False, include_failed=False, failed_min_age_hours=DEFAULT_FAILED_MIN_AGE_HOURS,
           gold_wait_hours=0, gold_wait_pages=DEFAULT_GOLD_WAIT_PAGES,
           others=frozenset(), passed=frozenset(), retries=(frozenset(), {}), check=lambda pages: set()):
    """The oldest fully published pages, up to `pages`, as (chosen, summary). A page qualifies
    when every journal it has forms one retry chain that ends `published`, the last write of
    that journal is at least min_age_hours old, and the controller's state agrees: a page of
    this plan is claimed for the batch its journals name, and a page of another plan isn't
    claimed or selected here. With include_held, a chain may also end in a job a held trust
    scope kept from publication (#835): a page of this plan, claimed with a message, whose
    kept result is in the container. With include_failed, a chain of this plan may also end in
    a job that failed for good and was dead-lettered, at least failed_min_age_hours ago
    (#2725, failed_for_good, with `retries` from list_retries). With include_penn_state, another
    plan's Penn State page with a kept result qualifies too (#1592). No controller has a claim of
    it, and a plan of LoC pages reads past it even where the two share a page key
    (batch_scheduler.of_another_source), so claims and selections don't matter for it. `check` reads
    such pages' results and gives the jobs to leave out (take_checked). With gold_wait_hours, a held
    page whose host only lacked a gold report stays for that long, where it can still be
    published without a restore: at most the gold_wait_pages newest of them, those younger than
    min_age_hours included, so a host that never gets a report can't fill the hand-off. A page that a checked plan has claimed or selected
    (`others`, from --check-state-dir) stays, whichever plan's journals it has: once they are
    gone, that plan would export it again under the same deterministic job id, whose workunit
    row still exists, and every tick would refuse with an SQL/journal mismatch (#1713). A page
    in `passed`, an ownership conflict this plan's tick passes over (#1685), stays too, every
    plan's journals of it, for reconcile. So does one the plan's refill worker has news of: its
    claim in state.json, which the batch moves out, changes at the next tick."""
    queue = config.get("source") == "queue"
    kept = kept_result(blobs) if include_held else set()
    requested = retry_requested(blobs) if include_failed else set()
    claims, selected = state.get("claims", {}), state.get("selected", {})
    pending = frozenset(state.get("refill_worker_pending", ()))
    # A fixed plan's configured pages are allocated whether or not they are selected yet.
    configured = set() if queue else {page["page"] for page in config.get("pages", [])}
    by_page = {}
    for record in records:
        by_page.setdefault((record["plan"], record["job"]["message"]["page"]), []).append(record)
    skipped, candidates, waiting, too_recent = {}, [], [], 0

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for (plan, page), history in by_page.items():
        chain = lineage(history)
        if chain is None:
            skip("unresolved_retry_lineage")
            continue
        current = chain[-1]
        penn = include_penn_state and plan != config["plan"] and penn_state_result(current)
        if penn and (len(chain) > 1 or any(accepted_root(current["job"]["id"]) + name not in blobs
                                           for name in PENN_STATE_RESULT)):
            skip("penn_state_without_accepted_result" if len(chain) == 1 else "penn_state_retry")
            continue
        held = not penn and current["stage"] not in ("published", "failed") and bool(current.get("held"))
        if held and not include_held:
            skip("held_from_publication")
            continue
        failed = include_failed and current["stage"] == "failed"
        if current["stage"] != "published" and not held and not failed and not penn:
            skip(f"current_journal_{current['stage']}")
            continue
        if held and plan != config["plan"]:
            skip("held_for_another_plan")
            continue
        if held and current["job"]["id"] not in kept:
            skip("held_without_kept_result")
            continue
        if held and not (isinstance(claims.get(page), dict) and isinstance(claims[page].get("message"), str)
                         and ID.fullmatch(claims[page]["message"])):
            skip("held_claim_without_message")
            continue
        if failed and plan != config["plan"]:
            # Only its own plan's state says whether the job was dead-lettered.
            skip("failed_for_another_plan")
            continue
        if failed and (reason := failed_for_good(state, page, chain, requested, retries)):
            skip(reason)
            continue
        for_gold = held and WAITS_FOR_GOLD.fullmatch(str(current["held"])) is not None
        blob = blobs[f"dispatch/jobs/{current['job']['id']}/record.json"]
        published_at = modified_at(blob)
        if published_at is None or now - published_at < (failed_min_age_hours if failed else min_age_hours) * 3600:
            skip("held_too_recently" if held else "failed_too_recently" if failed else
                 "penn_state_too_recently" if penn else "published_too_recently")
            too_recent += for_gold  # Stays anyway, and takes its place in gold_wait_pages.
            continue
        if page in passed:
            # In an ownership conflict this plan's tick passes over (#1685): left for reconcile.
            skip("ownership_conflict")
            continue
        if page in others and not penn:
            skip("claimed_by_another_plan")
            continue
        if page in pending and not penn:
            skip("waits_for_the_next_tick")
            continue
        if plan == config["plan"]:
            if not queue:
                # A page of a fixed page list would be selected and exported again.
                skip("fixed_page_allocation")
                continue
            claim = claims.get(page)
            if not isinstance(claim, dict) or claim.get("batch") != current["job"]["message"].get("batch"):
                skip("not_claimed_for_its_batch")
                continue
        elif not penn and (page in claims or page in selected or page in configured):
            skip("allocated_to_current_plan")
            continue
        waits = for_gold and now - published_at < gold_wait_hours * 3600
        (waiting if waits else candidates).append({
            "plan": plan, "page": page, "published_at": int(published_at),
            "stamp": str(current.get("stamp", "")), "jobs": [record["job"]["id"] for record in chain],
            **({"held": True, "column_cut": current["job"].get("engine", {}).get("column_cut") is True}
               if held else {"failed": True} if failed else {"penn_state": True} if penn else {})})

    def age(page):
        return page["published_at"], page["stamp"], page["plan"], page["page"]

    waiting.sort(key=age, reverse=True)
    room = max(0, gold_wait_pages - too_recent)
    candidates.extend(waiting[room:])
    if waiting[:room]:
        skipped["held_for_a_gold_report"] = len(waiting[:room])
    candidates.sort(key=age)
    chosen, candidates, wrong = take_checked(candidates, pages, check)
    if wrong:
        skipped["penn_state_result_not_as_checked"] = len(wrong)
    summary = {"eligible": len(candidates), "skipped": dict(sorted(skipped.items())),
               "eligible_this_plan": sum(1 for page in candidates if page["plan"] == config["plan"]),
               "eligible_held": sum(1 for page in candidates if page.get("held")),
               "eligible_failed": sum(1 for page in candidates if page.get("failed")),
               **({"eligible_penn_state": sum(1 for page in candidates if page.get("penn_state"))}
                  if include_penn_state else {}),
               "published": sum(1 for history in by_page.values()
                                if (chain := lineage(history)) and chain[-1]["stage"] == "published")}
    return chosen, summary


def result_matches(data, job, text, layout):
    """Whether result.json's bytes are the result of `job` (a journal's) with these outputs, by the
    rules of ResultManifest::matches (crates/usnm-ocr-contract/src/boinc.rs), which import used."""
    def same(value):
        # As JSON, where true is not 1. The engine's defaults may be left out.
        engine = {"kind": "tesseract", "column_cut": False, **value["engine"]}
        return json.dumps({**value, "engine": engine}, sort_keys=True)

    try:
        said = json.loads(data)
        elapsed, completed = said.pop("elapsed_ms"), RFC3339.fullmatch(said.pop("completed_at"))
        time.strptime(" ".join(completed.group(1, 2)), "%Y-%m-%d %H:%M:%S")
        lines = job.get("lines")
        words = text.decode()
        return (type(elapsed) is int and 0 <= elapsed < 1 << 64
                and len(text) <= MAX_RESULT_TEXT and len(layout) <= MAX_RESULT_LAYOUT
                and same(said) == same({"v": job["v"], "job_id": job["id"], "scan_sha256": job["scan"]["sha256"],
                                        "engine": job["engine"], "text_sha256": sha256_bytes(text),
                                        "alto_sha256": sha256_bytes(layout)})
                and (lines is None or words.endswith("\n") and "\r" not in words
                     and words.count("\n") == len(lines["lines"])))
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def kept_results(container, pages, blobs, records):
    """Reads the `accepted/` files of these Penn State pages: for each job whose files are the one
    result import checked, the files, which stay in the hand-off, each with its sha256. A job that
    is not in the answer stays whole: its record says more about it than its files do."""
    names = {page["jobs"][0]: [] for page in pages}
    for name, blob in sorted(blobs.items()):
        if blob["job"] in names and name.startswith(accepted_root(blob["job"])):
            names[blob["job"]].append(name)
    jobs = {record["job"]["id"]: record["job"] for record in records if record["job"]["id"] in names}
    kept = {}
    for group in job_groups(list(names.values()), blobs):
        got = fetch_blobs(container, [(name, blobs[name]["size"]) for files in group for name in files],
                          workers_for(container))
        for files in group:
            for name in files:
                require(got[name][1] == blobs[name]["etag"],
                        f"{name} changed while it was read; nothing was changed")
            job = blobs[files[0]]["job"]
            text, layout, result = (got[accepted_root(job) + name][0] for name in PENN_STATE_RESULT)
            if result_matches(result, jobs[job], text, layout):
                kept[job] = [{**{key: blobs[name][key] for key in ("name", "etag", "size", "md5")},
                              "sha256": sha256_bytes(got[name][0])} for name in files]
    return kept


def state_entries(config, state, chosen, now):
    """The controller state entries the batch moves out, and for each held page (#835) the
    `archived_held` entry left in their place: its job and message, so a re-claim of that
    message keeps the archived job (batch_scheduler.QueueFeed.record), and whether the job read
    the page with the column cut (#2122), so a re-read plan passes over only an archive read
    whole and never another cut read. A failed page (#2725) leaves nothing behind and was never
    counted in `published`."""
    entries = {key: {} for key in STATE_KEYS}
    published = held = failed = 0
    tombstones = {}
    for page in chosen:
        if page["plan"] != config["plan"]:
            continue
        if page.get("held"):
            held += 1
            tombstones[page["page"]] = {"job": page["jobs"][-1],
                                        "message": state["claims"][page["page"]]["message"],
                                        "held_at": page["published_at"], "archived_at": int(now),
                                        "column_cut": page.get("column_cut") is True}
        elif page.get("failed"):
            failed += 1
        else:
            published += 1
        for key in ("claims", "selected"):
            if page["page"] in state.get(key, {}):
                entries[key][page["page"]] = state[key][page["page"]]
        for key in ("held_since", "dead_lettered"):
            for job in page["jobs"]:
                if job in state.get(key, {}):
                    entries[key][job] = state[key][job]
    result = {**entries, "published": published}
    if held:
        result.update(held=held, **{ARCHIVED_HELD: tombstones})
    if failed:
        result["failed"] = failed
    return result


def without(state, entries):
    after = json.loads(json.dumps(state))
    for key in STATE_KEYS:
        for name in entries[key]:
            after.get(key, {}).pop(name, None)
    if entries["published"]:
        after["published"] = max(0, int(after.get("published", 0)) - entries["published"])
    if entries.get(ARCHIVED_HELD):
        after.setdefault(ARCHIVED_HELD, {}).update(entries[ARCHIVED_HELD])
    return after


def state_counts(state):
    return {key: len(state.get(key, {})) for key in STATE_KEYS} | {
        "published": state.get("published", 0), ARCHIVED_HELD: len(state.get(ARCHIVED_HELD, {}))}


# --- dispatch: controller state, then hand-off blobs -----------------------------------------


def load_scheduler():
    """The controller's own batch_scheduler.py, from beside this file. No bytecode is written
    beside it, so the dry run writes nothing."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(
        "batch_scheduler", Path(__file__).resolve().with_name("batch_scheduler.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def batch_dirs(archive):
    root = archive / "batches"
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir() and BATCH_NAME.fullmatch(path.name))


def open_batch(archive):
    """The batch to work on: the newest one if its dispatch step never finished, else a new one."""
    existing = batch_dirs(archive)
    for path in existing[:-1]:
        require((path / "receipts/dispatch.json").is_file(),
                f"batch {path.name} has no dispatch receipt; only the newest batch can be unfinished")
    if existing and not (existing[-1] / "receipts/dispatch.json").is_file():
        return existing[-1], (existing[-1] / "manifest.json").is_file()
    number = int(existing[-1].name) + 1 if existing else 1
    return archive / "batches" / f"{number:04d}", False


def other_plans_pages(scheduler, args):
    """Pages other plans on the hand-off have claimed or selected: their state directories,
    from --check-state-dir (#1713). Each must hold a readable state.json."""
    pages = set()
    own = Path(args.state_dir).resolve()
    for directory in getattr(args, "check_state_dir", None) or []:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        other = scheduler.with_refill_worker(read_json(directory / "state.json"))
        for key in ("claims", "selected"):
            entries = other.get(key, {})
            require(isinstance(entries, dict), f"{directory}/state.json has no valid {key}")
            pages.update(entries)
    return frozenset(pages)


def plan_batch(scheduler, config, state, container, now, args, moving=False):
    include_held = getattr(args, "include_held", False)
    include_failed = getattr(args, "include_failed", False)
    include_penn_state = getattr(args, "include_penn_state", False)
    # A live refill worker doesn't know a job the archive holds failed: it would export the page
    # under the same job id, and stop until the next tick.
    require(not include_failed or not state.get("refill_worker_file"),
            "this plan's refill worker is live (--refill-worker): its failed pages can't be archived")
    retries = {"retries": list_retries(container)} if include_failed else {}  # before the journals
    blobs = list_job_blobs(container)
    records = read_records(container, blobs, moving)
    journals = sum(1 for name in blobs if RECORD_BLOB.fullmatch(name))
    # Room for new journals comes before a page that only waits for a gold report.
    crowded = 0 < args.gold_wait_journals_under <= journals
    gold_wait_hours = 0 if crowded else args.gold_wait_hours
    stages = {}
    for record in records:
        stages[record["stage"]] = stages.get(record["stage"], 0) + 1
    # A page exported again under the job id of an archived failed job would stop every tick
    # with an SQL/journal mismatch, unless the controller knows to look for it here.
    require(not include_failed or hasattr(scheduler, "archived_run_of"),
            "the batch_scheduler.py beside this tool predates --include-failed; update it first")
    # A claimed page another plan's journal is for is passed over as a tick passes over it
    # (#1685, #2146): it stays out of the batch, with its journals and claim as they are. One
    # such page used to stop the whole archive, and the journals then passed the cap (#2131,
    # 25 Nov 2026).
    check = {"before": None, "after": None, "error": None}
    conflicts_before, conflicts_after = {}, {}
    try:
        check["before"] = sorted(outstanding(scheduler, config, state, records, conflicts_before))
    except ValueError as error:
        check["error"] = str(error)
    results = {}  # of the Penn State pages checked

    def check_results(asked):
        found = kept_results(container, asked, blobs, records)
        results.update(found)
        wrong = {page["jobs"][0] for page in asked} - set(found)
        if wrong:
            progress(f"warning: the accepted/ files of {len(wrong)} Penn State jobs are not the result their "
                     f"record is for (first: {min(wrong)}); they stay, look at them")
        return wrong

    chosen, pages = choose(config, state, records, blobs, now, pages=args.pages,
                           min_age_hours=args.min_age_hours, include_held=include_held,
                           include_penn_state=include_penn_state, include_failed=include_failed,
                           failed_min_age_hours=args.failed_min_age_hours if include_failed else 0,
                           gold_wait_hours=gold_wait_hours, gold_wait_pages=args.gold_wait_pages,
                           others=other_plans_pages(scheduler, args), passed=frozenset(conflicts_before),
                           check=check_results, **retries)
    kept = [blob for page in chosen if page.get("penn_state") for blob in results[page["jobs"][0]]]
    jobs = sorted(job for page in chosen for job in page["jobs"])
    require(len(set(jobs)) == len(jobs), "a job belongs to two pages; reconcile the journals first")
    entries = state_entries(config, state, chosen, now)
    already = sorted(set(entries.get(ARCHIVED_HELD, {})) & set(state.get(ARCHIVED_HELD, {})))
    require(not already, f"{len(already)} held pages are claimed again and already archived "
                         f"(first: {already[:1]}); reconcile by hand")
    chosen_jobs, kept_names = set(jobs), {blob["name"] for blob in kept}
    batch_blobs = sorted(({key: blob[key] for key in ("name", "etag", "size", "md5")}
                          for blob in blobs.values()
                          if blob["job"] in chosen_jobs and blob["name"] not in kept_names), key=lambda blob: blob["name"])
    after_state = without(state, entries)
    require(len(after_state.get(ARCHIVED_HELD, {})) <= getattr(scheduler, "MAX_ARCHIVED_HELD", 0),
            "the controller's archived_held cap would be passed (or its batch_scheduler.py predates "
            "--include-held); restore or publish held pages first")
    remaining = [record for record in records if record["job"]["id"] not in chosen_jobs]
    if check["error"] is None:
        try:
            # The archive must not make a page look like it still needs exporting or submitting:
            # the same pages are outstanding before and after, and owned_records accepts both.
            check["after"] = sorted(outstanding(scheduler, config, after_state, remaining, conflicts_after))
            if sorted(conflicts_before) != sorted(conflicts_after):
                check["error"] = "archiving this batch would change which pages are in an ownership conflict"
        except ValueError as error:
            check["error"] = str(error)
    passed_over = disputed(conflicts_before)
    this_plan_pages = entries["published"] + entries.get("held", 0) + entries.get("failed", 0)
    manifest = {
        "schema_version": SCHEMA_VERSION, "kind": "usnm-boinc-archive-batch",
        "created_at": int(now), "account": config["account"], "plan": config["plan"],
        "config_sha256": scheduler.digest(config), "min_age_hours": args.min_age_hours,
        **({"failed_min_age_hours": args.failed_min_age_hours} if include_failed else {}),
        **({"gold_wait_hours": gold_wait_hours, "gold_wait_pages": args.gold_wait_pages}
           if gold_wait_hours else {}),
        "include_held": include_held, "include_failed": include_failed,
        "pages": chosen, "jobs": jobs, "blobs": batch_blobs, "state": entries,
        **({"include_penn_state": True, "kept_blobs": kept} if include_penn_state else {}),
        "before": {"journals": journals, "blobs": len(blobs),
                   "state_sha256": sha256_bytes((args.state_dir / "state.json").read_bytes()),
                   **{f"state_{key}": value for key, value in state_counts(state).items()}},
    }
    summary = {
        "journals": journals, "journal_cap": scheduler.MAX_JOBS, "blobs": len(blobs),
        "journals_by_stage": dict(sorted(stages.items())), "pages": pages,
        "batch": {"pages": len(chosen), "jobs": len(jobs), "blobs": len(batch_blobs),
                  "bytes": sum(blob["size"] for blob in batch_blobs),
                  "this_plan_pages": this_plan_pages,
                  "held_pages": entries.get("held", 0), "failed_pages": entries.get("failed", 0),
                  "other_plan_pages": len(chosen) - this_plan_pages,
                  **({"penn_state_pages": sum(1 for page in chosen if page.get("penn_state")),
                      "kept_blobs": len(kept)} if include_penn_state else {}),
                  "oldest_published_at": chosen[0]["published_at"] if chosen else None,
                  "newest_published_at": chosen[-1]["published_at"] if chosen else None,
                  "state_entries": {key: len(entries[key]) for key in STATE_KEYS}},
        "after_batch": {"journals": journals - sum(1 for blob in batch_blobs if RECORD_BLOB.fullmatch(blob["name"])),
                        **{f"state_{key}": value for key, value in state_counts(after_state).items()}},
        "outstanding_pages": {"before": None if check["before"] is None else len(check["before"]),
                              "after": None if check["after"] is None else len(check["after"]),
                              "unchanged": check["error"] is None and check["before"] == check["after"],
                              "error": check["error"]},
        "ownership_conflicts": {"pages": len(passed_over), "first": passed_over[:5],
                                "settled_elsewhere": len(conflicts_before) - len(passed_over)},
    }
    return manifest, summary


def controller_step(manifest, state_path, batch):
    """Moves the batch's controller state entries into the archive. Done first: a journal
    whose claim is gone fails the tick closed (owned_records), where a claim whose journal is
    gone would be exported again."""
    entries = manifest["state"]
    archive = batch / "controller/state-entries.json"
    state = read_json(state_path)
    require(state.get("config_sha256") == manifest["config_sha256"], "the state belongs to another allocation")
    present = {key: [name for name in entries[key] if name in state.get(key, {})] for key in STATE_KEYS}
    count = sum(len(entries[key]) for key in STATE_KEYS)
    found = sum(len(names) for names in present.values())
    tombstones = entries.get(ARCHIVED_HELD, {})
    if count and found == 0:
        require(archive.is_file() and json.loads(archive.read_text()) == entries,
                "the batch's state entries are gone but not in the archive; stop and reconcile by hand")
        require(all(state.get(ARCHIVED_HELD, {}).get(page) == entry for page, entry in tombstones.items()),
                "the batch's held pages are gone but not marked archived_held; stop and reconcile by hand")
        return {"entries": {key: len(entries[key]) for key in STATE_KEYS}, "resumed": True,
                "archive_sha256": sha256_file(archive)}
    require(found == count, "the controller state changed since the batch was planned; stop and reconcile")
    require(not set(tombstones) & set(state.get(ARCHIVED_HELD, {})),
            "a held page of the batch is already archived; stop and reconcile")
    require(all(state[key][name] == entries[key][name] for key in STATE_KEYS for name in present[key]),
            "the controller state changed since the batch was planned; stop and reconcile")
    write_json(archive, entries)
    if count:
        data = (json.dumps(without(state, entries), sort_keys=True) + "\n").encode()
        write_atomic(state_path, data)
    return {"entries": {key: len(entries[key]) for key in STATE_KEYS}, "resumed": False,
            "archive_sha256": sha256_file(archive)}


def verified_copy(path, digest_path, blob):
    """Whether the archived copy is the blob: its size and Content-MD5 as listed, and the sha256
    recorded when it was downloaded, which is written before the blob is deleted."""
    if not path.is_file() or path.is_symlink() or path.stat().st_size != blob["size"] \
            or not digest_path.is_file():
        return False
    md5, sha256 = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            md5.update(chunk)
            sha256.update(chunk)
    if blob.get("md5") and base64.b64encode(md5.digest()).decode() != blob["md5"]:
        return False
    return sha256.hexdigest() == digest_path.read_text().strip()


def delete_blobs(container, doomed):
    """Deletes (name, etag) pairs in order, each only while it is still the version archived; one
    request for the lot where the store takes one (the BOINC host's), else one each. Returns how
    many were deleted."""
    if hasattr(container, "delete_many"):
        return container.delete_many(doomed) if doomed else 0
    return sum(container.delete(name, etag) for name, etag in doomed)


def job_groups(jobs, planned):
    """The jobs' name lists in groups of whole jobs, each of at most GROUP_BLOBS blobs and
    GROUP_BYTES bytes (a job over either is a group of its own): what is held in memory at once."""
    group, count, size = [], 0, 0
    for names in jobs:
        job_bytes = sum(planned[name]["size"] for name in names)
        if group and (count + len(names) > GROUP_BLOBS or size + job_bytes > GROUP_BYTES):
            yield group
            group, count, size = [], 0, 0
        group.append(names)
        count, size = count + len(names), size + job_bytes
    if group:
        yield group


@contextlib.contextmanager
def staging_lock(archive):
    """Whether this process has the staging to itself: a pre-copy or --finish under way holds it. A
    lock that cannot be taken at all counts as held: a dispatch then copies every blob itself."""
    try:
        handle = try_lock(archive / STAGING_LOCK)
    except OSError as error:
        progress(f"warning: the staging's lock cannot be taken: {error}")
        handle = None
    try:
        yield handle is not None
    finally:
        if handle is not None:
            unlock(handle)


def staging_dir(archive):
    """The staging directory, refused if it or a part of it is a link or not a directory: what is
    stale below it is deleted, and nothing outside it may be."""
    staging = archive / STAGING
    for path in (staging, *(staging / part for part in STAGING_PARTS)):
        require(not path.is_symlink() and (path.is_dir() or not path.exists()),
                f"{path} is not a directory of its own")
    return staging


def staged_index(staging, job):
    """{name: {"etag", "seen"}} of the job's staged copies; empty when there is no readable index.
    An older tool's index holds the ETag alone: those copies are read again."""
    try:
        index = json.loads((staging / "index" / f"{job}.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(index, dict):
        return {}
    return {name: entry if isinstance(entry, dict) else {"etag": entry} for name, entry in index.items()}


def file_marks(*paths):
    """What each file was when it was last read: any later write, or another file put in its place,
    changes its ctime or its inode. None unless every one is a plain file, not a link."""
    marks = []
    for path in paths:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return None
        marks.append([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])
    return marks


def staged_paths(staging, name):
    return staging / "blobs" / name, staging / "sha256" / (name + ".sha256")


def through_link(root, path):
    """Whether `path` below `root` is a link, or is reached through one: what it holds is then
    not the tree's own, and a rename would move the link or another tree's file."""
    return any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(root))


def staged_copies(staging, blobs, reread=True):
    """{name: file marks} of the planned `blobs` whose staged copy is that very blob: copied under the
    same ETag, of the same size, and still what its sha256 (and Content-MD5, if any) says. A copy
    or sha256 behind a link is left out. Without `reread`, a copy the pre-copy has read back and
    that is unchanged since by its file marks is not read again: 48,705 of them took eight minutes
    with the controller paused."""
    if not staging.is_dir():
        return {}
    jobs = sorted({JOB_BLOB.fullmatch(blob["name"])[1] for blob in blobs})
    index = {}
    for entries in in_parallel(lambda job: staged_index(staging, job), jobs, FILE_WORKERS):
        index.update(entries)
    linked = {}

    def behind_link(path):
        if path.parent not in linked:
            linked[path.parent] = through_link(staging, path.parent)
        return linked[path.parent] or path.is_symlink()

    def good(blob):
        name = blob["name"]
        path, digest = staged_paths(staging, name)
        entry = index.get(name, {})
        try:
            if entry.get("etag") != blob["etag"] or behind_link(path) or behind_link(digest):
                return None
            marks = file_marks(path, digest)
            if marks is None or marks[0][2] != blob["size"]:
                return None
            if not reread and entry.get("seen") == marks:
                return marks
            return marks if verified_copy(path, digest, blob) and file_marks(path, digest) == marks else None
        except (OSError, ValueError):
            return None

    return {blob["name"]: marks for blob, marks in zip(blobs, in_parallel(good, blobs, FILE_WORKERS)) if marks}


def adopt_staged(staging, batch, blobs):
    """Moves the staged copies that are the planned blobs into the batch, and returns their names.
    A job's directory that holds nothing else is moved whole: a kernel renames between directories
    one at a time for a whole filesystem, and 97,410 single files took eleven minutes.
    Anything wrong with one only leaves it out: that blob is then copied as always. The caller makes
    the renames durable (sync_tree) before it deletes any blob."""
    root, digests = batch / "handoff", batch / "handoff-sha256"
    wanted = [blob for blob in blobs if not os.path.lexists(root / blob["name"])]

    def move(name):
        target, digest = root / name, digests / (name + ".sha256")
        try:
            for path in (target, digest):
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(staging / "sha256" / (name + ".sha256"), digest)
            os.replace(staging / "blobs" / name, target)
        except OSError:
            return False
        return True

    def files_below(top):
        """The files below `top`, as paths below it; None if there is a link or an empty
        directory among them: that could be where a blob not staged yet goes. A directory that
        cannot be read raises: what it holds would be moved unseen."""
        def unreadable(error):
            raise error

        found = set()
        for directory, names, files in os.walk(top, onerror=unreadable, followlinks=False):
            if not (names or files) or any(os.path.islink(os.path.join(directory, name)) for name in (*names, *files)):
                return None
            found.update(os.path.relpath(os.path.join(directory, name), top) for name in files)
        return found

    def move_job(item):
        """The names moved, of one job's directory in one place (dispatch/jobs, spool, ...)."""
        directory, names = item
        inside = {name[len(directory) + 1:] for name in names}
        moves = ((staging / "sha256" / directory, digests / directory), (staging / "blobs" / directory, root / directory))
        try:
            whole = not any(os.path.lexists(target) for _, target in moves) \
                and files_below(moves[0][0]) == {name + ".sha256" for name in inside} \
                and files_below(moves[1][0]) == inside
            if whole:
                for source, target in moves:
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    os.rename(source, target)
                return names
        except OSError:
            pass  # one by one: a file whose sha256 has moved already is copied again
        return [name for name in names if move(name)]

    directories = {}
    for name in sorted(staged_copies(staging, wanted, reread=False)):
        directories.setdefault(name[:JOB_BLOB.fullmatch(name).end(1)], []).append(name)
    return {name for names in in_parallel(move_job, list(directories.items()), FILE_WORKERS) for name in names}


def clean_staging(staging, keep):
    """Deletes every staged file whose path below the staging is not in `keep`, and the directories
    left empty. It never follows a link and never leaves the staging's own parts."""
    removed = 0
    for part in STAGING_PARTS:
        for directory, names, files in os.walk(staging / part, topdown=False, followlinks=False):
            directory = Path(directory)
            for name in files:
                if str((directory / name).relative_to(staging)) not in keep:
                    (directory / name).unlink()
                    removed += 1
            for name in names:
                if (directory / name).is_symlink():
                    (directory / name).unlink()
                    removed += 1
                else:
                    with contextlib.suppress(OSError):  # not empty
                        (directory / name).rmdir()
    return removed


def pre_copy(args, scheduler, config, container, archive):
    """dispatch --pre-copy: copies the blobs of the batch a dispatch would plan now into the staging,
    with the controller running. It deletes nothing from the hand-off, and its plan is only a guess:
    the dispatch plans again under the lock and checks every copy it takes from here."""
    started = time.monotonic()
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    (archive / "batches").mkdir(exist_ok=True, mode=0o700)
    result = {"event": "boinc_archive_pre_copy", "schema_version": SCHEMA_VERSION, "plan": config["plan"]}
    with staging_lock(archive) as mine:
        require(mine, "another pre-copy, dispatch or --finish is using the staging")
        batch, planned = open_batch(archive)
        if planned:
            emit({**result, "batch": batch.name, "copied": 0,
                  "message": "the newest batch is unfinished: the next dispatch resumes it"})
            return 0
        for attempt in range(1, PRE_COPY_PLANS + 1):
            try:
                state = scheduler.with_refill_worker(read_json(args.state_dir / "state.json"))
                manifest, summary = plan_batch(scheduler, config, state, container, time.time(), args, moving=True)
                break
            except (RuntimeError, ValueError, KeyError) as error:
                if attempt == PRE_COPY_PLANS:
                    raise
                progress(f"planning the pre-copy again, a tick may have changed what it read: {error}")
        blobs = manifest["blobs"]
        for blob in blobs:
            require(".." not in blob["name"].split("/"), f"{blob['name']} is not a safe name")
        staging = staging_dir(archive)
        for part in STAGING_PARTS:
            (staging / part).mkdir(parents=True, exist_ok=True, mode=0o700)
        require(staging.stat().st_dev == (archive / "batches").stat().st_dev,
                "the staging and the batches are on different filesystems: a copy could not be moved over")
        # A copy unchanged since an earlier pre-copy read it back is trusted, as the dispatch does.
        there = staged_copies(staging, blobs, reread=False)
        jobs = {}
        for blob in blobs:
            jobs.setdefault(JOB_BLOB.fullmatch(blob["name"])[1], []).append(blob["name"])
        removed = clean_staging(staging, {f"blobs/{name}" for name in there}
                                | {f"sha256/{name}.sha256" for name in there}
                                | {f"index/{job}.json" for job, names in jobs.items()
                                   if not there.keys().isdisjoint(names)})
        by_name = {blob["name"]: blob for blob in blobs}
        size = sum(blob["size"] for blob in blobs)
        # The dispatch asks for room for the whole batch, whatever is staged: leave it that.
        need = size * 2.1 - sum(by_name[name]["size"] for name in there) + (64 << 20)
        require(shutil.disk_usage(archive).free > need, "not enough free space in --archive-dir for a pre-copy")
        staged, copied, failures = dict(there), 0, 0

        def write_index(job):
            """After the job's files: a copy no index names is never used. "seen" is what the files were
            when they were read back, so that the dispatch need not read them with the controller paused."""
            write_json(staging / "index" / f"{job}.json",
                       {name: {"etag": by_name[name]["etag"], "seen": staged[name]}
                        for name in jobs[job] if name in staged})

        def stage(item):
            name, (data, etag) = item
            if etag != by_name[name]["etag"] or len(data) != by_name[name]["size"]:
                return None  # it changed since it was planned: the dispatch looks at it again
            path, digest = staged_paths(staging, name)
            write_atomic(path, data)
            write_atomic(digest, (sha256_bytes(data) + "\n").encode())
            marks = file_marks(path, digest)
            return marks if verified_copy(path, digest, by_name[name]) and file_marks(path, digest) == marks else None

        in_parallel(write_index, sorted({JOB_BLOB.fullmatch(name)[1] for name in there}), FILE_WORKERS)

        todo = [names for names in ([name for name in names if name not in there] for names in jobs.values()) if names]
        for group in job_groups(todo, by_name):
            try:
                got = fetch_blobs(container, [(name, by_name[name]["size"]) for names in group for name in names],
                                  workers_for(container))
            except RuntimeError as error:
                failures += 1
                progress(f"warning: a group of {len(group)} jobs was not staged: {error}")
                require(failures < PRE_COPY_FAILURES, "too many reads failed; the pre-copy stops")
                continue
            items = list(got.items())
            new = {name: marks for (name, _), marks in zip(items, in_parallel(stage, items, FILE_WORKERS)) if marks}
            staged.update(new)
            copied += len(new)
            in_parallel(write_index, sorted({JOB_BLOB.fullmatch(name)[1] for name in new}), FILE_WORKERS)
    emit({**result, "pages": len(manifest["pages"]), "jobs": len(manifest["jobs"]), "blobs": len(blobs),
          "bytes": size, "copied": copied, "reused": len(there), "not_staged": len(blobs) - len(staged),
          "stale_removed": removed, "outstanding_pages": summary["outstanding_pages"],
          "seconds": round(time.monotonic() - started, 1)})
    return 0


def left_in_handoff(manifest, listed):
    """The batch's blobs in `listed` that should be gone: all of its jobs' but the `accepted/` files
    of its Penn State pages (#1592), which must all be there as they were planned."""
    jobs, kept = set(manifest["jobs"]), {blob["name"]: blob for blob in manifest.get("kept_blobs", ())}
    for name, blob in kept.items():
        require(name in listed and listed[name]["etag"] == blob["etag"],
                f"{name} is gone or changed, and it is the page's only reading; stop and reconcile")
    return sorted(name for name, blob in listed.items() if blob["job"] in jobs and name not in kept)


def verify_handoff(manifest, listed, batch):
    """The whole-batch check before the receipt: no blob of the batch's jobs is left in the hand-off
    (`listed`) but those that stay (left_in_handoff), and the archive holds each planned blob, unchanged
    since it was copied."""
    left = left_in_handoff(manifest, listed)
    require(not left, f"{len(left)} of the batch's blobs are still in the container")
    entries = archived_entries(batch / "handoff")
    require({entry["path"]: entry["size"] for entry in entries}
            == {blob["name"]: blob["size"] for blob in manifest["blobs"]},
            "the archive does not hold every blob of the batch")
    require(not any(in_parallel(lambda entry: through_link(batch, batch / "handoff" / entry["path"])
                                or through_link(batch, batch / "handoff-sha256" / (entry["path"] + ".sha256")),
                                entries, FILE_WORKERS)),
            "an archived blob or its sha256 is a link, or is behind one")
    require(all(in_parallel(lambda entry: (batch / "handoff-sha256" / (entry["path"] + ".sha256")).read_text().strip()
                            == entry["sha256"], entries, FILE_WORKERS)),
            "an archived blob no longer matches the sha256 taken when it was copied")
    return {"blobs": len(entries), "bytes": sum(entry["size"] for entry in entries),
            "archive_digest": tree_digest(entries)}


def handoff_step(manifest, container, batch, live=None, staging=None, resumed=False):
    """Copies each of the batch's blobs into the archive, checks the copy, then deletes the
    blob only while it is still the version copied (If-Match). A job's record.json goes last,
    so a job is counted by the controller until all of its blobs are archived. Returns how many it
    deleted, how many of the copies came from the staging, and how many blobs there were to delete.

    `live` is the listing the plan was just made from, under the same lock; without it the store is
    listed again. So it is for a batch with `kept_blobs`: they must be there before anything is
    deleted, and no ETag of a delete says so. With `staging`, a pre-copy's copies are moved in first where they are the
    planned blobs."""
    planned = {blob["name"]: blob for blob in manifest["blobs"]}
    if live is None or manifest.get("kept_blobs"):
        listed = list_job_blobs(container)
        live = {name: listed[name] for name in left_in_handoff(manifest, listed)}
    unexpected = sorted(set(live) - set(planned))
    require(not unexpected, f"{len(unexpected)} blobs appeared under the batch's jobs since it was planned "
                            f"(first: {unexpected[:1]}); stop and reconcile")
    for name, blob in live.items():
        require(blob["etag"] == planned[name]["etag"],
                f"{name} changed since the batch was planned; stop and reconcile")
    adopted = adopt_staged(staging, batch, [planned[name] for name in sorted(live)]) if staging else set()
    if staging or resumed:
        # Also when nothing was adopted: a job whose first directory moved and whose second did not
        # is copied into the first, and no copy syncs that directory's parent. A resume may find
        # copies a stopped run moved in but never made durable.
        sync_tree(batch)
    root, digests = batch / "handoff", batch / "handoff-sha256"
    by_job = {}
    for name in planned:
        by_job.setdefault(JOB_BLOB.fullmatch(name)[1], []).append(name)

    def copied(name):
        """Whether the archive holds the blob already: a resume re-reads what is there to check it.
        One that is gone from the store must be there. One just moved in was read in the staging."""
        if name in adopted:
            return True
        done = verified_copy(root / name, digests / (name + ".sha256"), planned[name])
        require(done or name in live, f"{name} is gone from the container but its archived copy is missing or wrong")
        return done

    def keep(name, data, etag):
        blob = planned[name]
        require(etag == blob["etag"], f"{name} changed while it was copied; stop and reconcile")
        require(len(data) == blob["size"], f"{name} copy is incomplete")
        if blob.get("md5"):
            require(base64.b64encode(hashlib.md5(data).digest()).decode() == blob["md5"],
                    f"{name} copy does not match its Content-MD5")
        write_atomic(root / name, data)
        write_atomic(digests / (name + ".sha256"), (sha256_bytes(data) + "\n").encode())
        # Read back: what was hashed is what was downloaded, and the blob is about to be deleted.
        require(verified_copy(root / name, digests / (name + ".sha256"), blob),
                f"the archived copy of {name} is not what was written; nothing of its job was deleted")

    def doomed(names):
        """The job's live blobs to delete, its record last, so a job is counted until all its
        blobs are archived."""
        return [(name, planned[name]["etag"]) for name in
                sorted(names, key=lambda name: (bool(RECORD_BLOB.fullmatch(name)), name)) if name in live]

    def archive_job(names):
        for name in names:
            if not copied(name):
                data, etag = container.get(name)
                keep(name, data, etag)
        return delete_blobs(container, doomed(names))

    def archive_group(group):
        """Several whole jobs at once, for a store that takes many objects to a request, so that a
        batch does not pay an ssh session or two for each job while the controller is paused.
        Every copy of the group is on disk and read back before its first delete."""
        names = [name for job in group for name in job]
        done = in_parallel(copied, names, FILE_WORKERS)
        todo = [name for name, there in zip(names, done) if not there]
        got = container.get_many([(name, planned[name]["size"]) for name in todo]) if todo else {}
        in_parallel(lambda name: keep(name, *got[name]), todo, FILE_WORKERS)
        return delete_blobs(container, [pair for job in group for pair in doomed(job)])

    if hasattr(container, "get_many") and hasattr(container, "delete_many"):
        deleted = sum(archive_group(group) for group in job_groups(list(by_job.values()), planned))
    else:
        deleted = sum(in_parallel(archive_job, list(by_job.values()), workers_for(container)))
    return {"deleted_now": deleted, "staged": len(adopted), "live": len(live)}


def archive_handoff(manifest, container, batch, resumed=False):
    """handoff_step and the whole-batch check after it, for a step that does both under its locks."""
    moved = handoff_step(manifest, container, batch, resumed=resumed)
    checked = verify_handoff(manifest, list_job_blobs(container), batch)
    return {**checked, "deleted_now": moved["deleted_now"]}


def after_counts(state_path):
    return {"state_sha256": sha256_file(state_path),
            **{f"state_{key}": value for key, value in state_counts(read_json(state_path)).items()}}


def dispatch_receipt(batch, manifest, manifest_sha, after, controller, handoff):
    receipt = {
        "schema_version": SCHEMA_VERSION, "step": "dispatch", "batch": batch.name, "complete": True,
        "finished_at": int(time.time()), "manifest_sha256": manifest_sha,
        "pages": len(manifest["pages"]), "jobs": len(manifest["jobs"]),
        "before": manifest["before"], "after": after, "controller": controller, "handoff": handoff,
    }
    write_json(batch / "receipts/dispatch.json", receipt)
    return receipt


def batch_manifest(batch, scheduler, config):
    """The planned batch's manifest, refused if it is another allocation's."""
    manifest = read_json(batch / "manifest.json")
    require(manifest["account"] == config["account"] and manifest["plan"] == config["plan"]
            and manifest["config_sha256"] == scheduler.digest(config),
            f"batch {batch.name} was planned for another allocation")
    # Planned with a newer batch_scheduler.py than the one here now: see plan_batch.
    require(not manifest.get("include_failed") or hasattr(scheduler, "archived_run_of"),
            f"batch {batch.name} has failed jobs and the batch_scheduler.py beside this tool predates "
            "--include-failed; update it first")
    return manifest


def finish_batch(scheduler, config, container, archive, batch):
    """The whole-batch check and the receipt of a batch whose blobs --short-pause archived and
    deleted. It reads the hand-off and changes nothing there or in the controller's state, which may
    have moved on since: every tick after the marker is written sees a batch that is gone."""
    with staging_lock(archive) as mine:
        require(mine, "a pre-copy or another --finish is running")
        manifest = batch_manifest(batch, scheduler, config)
        marker = read_json(batch / DRAINED)
        manifest_sha = sha256_file(batch / "manifest.json")
        require(marker["manifest_sha256"] == manifest_sha, f"batch {batch.name}'s manifest changed since it was drained")
        require(sha256_file(batch / "controller/state-entries.json") == marker["controller"]["archive_sha256"],
                f"batch {batch.name}'s archived state entries changed since it was drained")
        listed = list_job_blobs(container)
        checked = verify_handoff(manifest, listed, batch)
        journals = sum(1 for name in listed if RECORD_BLOB.fullmatch(name))
        return dispatch_receipt(batch, manifest, manifest_sha, {"journals": journals, **marker["after"]},
                                marker["controller"],
                                {**checked, "deleted_now": marker["deleted_now"], "staged": marker["staged"],
                                 "drained_at": marker["drained_at"]})


def dispatch(args):
    scheduler = load_scheduler()
    config = scheduler.load_config(args.config)
    require(config.get("app") != getattr(scheduler, "SURYA_APP_NAME", "usnm_surya"),
            "a Surya plan has no dispatch journals to archive")
    args.state_dir = args.state_dir.resolve()
    state_path = args.state_dir / "state.json"
    state = scheduler.with_refill_worker(read_json(state_path))
    require(state.get("config_sha256") == scheduler.digest(config),
            "the state directory belongs to another allocation; give the controller's own config")
    container = open_container(args, args.config, config)
    archive = args.archive_dir.resolve() if args.archive_dir else None
    if archive is not None:
        require(not archive.is_relative_to(args.state_dir), "--archive-dir must be outside --state-dir")
    if args.pre_copy:
        return pre_copy(args, scheduler, config, container, archive)
    if args.finish:
        batch, planned = open_batch(archive)
        if not planned or not (batch / DRAINED).is_file():
            emit({"event": "boinc_archive_dispatch", "schema_version": SCHEMA_VERSION, "apply": True, "batch": None,
                  "message": "no batch waits for its final check"})
            return 0
        emit({"event": "boinc_archive_dispatch", "apply": True,
              **finish_batch(scheduler, config, container, archive, batch)})
        return 0
    units = {"timer": unit_state(f"{args.controller_unit}.timer"),
             "service": unit_state(f"{args.controller_unit}.service")}
    lease = container.lease_state(LEASE_BLOB)
    now = time.time()
    controller = {**units, "lease": lease, "paused": controller_stopped(units) and lease in FREE_LEASE_STATES}
    if not args.apply:
        resume = None
        if archive is not None and archive.is_dir():
            batch, planned = open_batch(archive)
            if planned:
                manifest = read_json(batch / "manifest.json")
                resume = {"batch": batch.name, "pages": len(manifest["pages"]), "jobs": len(manifest["jobs"])}
        manifest, summary = plan_batch(scheduler, config, state, container, now, args)
        emit({"event": "boinc_archive_dispatch", "schema_version": SCHEMA_VERSION, "apply": False,
              "plan": config["plan"], "controller": controller, "resume": resume, **summary})
        return 0
    require_apply(args, units)
    require(archive is not None, "--apply needs --archive-dir")
    require(lease in FREE_LEASE_STATES, f"the controller lease is {lease}: a tick may be running")
    lock = args.state_dir / "controller.lock"
    with flocked([lock], existing=[lock], step="dispatch", plan=config["plan"]), leased(container, LEASE_BLOB):
        state = scheduler.with_refill_worker(read_json(state_path))
        batch, planned = open_batch(archive)
        if planned and (batch / DRAINED).is_file():
            # Its claims and blobs are gone and the controller may have ticked since: only check it.
            progress(f"finishing batch {batch.name}, which is already drained")
            emit({"event": "boinc_archive_dispatch", "apply": True,
                  **finish_batch(scheduler, config, container, archive, batch)})
            return 0
        live = None
        if planned:
            manifest = batch_manifest(batch, scheduler, config)
            # Another plan may have claimed a batch page since it was planned (#1713).
            claimed = sorted({page["page"] for page in manifest["pages"] if not page.get("penn_state")}
                             & other_plans_pages(scheduler, args))
            require(not claimed, f"{len(claimed)} of batch {batch.name}'s pages are claimed or selected by a "
                                 f"checked plan since it was planned (first: {claimed[0] if claimed else ''}); "
                                 "reconcile before resuming")
            failed = [page for page in manifest["pages"] if page.get("failed")]
            if failed:
                require(not args.short_pause, f"batch {batch.name} has failed pages, so --short-pause can't resume "
                                              "it: keep the controller paused until its bridge step has ended")
                # The controller may have run since it was planned.
                retries = list_retries(container)  # before the requests
                requested = retry_requested(list_job_blobs(container))
                again = sorted(page["page"] for page in failed
                               if asked_again(state, page["page"], page["jobs"], page["stamp"], requested, retries))
                require(not again, f"{len(again)} of batch {batch.name}'s failed pages were retried or superseded "
                                   f"since it was planned (first: {again[0] if again else ''}); reconcile before "
                                   "resuming")
            progress(f"resuming batch {batch.name}")
        else:
            manifest, summary = plan_batch(scheduler, config, state, container, now, args)
            outstanding_pages = summary["outstanding_pages"]
            require(outstanding_pages["error"] is None,
                    f"the journals and state don't agree already: {outstanding_pages['error']}")
            require(outstanding_pages["unchanged"], "archiving this batch would leave pages needing work again")
            passed_over = summary["ownership_conflicts"]
            if passed_over["pages"]:
                progress(f"warning: passed over {passed_over['pages']} claimed pages in an ownership conflict "
                         f"(first: {passed_over['first'][0]}); their journals stay, reconcile them "
                         "(archive_history.py reconcile, #1685)")
            if not manifest["pages"]:
                emit({"event": "boinc_archive_dispatch", "schema_version": SCHEMA_VERSION, **summary,
                      "apply": True, "batch": None, "message": "no page is drained and old enough to archive"})
                return 0
            need = summary["batch"]["bytes"] * 1.1 + (64 << 20)
            archive.mkdir(parents=True, exist_ok=True, mode=0o700)
            require(shutil.disk_usage(archive).free > need, "not enough free space in --archive-dir for the batch")
            write_json(batch / "manifest.json", manifest)
            progress(f"planned batch {batch.name}: {len(manifest['pages'])} pages, {len(manifest['jobs'])} jobs")
            if args.short_pause:
                # Listed moments ago under this lock; every delete is still tied to the ETag.
                live = {blob["name"]: blob for blob in manifest["blobs"]}
        manifest_sha = sha256_file(batch / "manifest.json")
        if any(page.get("failed") for page in manifest["pages"]):
            # The state is on this host, so no fenced step guards it. Without the lock an operator's
            # retry may have started since the retries were listed.
            container.confirm_lock()
        controller_result = controller_step(manifest, state_path, batch)
        progress(f"batch {batch.name}: controller state archived")
        if args.short_pause:
            with staging_lock(archive) as mine:
                staging = None
                try:
                    require(mine, "the staging is in use or cannot be locked")
                    staging = staging_dir(archive)
                except (Refused, OSError) as error:
                    progress(f"warning: {error}; every blob is copied now")
                moved = handoff_step(manifest, container, batch, live, staging, planned)
            if moved["deleted_now"] != moved["live"] or manifest.get("kept_blobs"):
                # Something else removed a blob meanwhile, or the batch leaves pages' only readings
                # in the hand-off: look before the controller goes on.
                left = left_in_handoff(manifest, list_job_blobs(container))
                require(not left, f"{len(left)} of the batch's blobs are still in the container")
            drained = {"schema_version": SCHEMA_VERSION, "step": "dispatch", "batch": batch.name,
                       "manifest_sha256": manifest_sha, "drained_at": int(time.time()),
                       "deleted_now": moved["deleted_now"], "staged": moved["staged"],
                       "controller": controller_result, "after": after_counts(state_path)}
            write_json(batch / DRAINED, drained)
            receipt = {**drained, "complete": False, "drained": True,
                       "pages": len(manifest["pages"]), "jobs": len(manifest["jobs"])}
        else:
            handoff_result = archive_handoff(manifest, container, batch, resumed=planned)
            after = after_counts(state_path)
            journals = sum(1 for name in list_job_blobs(container) if RECORD_BLOB.fullmatch(name))
            receipt = dispatch_receipt(batch, manifest, manifest_sha, {"journals": journals, **after},
                                       controller_result, handoff_result)
    emit({"event": "boinc_archive_dispatch", "apply": True, **receipt})
    return 0


# --- restore-held: held pages back into the hand-off and the controller state ------------------


def restore_plan(manifest, batch, state, wanted):
    """The batch's held pages to restore (all, or those in `wanted`), each with its blobs, as
    (pages, done): `done` are pages already back (claimed, no archived_held entry)."""
    held = {page["page"]: page for page in manifest["pages"] if page.get("held")}
    require(held, f"batch {batch.name} archived no held page")
    if wanted:
        unknown = sorted(set(wanted) - set(held))
        require(not unknown, f"{len(unknown)} pages are not held pages of batch {batch.name} (first: {unknown[:1]})")
    tombstones = manifest["state"].get(ARCHIVED_HELD, {})
    live = state.get(ARCHIVED_HELD, {})
    pages, done = [], []
    for name in sorted(set(wanted or held)):  # a page named twice is restored once
        page = held[name]
        if name not in live and name in state.get("claims", {}):
            done.append(name)
            continue
        require(live.get(name) == tombstones.get(name),
                f"{name} is not archived_held for this batch's job; stop and reconcile")
        require(name not in state.get("claims", {}), f"{name} is claimed again; stop and reconcile")
        pages.append(page)
    return pages, done, archived_blobs(manifest, batch, pages)


def archived_blobs(manifest, batch, pages):
    """The blobs to put back for `pages`, by job, their archived copies checked."""
    blobs = {}
    jobs = {job for page in pages for job in page["jobs"]}
    for blob in manifest["blobs"]:
        job = JOB_BLOB.fullmatch(blob["name"])[1]
        if job in jobs:
            path, digest_path = batch / "handoff" / blob["name"], batch / "handoff-sha256" / (blob["name"] + ".sha256")
            require(verified_copy(path, digest_path, blob),
                    f"the archived copy of {blob['name']} is missing or no longer matches its sha256")
            blobs.setdefault(job, []).append(blob)
    require(all(f"dispatch/jobs/{page['jobs'][-1]}/record.json" in {b["name"] for b in blobs.get(page["jobs"][-1], [])}
                for page in pages), "the batch's archive lacks a page's journal")
    return blobs


def restored_copy(container, batch, blob, there):
    """Whether the blob in the container is the archived copy: its size, and its Content-MD5 when
    both the archive and the store have one, else its bytes against the sha256 taken when it was
    archived (the BOINC host's store lists no Content-MD5, #1367)."""
    if there is None or there["size"] != blob["size"]:
        return False
    if blob.get("md5") and there.get("md5"):
        return there["md5"] == blob["md5"]
    data, etag = container.get(blob["name"])
    digest = (batch / "handoff-sha256" / (blob["name"] + ".sha256")).read_text().strip()
    return etag == there["etag"] and sha256_bytes(data) == digest


def restore_room(scheduler, state, pages, blobs, live):
    """The claims and journals after the restore, and whether both stay within the controller's
    caps: a restore past them would stop the next tick."""
    claims = len(state.get("claims", {})) + len(pages)
    journals = sum(1 for name in live if RECORD_BLOB.fullmatch(name)) + sum(
        1 for items in blobs.values() for blob in items
        if RECORD_BLOB.fullmatch(blob["name"]) and blob["name"] not in live)
    return {"claims_after": claims, "journals_after": journals,
            "fits": claims <= scheduler.MAX_JOBS and journals <= scheduler.MAX_JOBS}


def put_back(container, batch, blobs, live):
    """Uploads each job's archived blobs that aren't in the hand-off, its journal last, then checks
    every one there. Returns how many it wrote and the hand-off's listing afterwards."""
    def restore_job(items):
        written = 0
        # The journal goes last, so the controller sees the job only once all of it is back.
        for blob in sorted(items, key=lambda blob: (bool(RECORD_BLOB.fullmatch(blob["name"])), blob["name"])):
            there = live.get(blob["name"])
            if there is None:
                written += container.upload(blob["name"], (batch / "handoff" / blob["name"]).read_bytes(),
                                            blob.get("md5"))
            else:
                require(restored_copy(container, batch, blob, there),
                        f"{blob['name']} is in the container but isn't the archived copy; stop and reconcile")
        return written

    written = sum(in_parallel(restore_job, list(blobs.values()), workers_for(container)))
    live = list_job_blobs(container)
    for items in blobs.values():
        for blob in items:
            require(restored_copy(container, batch, blob, live.get(blob["name"])),
                    f"{blob['name']} did not come back as archived; nothing in the state changed")
    return written, live


def open_restore(args):
    """What a restore starts from, with the batch checked: (scheduler, config, state_path, batch,
    manifest, entries, container, units, lease)."""
    scheduler = load_scheduler()
    config = scheduler.load_config(args.config)
    args.state_dir = args.state_dir.resolve()
    state_path = args.state_dir / "state.json"
    state = scheduler.with_refill_worker(read_json(state_path))
    require(state.get("config_sha256") == scheduler.digest(config),
            "the state directory belongs to another allocation; give the controller's own config")
    require(BATCH_NAME.fullmatch(args.batch), "--batch is a batch number such as 0011")
    batch = args.archive_dir.resolve() / "batches" / args.batch
    manifest = read_json(batch / "manifest.json")
    receipt = read_json(batch / "receipts/dispatch.json")
    require(receipt.get("complete") is True and receipt.get("manifest_sha256") == sha256_file(batch / "manifest.json"),
            f"batch {batch.name}'s dispatch step is not complete; finish it first")
    require(manifest["account"] == config["account"] and manifest["plan"] == config["plan"]
            and manifest["config_sha256"] == scheduler.digest(config),
            f"batch {batch.name} was archived for another allocation")
    entries = read_json(batch / "controller/state-entries.json")
    require(entries == manifest["state"], "controller/state-entries.json no longer matches the manifest")
    container = open_container(args, args.config, config)
    units = {"timer": unit_state(f"{args.controller_unit}.timer"),
             "service": unit_state(f"{args.controller_unit}.service")}
    return (scheduler, config, state_path, batch, manifest, entries, container, units,
            container.lease_state(LEASE_BLOB))


def restore_held(args):
    scheduler, config, state_path, batch, manifest, entries, container, units, lease = open_restore(args)
    state = scheduler.with_refill_worker(read_json(state_path))
    pages, done, blobs = restore_plan(manifest, batch, state, args.page)
    summary = {"batch": batch.name, "pages": len(pages), "already_restored": len(done),
               "blobs": sum(len(items) for items in blobs.values()),
               "bytes": sum(blob["size"] for items in blobs.values() for blob in items),
               **restore_room(scheduler, state, pages, blobs, list_job_blobs(container))}
    if not args.apply:
        emit({"event": "boinc_archive_restore_held", "schema_version": SCHEMA_VERSION, "apply": False,
              "controller": {**units, "lease": lease}, **summary})
        return 0
    require_apply(args, units)
    require(lease in FREE_LEASE_STATES, f"the controller lease is {lease}: a tick may be running")
    lock = args.state_dir / "controller.lock"
    with flocked([lock], existing=[lock], step="restore-held", plan=config["plan"]), leased(container, LEASE_BLOB):
        state = scheduler.with_refill_worker(read_json(state_path))
        pages, done, blobs = restore_plan(manifest, batch, state, args.page)
        live = list_job_blobs(container)
        room = restore_room(scheduler, state, pages, blobs, live)
        require(room["fits"], f"restoring would leave {room['claims_after']} claims and {room['journals_after']} "
                              f"journals, past the controller's cap of {scheduler.MAX_JOBS}: restore fewer pages "
                              "with --page, or archive drained history first")
        written, live = put_back(container, batch, blobs, live)
        # Then the state: the claim comes back with its journal already there (a claim without
        # one would be exported again), and the archived_held entry goes.
        after = json.loads(json.dumps(state))
        for page in pages:
            for key in ("claims", "selected"):
                if page["page"] in entries[key]:
                    after.setdefault(key, {})[page["page"]] = entries[key][page["page"]]
            for key in ("held_since", "dead_lettered"):
                for job in page["jobs"]:
                    if job in entries[key]:
                        after.setdefault(key, {})[job] = entries[key][job]
            after[ARCHIVED_HELD].pop(page["page"])
        if pages:
            write_atomic(state_path, (json.dumps(after, sort_keys=True) + "\n").encode())
        journals = sum(1 for name in live if RECORD_BLOB.fullmatch(name))
        result = {
            "schema_version": SCHEMA_VERSION, "step": "restore-held", "batch": batch.name, "complete": True,
            "finished_at": int(time.time()), "manifest_sha256": sha256_file(batch / "manifest.json"),
            "restored_pages": sorted(page["page"] for page in pages), "already_restored": done,
            "blobs_written": written, "journals": journals, "state_sha256": sha256_file(state_path),
            **{f"state_{key}": value for key, value in state_counts(after).items()},
        }
        write_json(batch / "receipts" / f"restore-held-{result['finished_at']}.json", result)
    emit({"event": "boinc_archive_restore_held", "apply": True,
          **{key: value for key, value in result.items() if key != "restored_pages"},
          "restored": len(result["restored_pages"])})
    return 0


def penn_state_plan(manifest, batch, container, live, wanted):
    """The batch's Penn State pages to restore (all, or those in `wanted`) and their blobs, refused
    unless the results the batch left in the hand-off are still there, byte for byte (#1592)."""
    pages = [page for page in manifest["pages"] if page.get("penn_state")]
    require(pages, f"batch {batch.name} archived no Penn State page")
    if wanted:
        unknown = sorted(set(wanted) - {page["page"] for page in pages})
        require(not unknown, f"{len(unknown)} pages are not Penn State pages of batch {batch.name} "
                             f"(first: {unknown[:1]})")
        pages = [page for page in pages if page["page"] in wanted]
    jobs = {page["jobs"][0] for page in pages}
    kept = [blob for blob in manifest["kept_blobs"] if JOB_BLOB.fullmatch(blob["name"])[1] in jobs]
    planned = {blob["name"] for blob in kept}
    changed = [blob["name"] for blob in kept if live.get(blob["name"], {}).get("size") != blob["size"]]
    changed += [name for name, blob in live.items()
                if blob["job"] in jobs and name.startswith(accepted_root(blob["job"])) and name not in planned]
    # Moved to another disk, a file has another ETag and the same bytes.
    moved = [] if changed else [blob for blob in kept if live[blob["name"]]["etag"] != blob["etag"]]
    for group in job_groups([[blob["name"]] for blob in moved], live):
        got = fetch_blobs(container, [(name, live[name]["size"]) for names in group for name in names],
                          workers_for(container))
        changed += [blob["name"] for blob in moved
                    if blob["name"] in got and sha256_bytes(got[blob["name"]][0]) != blob["sha256"]]
    require(not changed, f"{len(changed)} accepted/ files are not as the batch left them (first: {changed[:1]}); "
                         "stop and reconcile")
    return pages, archived_blobs(manifest, batch, pages)


def restore_penn_state(args):
    """Puts a batch's Penn State records back beside their results. No plan has a claim of such a
    page, so no controller state changes: the lock only keeps the hand-off and the cap still."""
    scheduler, config, state_path, batch, manifest, _, container, units, lease = open_restore(args)

    def plan():
        live = list_job_blobs(container)
        pages, blobs = penn_state_plan(manifest, batch, container, live, args.page)
        room = restore_room(scheduler, {}, [], blobs, live)
        return pages, blobs, live, {"journals_after": room["journals_after"], "fits": room["fits"]}

    pages, blobs, live, room = plan()
    summary = {"batch": batch.name, "pages": len(pages), "blobs": sum(len(items) for items in blobs.values()),
               "bytes": sum(blob["size"] for items in blobs.values() for blob in items),
               "already_there": sum(1 for items in blobs.values() for blob in items if blob["name"] in live), **room}
    if not args.apply:
        emit({"event": "boinc_archive_restore_penn_state", "schema_version": SCHEMA_VERSION, "apply": False,
              "controller": {**units, "lease": lease}, **summary})
        return 0
    require_apply(args, units)
    require(lease in FREE_LEASE_STATES, f"the controller lease is {lease}: a tick may be running")
    lock = args.state_dir / "controller.lock"
    with flocked([lock], existing=[lock], step="restore-penn-state", plan=config["plan"]), \
            leased(container, LEASE_BLOB):
        pages, blobs, live, room = plan()
        require(room["fits"], f"restoring would leave {room['journals_after']} journals, past the controller's cap "
                              f"of {scheduler.MAX_JOBS}: restore fewer pages with --page, or archive drained "
                              "history first")
        written, live = put_back(container, batch, blobs, live)
        result = {
            "schema_version": SCHEMA_VERSION, "step": "restore-penn-state", "batch": batch.name, "complete": True,
            "finished_at": int(time.time()), "manifest_sha256": sha256_file(batch / "manifest.json"),
            "restored_pages": sorted(page["page"] for page in pages), "blobs_written": written,
            "journals": sum(1 for name in live if RECORD_BLOB.fullmatch(name)),
        }
        write_json(batch / "receipts" / f"restore-penn-state-{result['finished_at']}.json", result)
    emit({"event": "boinc_archive_restore_penn_state", "apply": True,
          **{key: value for key, value in result.items() if key != "restored_pages"},
          "restored": len(result["restored_pages"])})
    return 0


# --- reconcile: a draining plan's stranded pages, given back (#1685) ---------------------------

RECONCILE_KINDS = ("dead-lettered", "journal-less", "unsubmitted")
# Asked for by name and alone (#1981): the pages it gives back are the ones the plan has no claim of.
STRANDED_RETRY = "stranded-retry"
RECONCILE_LISTED = 500


class Plan:
    """One controller plan: its config, its state directory and the state in it, checked to be
    the config's own."""

    def __init__(self, scheduler, config_path, state_dir):
        self.config = scheduler.load_config(config_path)
        self.state_dir = state_dir.resolve()
        self.state_path = self.state_dir / "state.json"
        self.state = scheduler.with_refill_worker(read_json(self.state_path))
        self.name = self.config["plan"]
        require(self.state.get("config_sha256") == scheduler.digest(self.config),
                f"{state_dir} is not {config_path}'s state directory (the state belongs to another allocation)")

    def reload(self, scheduler):
        self.state = scheduler.with_refill_worker(read_json(self.state_path))
        require(self.state.get("config_sha256") == scheduler.digest(self.config),
                f"{self.state_path} changed allocation; stop and reconcile by hand")


def plan_deadline_retries(plans, states=None):
    """Plan -> its state's deadline_retries (#1417), from the states given or each plan's own:
    how a re-read list follows another plan's deadline retries (reread_past_jobs, #2122)."""
    return {plan.name: (states or {}).get(plan.name, plan.state).get("deadline_retries") or {}
            for plan in plans}


def ownership(scheduler, plans, records, states=None):
    """Each plan's own owned_records on the journals and states given, as a tick runs it before
    any export, with no page passed over: {plan: {"ok", "owned"} or {"ok": False, "error"}}."""
    out = {}
    siblings = plan_deadline_retries(plans, states)
    for plan in plans:
        state = (states or {}).get(plan.name, plan.state)
        config = plan.config
        if config.get("source") == "queue":
            config = {**config, "pages": claimed_pages(state)}
        try:
            owned = scheduler.owned_records(config, records, state.get("deadline_retries"),
                                            sibling_deadline_retries=siblings)
            out[plan.name] = {"ok": True, "owned": len(owned)}
        except ValueError as error:
            out[plan.name] = {"ok": False, "error": str(error)}
    return out


def collisions(scheduler, plans, records, states=None):
    """The pages a plan has claimed (or, with a fixed list, allocated) that another plan's
    journal is for: the conflicts a queue-fed tick passes over. A journal the plan's re-read
    list reads past (batch_scheduler.reread_past_jobs, #2122, judged by its retry lineage's
    current job, deadline retries included) is none: the tick passes over it too."""
    siblings = plan_deadline_retries(plans, states)
    journals = {}
    for record in records:
        journals.setdefault(record["job"]["message"]["page"], []).append(record)
    found = []
    for plan in plans:
        state = (states or {}).get(plan.name, plan.state)
        pages = claimed_pages(state) if plan.config.get("source") == "queue" else plan.config.get("pages", [])
        read_past = scheduler.reread_past_jobs(plan.config, records, siblings)
        for page in pages:
            others = sorted({record["plan"] for record in journals.get(page["page"], [])
                             if record["plan"] != plan.name
                             and (record["plan"], record["job"]["id"]) not in read_past})
            if others:
                found.append({"page": page["page"], "allocated_to": plan.name, "journals_of": others})
    return sorted(found, key=lambda item: (item["page"], item["allocated_to"]))


def read_bridge_jobs(path):
    """The job ids in a listing of the bridge's $HANDOFF_DIR/jobs (e.g. `ls`), one per word;
    anything that isn't a job id is left out."""
    require(path.is_file() and not path.is_symlink(), f"{path} must be a regular file")
    jobs = {word for word in path.read_text().split() if ID.fullmatch(word)}
    require(jobs, f"{path} lists no bridge job: give a listing of the BOINC host's $HANDOFF_DIR/jobs")
    return jobs


def stranded(scheduler, plan, blobs, records, bridge, kinds):
    """The draining plan's claimed pages that nothing will move again, by kind, and the pages
    passed over with why:
      dead-lettered  the page's only journal of this plan is a failed root it dead-lettered,
                     with no retry, superseding letter or deadline retry;
      journal-less   claimed, with no journal of this plan (a draining tick never exports);
      unsubmitted    the only journal is a reserved root that never reached BOINC: no bridge
                     journal (the bridge writes one before create_work), no spool output and
                     not kept by a held scope (a draining tick never submits)."""
    state = plan.state
    letters, retries = state.get("dead_lettered", {}), state.get("deadline_retries", {})
    archived = state.get(ARCHIVED_HELD, {})
    mine = {}
    for record in records:
        if record["plan"] == plan.name:
            mine.setdefault(record["job"]["message"]["page"], []).append(record)
    extra = {}
    for name, blob in blobs.items():
        if name.startswith("spool/") or "/superseding/" in name or "/deadline-retry/" in name:
            extra.setdefault(blob["job"], set()).add(name.split("/")[0] if name.startswith("spool/")
                                                      else name.split("/")[3])
    found = {kind: [] for kind in RECONCILE_KINDS}
    skipped = {}

    def skip(reason, page):
        skipped.setdefault(reason, []).append(page)

    for page, claim in sorted(state.get("claims", {}).items()):
        history = mine.get(page, [])
        if not history:
            if "journal-less" not in kinds:
                continue
            if page in archived:
                skip("journal_less_archived_held", page)
            elif isinstance(claim, dict) and "source_truncated" in claim:
                skip("journal_less_source_truncated", page)  # a tick dead-letters it, draining or not
            else:
                found["journal-less"].append({"page": page, "jobs": []})
            continue
        if len(history) != 1:
            if any(record["stage"] in ("failed", "reserved") for record in history):
                skip("several_journals", page)
            continue
        record = history[0]
        job = record["job"]["id"]
        if record["stage"] == "failed" and "dead-lettered" in kinds:
            if record.get("retry"):
                skip("failed_retry", page)
            elif job not in letters:
                skip("failed_not_dead_lettered", page)
            elif job in retries or (isinstance(claim, dict) and claim.get("supersedes")) \
                    or extra.get(job, set()) & {"superseding", "deadline-retry"}:
                skip("failed_retried_or_superseded", page)
            else:
                found["dead-lettered"].append({"page": page, "jobs": [job]})
        elif record["stage"] == "reserved" and "unsubmitted" in kinds:
            if record.get("retry"):
                skip("reserved_retry", page)
            elif scheduler.kept_by_policy(record):
                skip("reserved_held_by_scope", page)
            elif job in bridge:
                skip("reserved_with_bridge_journal", page)
            elif "spool" in extra.get(job, set()):
                skip("reserved_with_spool_output", page)
            else:
                found["unsubmitted"].append({"page": page, "jobs": [job]})
    return found, {reason: sorted(pages) for reason, pages in sorted(skipped.items())}


def stranded_retries(scheduler, plan, blobs, records, bridge):
    """The plan's reviewed retries stranded outside its allocation (#1981), and the pages passed
    over with why. Such a page has no claim in the plan's state, and the plan's journals of it
    are one lineage (or the child alone) that ends in a reserved retry child that never reached BOINC: no bridge
    journal, no spool output, not kept by a held scope, and no selected, held_since or
    dead_lettered entry left in the plan's state. A tick refuses every journal of that
    lineage (the page is not allocated to the plan), so all of them leave the live hand-off: the
    child, and the failed parents a retry wrote back beside it."""
    state = plan.state
    claims = state.get("claims", {})
    mine = {}
    for record in records:
        page = record["job"]["message"]["page"]
        if record["plan"] == plan.name and page not in claims:
            mine.setdefault(page, []).append(record)
    spooled = {blob["job"] for name, blob in blobs.items() if name.startswith("spool/")}
    found, skipped = [], {}
    for page, history in sorted(mine.items()):
        # One lineage from its root, or the child alone where no parent was written back.
        chain = lineage(history) or (history if len(history) == 1 else None)
        child = chain[-1] if chain else None
        if child is None or not child.get("retry") or child["stage"] != "reserved":
            reason = "unclaimed_not_a_reserved_retry"
        elif scheduler.kept_by_policy(child):
            reason = "reserved_held_by_scope"
        elif child["job"]["id"] in bridge:
            reason = "reserved_with_bridge_journal"
        elif child["job"]["id"] in spooled:
            reason = "reserved_with_spool_output"
        elif page in state.get("selected", {}) or any(
                record["job"]["id"] in state.get(key, {})
                for key in ("held_since", "dead_lettered") for record in chain):
            # This kind changes no controller state: an entry the plan still keeps for the page
            # or one of the lineage's jobs is for a person to look at first.
            reason = "unclaimed_with_controller_state"
        else:
            found.append({"page": page, "jobs": sorted(record["job"]["id"] for record in chain),
                          "child": child["job"]["id"]})
            continue
        skipped.setdefault(reason, []).append(page)
    return {STRANDED_RETRY: found}, {reason: sorted(pages) for reason, pages in sorted(skipped.items())}


def apart_from(records, pages):
    """The journals of every page but `pages`."""
    pages = set(pages)
    return [record for record in records if record["job"]["message"]["page"] not in pages]


def first_attempts(scheduler, plans, target, chosen, records, bridge):
    """Each given-back page's first attempt, for whoever requests the page again (#2339). A first
    attempt's job id leaves out the plan and the queue time, so a plan with the same engine
    (image and page deadline among it) builds that id again for the same page, batch version
    and scan, and BOINC keeps the failed workunit of that name. `same_image` names the other
    plans given whose image is the first attempt's: a different image is a different id.
    `root` is None where the first attempt's journal is not in the hand-off (`first_parent` is
    then the job the earliest journal here retried)."""
    by_id = {record["job"]["id"]: record for record in records}
    out = []
    for item in chosen:
        lineage_records = [by_id[job] for job in item["jobs"]]
        roots = [record for record in lineage_records if not record.get("retry")]
        if not roots:
            parents = sorted({record["retry"].get("previous_job") for record in lineage_records}
                             - set(item["jobs"]) - {None})
            out.append({"page": item["page"], "root": None, "first_parent": parents[0] if parents else None})
            continue
        job = roots[0]["job"]
        engine = job.get("engine", {})
        out.append({"page": item["page"], "root": job["id"], "image": engine.get("image"),
                    "timeout_secs": engine.get("timeout_secs"), "bridge_journal": job["id"] in bridge,
                    "same_image": sorted(plan.name for plan in plans
                                         if plan is not target
                                         and engine.get("image") in scheduler.worker_pins(plan.config))})
    return out


def plan_reconcile(scheduler, target, plans, container, bridge, args):
    """The manifest of what reconcile moves out of the draining plan, and a summary with every
    plan's owned_records before and after."""
    blobs = list_job_blobs(container)
    records = read_records(container, blobs)
    if args.kinds == [STRANDED_RETRY]:
        found, skipped = stranded_retries(scheduler, target, blobs, records, bridge)
        # Every page the plan has a journal of and no claim of, before --page narrows the lists.
        unclaimed = {item["page"] for item in found[STRANDED_RETRY]} | {
            page for pages in skipped.values() for page in pages}
        other = sorted(set(args.page or []) - {item["page"] for item in found[STRANDED_RETRY]})
        require(not other, f"not a reserved retry child outside {target.name}'s allocation that never reached "
                           f"BOINC: {other[:5]}; nothing was changed")
    else:
        found, skipped = stranded(scheduler, target, blobs, records, bridge, args.kinds)
        unclaimed = None
    only = set(args.page or [])
    if only:
        found = {kind: [item for item in items if item["page"] in only] for kind, items in found.items()}
        skipped = {reason: [page for page in pages if page in only] for reason, pages in skipped.items()}
        skipped = {reason: pages for reason, pages in skipped.items() if pages}
    chosen = sorted((dict(item, kind=kind) for kind, items in found.items() for item in items),
                    key=lambda item: item["page"])
    jobs = sorted(job for item in chosen for job in item["jobs"])
    require(len(set(jobs)) == len(jobs), "a job belongs to two pages; reconcile the journals by hand")
    state = target.state
    entries = {key: {} for key in STATE_KEYS}
    for item in chosen:
        for key in ("claims", "selected"):
            if item["page"] in state.get(key, {}):
                entries[key][item["page"]] = state[key][item["page"]]
        for key in ("held_since", "dead_lettered"):
            for job in item["jobs"]:
                if job in state.get(key, {}):
                    entries[key][job] = state[key][job]
    entries["published"] = 0
    jobset = set(jobs)
    plan_blobs = sorted(({key: blob[key] for key in ("name", "etag", "size", "md5")}
                         for blob in blobs.values() if blob["job"] in jobset), key=lambda blob: blob["name"])
    require(sum(1 for blob in plan_blobs if RECORD_BLOB.fullmatch(blob["name"])) == len(jobs),
            "every job to move needs its record.json")
    after_state = without(state, entries)
    after_states = {target.name: after_state}
    remaining = [record for record in records if record["job"]["id"] not in jobset]
    manifest = {
        "schema_version": SCHEMA_VERSION, "kind": "usnm-boinc-reconcile", "created_at": int(time.time()),
        "account": target.config["account"], "plan": target.name,
        "config_sha256": scheduler.digest(target.config), "kinds": sorted(args.kinds),
        "checked_plans": sorted(plan.name for plan in plans),
        "named_pages": sorted(args.page),
        "checked_plan_digests": {plan.name: scheduler.digest(plan.config) for plan in plans},
        "bridge_jobs": None if bridge is None else {"listed": len(bridge),
                                                    "sha256": sha256_file(args.bridge_jobs)},
        "pages": chosen, "jobs": jobs, "blobs": plan_blobs, "state": entries,
        "before": {"journals": sum(1 for name in blobs if RECORD_BLOB.fullmatch(name)), "blobs": len(blobs),
                   "state_sha256": sha256_file(target.state_path),
                   **{f"state_{key}": value for key, value in state_counts(state).items()}},
    }
    before_collisions = collisions(scheduler, plans, records)
    after_collisions = collisions(scheduler, plans, remaining, after_states)
    # Journal-less pages whose journal belongs to another plan: the only pages a live plan may give back.
    owned_elsewhere = {item["page"] for item in before_collisions if item["allocated_to"] == target.name}
    summary = {
        "plan": target.name, "kinds": sorted(args.kinds),
        "found": {kind: len(items) for kind, items in found.items()},
        "pages": {kind: [item["page"] for item in items][:RECONCILE_LISTED] for kind, items in found.items()},
        "skipped": {reason: {"count": len(pages), "first": pages[:5]} for reason, pages in skipped.items()},
        "jobs": len(jobs), "blobs": len(plan_blobs), "bytes": sum(blob["size"] for blob in plan_blobs),
        "state_entries": {key: len(entries[key]) for key in STATE_KEYS},
        "after": {"journals": manifest["before"]["journals"] - len(jobs),
                  **{f"state_{key}": value for key, value in state_counts(after_state).items()}},
        "collisions": {"before": len(before_collisions), "after": len(after_collisions),
                       "first_before": before_collisions[:20], "first_after": after_collisions[:20]},
        "owned_records": {"before": ownership(scheduler, plans, records),
                          "after": ownership(scheduler, plans, remaining, after_states)},
    }
    if unclaimed is not None:
        # The pages this kind leaves alone that a plan refuses afterwards (#2339): the plan's other
        # unclaimed journals, and pages two plans collide on. The run changes nothing of them, so
        # each was refused before as well. The run's own pages are never among them.
        left = sorted((unclaimed | {item["page"] for item in after_collisions})
                      - {item["page"] for item in chosen})
        manifest["left_pages"] = left
        summary["left_refusing"] = {
            "count": len(left), "pages": left[:RECONCILE_LISTED],
            "owned_records": ownership(scheduler, plans, apart_from(remaining, left), after_states)}
        summary["first_attempts"] = first_attempts(scheduler, plans, target, chosen, records, bridge)[:RECONCILE_LISTED]
    if args.confirm_collision_only:
        # All or nothing: a named page the kind filter or the finders left out is refused too,
        # not silently dropped while the others are applied.
        named_out = set(args.page) - {item["page"] for item in chosen}
        summary["not_collisions"] = sorted(named_out | {item["page"] for item in chosen
                                           if item["kind"] != "journal-less" or item["page"] not in owned_elsewhere})
    return manifest, summary


def projected_ownership(scheduler, plans, target, manifest, container):
    """ownership() on the journals and states as a planned run leaves them, from wherever a
    stopped run got to: the run's state entries out of the draining plan's state (if still
    there) and its jobs out of the hand-off. The pages the run was planned to leave refusing
    (`left_pages`, #2339) are left out."""
    entries = manifest["state"]
    state = target.state
    if any(name in state.get(key, {}) for key in STATE_KEYS for name in entries[key]):
        state = without(state, entries)
    gone = set(manifest["jobs"])
    records = [record for record in read_records(container, list_job_blobs(container))
               if record["job"]["id"] not in gone]
    return ownership(scheduler, plans, apart_from(records, manifest.get("left_pages", [])), {target.name: state})


def reconcile_dirs(archive):
    root = archive / "reconcile"
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir() and BATCH_NAME.fullmatch(path.name))


def open_reconcile(archive):
    """The run to work on: the newest one if it never finished, else a new one."""
    existing = reconcile_dirs(archive)
    for path in existing[:-1]:
        require((path / "receipts/reconcile.json").is_file(),
                f"reconcile run {path.name} has no receipt; only the newest run can be unfinished")
    if existing and not (existing[-1] / "receipts/reconcile.json").is_file():
        return existing[-1], (existing[-1] / "manifest.json").is_file()
    number = int(existing[-1].name) + 1 if existing else 1
    return archive / "reconcile" / f"{number:04d}", False


def reconcile(args):
    """Gives back a draining (or retired) plan's stranded claimed pages, so a live plan that
    claims their messages again isn't passed over or refused (#1685)."""
    scheduler = load_scheduler()
    target = Plan(scheduler, args.config, args.state_dir)
    require(target.config.get("source") == "queue", "only a queue-fed plan has claims to reconcile")
    require(len(args.check_config or []) == len(args.check_state_dir or []),
            "give each --check-config its --check-state-dir, in the same order")
    plans = [target] + [Plan(scheduler, config, state_dir)
                        for config, state_dir in zip(args.check_config or [], args.check_state_dir or [])]
    names = [plan.name for plan in plans]
    require(len(set(names)) == len(names), f"a plan is given twice: {sorted(names)}")
    require(len({plan.state_dir for plan in plans}) == len(plans), "two plans share a state directory")
    for plan in plans:
        require(plan.config["account"] == target.config["account"],
                f"{plan.name} uses another hand-off account; reconcile plans of one container together")
        # Journals and claims of a local hand-off live under handoff_root, not in Azure: reading
        # the container would miss them and leave a journal behind for a claim it gives back.
        require("handoff_root" not in plan.config,
                f"{plan.name} uses a local handoff_root; reconcile reads only the Azure hand-off")
    args.kinds = sorted(set(args.kind or RECONCILE_KINDS))
    args.page = sorted(set(args.page or []))
    require(not args.confirm_collision_only or args.page, "--confirm-collision-only needs --page")
    retries_only = args.kinds == [STRANDED_RETRY]
    require(retries_only or STRANDED_RETRY not in args.kinds,
            f"--kind {STRANDED_RETRY} is given alone: it gives back pages the plan has no claim of")
    require(not retries_only or not args.confirm_collision_only,
            f"--kind {STRANDED_RETRY} needs --confirm-plan-draining, not --confirm-collision-only")
    require(retries_only or args.expect_left_refusing is None,
            f"--expect-left-refusing is for --kind {STRANDED_RETRY} only")

    def require_claimed():
        claims = set(target.state.get("claims", {}))
        if retries_only:
            held = sorted(set(args.page) & claims)
            require(not held, f"{target.name} holds a claim on {held[:5]}: --kind {STRANDED_RETRY} gives back "
                              "only pages outside the plan's allocation; nothing was changed")
            return
        unknown = sorted(set(args.page) - claims)
        require(not unknown, f"{target.name} has no claim on {unknown[:5]}: nothing was changed")

    if not args.apply:
        require_claimed()
    bridge = None
    if "unsubmitted" in args.kinds or retries_only:
        require(args.bridge_jobs is not None,
                "--bridge-jobs is needed to find unsubmitted jobs (or leave out --kind unsubmitted)")
        bridge = read_bridge_jobs(args.bridge_jobs)
    container = open_container(args, args.config, target.config)
    units = {"timer": unit_state(f"{args.controller_unit}.timer"),
             "service": unit_state(f"{args.controller_unit}.service")}
    lease = container.lease_state(LEASE_BLOB)
    controller = {**units, "lease": lease, "paused": controller_stopped(units) and lease in FREE_LEASE_STATES}
    archive = args.archive_dir.resolve() if args.archive_dir else None
    if archive is not None:
        for plan in plans:
            require(not archive.is_relative_to(plan.state_dir), "--archive-dir must be outside every --state-dir")
    if not args.apply:
        _, summary = plan_reconcile(scheduler, target, plans, container, bridge, args)
        emit({"event": "boinc_archive_reconcile", "schema_version": SCHEMA_VERSION, "apply": False,
              "controller": controller, **summary})
        return 0
    require_apply(args, units)
    require(args.confirm_plan_draining or args.confirm_collision_only,
            f"--apply needs --confirm-plan-draining: {target.name} must run with --drain, or not at all "
            "(or --confirm-collision-only with --page, for journal-less pages another plan owns)")
    require(archive is not None, "--apply needs --archive-dir")
    require(lease in FREE_LEASE_STATES, f"the controller lease is {lease}: a tick may be running")
    expected = {"dead-lettered": args.expect_dead_lettered, "journal-less": args.expect_journal_less,
                "unsubmitted": args.expect_unsubmitted, STRANDED_RETRY: args.expect_stranded_retry}
    missing = sorted(f"--expect-{kind}" for kind in args.kinds if expected[kind] is None)
    require(not missing, f"--apply needs the dry run's counts: {', '.join(missing)}")
    locks = [plan.state_dir / "controller.lock" for plan in plans]
    with flocked(locks, existing=locks, step="reconcile", plan=target.config["plan"]), leased(container, LEASE_BLOB):
        for plan in plans:
            plan.reload(scheduler)
        batch, planned = open_reconcile(archive)
        if planned:
            manifest = read_json(batch / "manifest.json")
            require(manifest.get("kind") == "usnm-boinc-reconcile" and manifest["account"] == target.config["account"]
                    and manifest["plan"] == target.name
                    and manifest["config_sha256"] == scheduler.digest(target.config),
                    f"reconcile run {batch.name} was planned for another plan")
            require((manifest["kinds"] == [STRANDED_RETRY]) == retries_only,
                    f"reconcile run {batch.name} was planned for {manifest['kinds']}; resume it with those kinds")
            if retries_only:
                # Still outside the allocation: a page the plan has claimed since is its own again.
                claimed = sorted({page["page"] for page in manifest["pages"]} & set(target.state.get("claims", {})))
                require(not claimed, f"{target.name} now holds a claim on {claimed[:5]}, which reconcile run "
                                     f"{batch.name} gives back as stranded retries; stop and reconcile by hand")
                # Nor any other entry: this kind was planned to change no controller state.
                kept = sorted({page["page"] for page in manifest["pages"]
                               if page["page"] in target.state.get("selected", {})
                               or any(job in target.state.get(key, {})
                                      for key in ("held_since", "dead_lettered") for job in page["jobs"])})
                require(not kept, f"{target.name} now keeps a selected, held_since or dead_lettered entry for "
                                  f"{kept[:5]}, which reconcile run {batch.name} gives back as stranded "
                                  "retries; stop and reconcile by hand")
            # A submission changes only the bridge journal, never the hand-off blobs, so their
            # ETags can't show that a planned unsubmitted job reached BOINC since: a listing
            # taken after the run was planned must still not name any of them.
            # (A stranded retry's parents did reach BOINC, and failed there: only its child is checked.)
            unsubmitted = sorted(job for page in manifest["pages"] if page["kind"] in ("unsubmitted", STRANDED_RETRY)
                                 for job in ([page["child"]] if page["kind"] == STRANDED_RETRY else page["jobs"]))
            if unsubmitted:
                require(args.bridge_jobs is not None,
                        f"reconcile run {batch.name} gives back unsubmitted jobs: resuming needs a fresh "
                        "--bridge-jobs listing, taken after it was planned")
                require(args.bridge_jobs.stat().st_mtime >= manifest["created_at"],
                        f"{args.bridge_jobs} is older than reconcile run {batch.name}: take the listing again")
                submitted = sorted(set(unsubmitted) & read_bridge_jobs(args.bridge_jobs))
                require(not submitted, f"{len(submitted)} of run {batch.name}'s unsubmitted jobs now have a "
                                       f"bridge journal (first: {submitted[:1]}); stop and reconcile by hand")
            # The same plans, under their locks, and every one still accepts the journals and
            # its state as the run leaves them: checked again before anything more is changed.
            left = manifest.get("left_pages", [])
            require(not left or args.expect_left_refusing == len(left),
                    f"reconcile run {batch.name} was planned leaving {len(left)} pages refusing; resume it "
                    f"with --expect-left-refusing {len(left)}")
            given = {plan.name: scheduler.digest(plan.config) for plan in plans}
            require(manifest.get("checked_plan_digests") == given,
                    f"reconcile run {batch.name} was planned checking {sorted(manifest.get('checked_plan_digests') or {})}; "
                    f"resume it with the same plans and configs (given: {sorted(given)})")
            refused = {name: result["error"] for name, result in
                       projected_ownership(scheduler, plans, target, manifest, container).items() if not result["ok"]}
            require(not refused, f"resuming reconcile run {batch.name} would leave a plan refusing its journals: "
                                 f"{refused}; nothing more was changed")
            if args.page:
                # A resume is checked against the run's own pages, not the claims (which its
                # first steps may have removed): it must be the run the named pages describe.
                planned_pages = {page["page"] for page in manifest["pages"]}
                outside = sorted(planned_pages - set(args.page))
                require(not outside, f"reconcile run {batch.name} also gives back {outside[:5]}, which --page "
                                     "does not name; nothing more was changed")
                # Named pages the kind filter left out of the run are still the run's scope;
                # a manifest without the list (older) is checked against its planned pages.
                named = set(manifest["named_pages"]) if "named_pages" in manifest else planned_pages
                unplanned = sorted(set(args.page) - named)
                require(not unplanned, f"reconcile run {batch.name} does not include {unplanned[:5]}; "
                                       "nothing more was changed")
            if args.confirm_collision_only and not args.confirm_plan_draining:
                require(all(page["kind"] == "journal-less" for page in manifest["pages"]),
                        f"reconcile run {batch.name} gives back more than the named collision pages")
                # A named page the run left out (a journal of this plan, say) was never shown
                # to be a collision: only the draining run's own confirmation covers it.
                planned_less = {page["page"] for page in manifest["pages"]}
                named_all = set(manifest["named_pages"]) if "named_pages" in manifest else planned_less
                not_planned = sorted(named_all - planned_less)
                require(not not_planned,
                        f"reconcile run {batch.name} names {not_planned[:5]}, which it does not give back as "
                        "journal-less pages; resume it with --confirm-plan-draining")
                # Claims still to be removed need collision evidence now, as a fresh run would.
                now = collisions(scheduler, plans, read_records(container, list_job_blobs(container)))
                owned_elsewhere = {item["page"] for item in now if item["allocated_to"] == target.name}
                claimed = set(target.state.get("claims", {}))
                lacking = sorted(page["page"] for page in manifest["pages"]
                                 if page["page"] in claimed and page["page"] not in owned_elsewhere)
                require(not lacking, f"reconcile run {batch.name} still has claims no other plan's journal "
                                     f"is for: {lacking[:5]}; resume it with --confirm-plan-draining")
            progress(f"resuming reconcile run {batch.name}")
            summary = None
        else:
            require_claimed()
            manifest, summary = plan_reconcile(scheduler, target, plans, container, bridge, args)
            wrong = {kind: summary["found"][kind] for kind in args.kinds if summary["found"][kind] != expected[kind]}
            require(not wrong, f"found {wrong}, not the counts given; dry-run again and check")
            if not args.confirm_plan_draining:
                require(not summary["not_collisions"],
                        f"--confirm-collision-only gives back only journal-less pages another plan's journal "
                        f"is for; not such: {summary['not_collisions'][:5]}")
            refused = {name: result["error"] for name, result in summary["owned_records"]["after"].items()
                       if not result["ok"]}
            hint = ""
            if retries_only:
                # Asked for by count (#2339): the refusals that stay are then only those of pages
                # the run leaves alone, and every plan must accept everything else.
                left = summary["left_refusing"]
                if args.expect_left_refusing is not None:
                    require(left["count"] == args.expect_left_refusing,
                            f"found {left['count']} pages left refusing, not the {args.expect_left_refusing} "
                            "given; dry-run again and check")
                    refused = {name: result["error"] for name, result in left["owned_records"].items()
                               if not result["ok"]}
                elif refused and left["count"]:
                    hint = (f"; the dry run lists {left['count']} pages this run leaves alone under "
                            "left_refusing: settle them first, or accept them with --expect-left-refusing")
            require(not refused, f"a plan would still refuse its journals afterwards: {refused}{hint}")
            if not manifest["pages"]:
                emit({"event": "boinc_archive_reconcile", "schema_version": SCHEMA_VERSION, "apply": True,
                      "run": None, "message": "nothing to reconcile", **summary})
                return 0
            archive.mkdir(parents=True, exist_ok=True, mode=0o700)
            require(shutil.disk_usage(archive).free > summary["bytes"] * 1.1 + (64 << 20),
                    "not enough free space in --archive-dir")
            write_json(batch / "manifest.json", manifest)
            progress(f"planned reconcile run {batch.name}: {len(manifest['pages'])} pages, "
                     f"{len(manifest['jobs'])} jobs")
        manifest_sha = sha256_file(batch / "manifest.json")
        # The claims first, then the journals, as dispatch does: a journal left without its claim
        # stops the draining plan's tick closed, where a claim left without its journal would not.
        controller_result = controller_step(manifest, target.state_path, batch)
        progress(f"reconcile run {batch.name}: controller state archived")
        handoff_result = archive_handoff(manifest, container, batch)
        for plan in plans:
            plan.reload(scheduler)
        blobs = list_job_blobs(container)
        records = read_records(container, blobs)
        after = ownership(scheduler, plans, records)
        left = manifest.get("left_pages", [])
        # With pages left refusing by plan (#2339), the run is judged on everything else.
        judged = ownership(scheduler, plans, apart_from(records, left)) if left else after
        receipt = {
            "schema_version": SCHEMA_VERSION, "step": "reconcile", "run": batch.name, "complete": True,
            "finished_at": int(time.time()), "manifest_sha256": manifest_sha, "plan": target.name,
            "pages": len(manifest["pages"]),
            "by_kind": {kind: sum(1 for page in manifest["pages"] if page["kind"] == kind)
                        for kind in ((STRANDED_RETRY,) if retries_only else RECONCILE_KINDS)},
            "jobs": len(manifest["jobs"]), "before": manifest["before"],
            "after": {"journals": sum(1 for name in blobs if RECORD_BLOB.fullmatch(name)),
                      "state_sha256": sha256_file(target.state_path),
                      **{f"state_{key}": value for key, value in state_counts(target.state).items()}},
            "owned_records": after, "collisions": len(collisions(scheduler, plans, records)),
            **({"left_refusing": {"count": len(left), "pages": left[:RECONCILE_LISTED],
                                  "owned_records": judged}} if left else {}),
            "controller": controller_result, "handoff": handoff_result,
        }
        write_json(batch / "receipts/reconcile.json", receipt)
    emit({"event": "boinc_archive_reconcile", "apply": True, **receipt})
    return 0 if all(result["ok"] for result in judged.values()) else 1



# --- bridge: the BOINC host's journals and spool outputs -------------------------------------


def dispatched(batch):
    """The batch's manifest, once its dispatch step is complete (copied from the controller)."""
    manifest_path = batch / "manifest.json"
    receipt = read_json(batch / "receipts/dispatch.json")
    require(receipt.get("complete") is True and receipt.get("manifest_sha256") == sha256_file(manifest_path),
            "copy the batch's manifest.json and receipts/dispatch.json from the controller host unchanged; "
            "the dispatch step must be complete first")
    require(receipt.get("batch") == batch.name,
            f"{batch} holds batch {receipt.get('batch')}'s receipt: copy each batch into the directory of its number")
    manifest = read_json(manifest_path)
    require(all(ID.fullmatch(job) for job in manifest["jobs"]), "invalid batch manifest")
    return manifest


def walk(root, vanishing=False):
    """Every entry under root as (path, is_file), without following symlinks. With `vanishing`, a
    directory below root that has gone since it was listed is passed over."""
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            listing = os.scandir(directory)
        except FileNotFoundError:
            if vanishing and directory != root:
                continue
            raise
        with listing as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                    yield Path(entry.path), False
                else:
                    yield Path(entry.path), entry.is_file(follow_symlinks=False)


def server_record(path):
    require(not path.is_symlink() and path.stat().st_size <= MAX_RECORD_BYTES, f"{path} is not a journal")
    return json.loads(path.read_text())


def mark_of(path):
    """What tells a rewritten file from the one read before, without reading it again. A new link to
    the file changes none of it."""
    found = path.lstat()
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


def plan_mark(path):
    """mark_of as bridge-plan.json keeps it. Without the device, whose number a reboot can change."""
    return list(mark_of(path)[1:])


def job_entries(jobs_root, job, digest=True, marks=None):
    """The job's files under jobs_root, sorted by path, each with its size (and its sha256). Each
    file's mark_of goes into `marks`, taken before the file is read."""
    files = []
    for path, is_file in walk(jobs_root / job):
        require(is_file or (path.is_dir() and not path.is_symlink()), f"{path} is not a regular file")
        if is_file:
            if marks is not None:
                marks.setdefault(path, mark_of(path))  # record.json has one, from before it was parsed
            files.append({"path": str(path.relative_to(jobs_root)), "size": path.stat().st_size,
                          **({"sha256": sha256_file(path)} if digest else {})})
    return sorted(files, key=lambda entry: entry["path"])


def bundle_refs(record):
    return {value for value in (record.get(key) for key in ("bundle", "unbundled", "left_bundle"))
            if isinstance(value, str)}


def given_up(handoff_dir, job, record):
    """Whether the server's checks refused this `reserved` job for good and it was given up (give_up in
    usnm-boinc's gate.rs), so that no submit takes it any more. One that was taken out of a bundle
    had a workunit. The refusal stays where it is: its stamp says which reservation of the job it is
    of, so it does not count for a page that is reserved again under the same id."""
    if record.get("stage") != "reserved" or record.get("retry") or bundle_refs(record):
        return False
    path = handoff_dir / "gate/refused" / f"{job}.json"
    if not present(path):
        return False
    refused = read_json(path)
    return (refused.get("job"), refused.get("plan"), refused.get("stamp")) \
        == (job, record.get("plan"), record.get("stamp")) and refused.get("lasting") is True and refused.get("given_up") is True


def present(path):
    """Whether anything is at `path`, a dangling link too. An error other than it not being there
    raises: a file that can't be looked up must not pass for one that is gone."""
    try:
        os.lstat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def is_output_of(name, jobs, bundles):
    """Whether `name` is an output the assimilator writes for one of the jobs or bundles."""
    if match := SPOOL_FILE.fullmatch(name):
        return match[1] in jobs
    match = BUNDLE_SPOOL_FILE.fullmatch(name)
    return bool(match) and match[1] in bundles


def first_object(directory, but=frozenset()):
    """The first object below a job's directory in the hand-off, or None. As the store's own listing
    (handoff_archive.py) sees it, which the dispatch step found empty: an empty directory a delete
    left, or a writer's temporary file (a leading dot), is none. Nor is a path in `but`."""
    if not present(directory):
        return None
    if directory.is_symlink() or not directory.is_dir():
        return directory
    return next((path for path, _ in walk(directory)
                 if path not in but and not any(part.startswith(".") for part in path.relative_to(directory).parts)
                 and (path.is_symlink() or not path.is_dir())), None)


def directory_id(path):
    """The device and inode of a directory, or None when there is none."""
    try:
        found = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (found.st_dev, found.st_ino) if stat.S_ISDIR(found.st_mode) else None


class BatchGuard:
    """What has to stay true of a batch while its files are moved, looked at again under every
    lock hold of the bridge step (check): between two holds the controller and the bridge's other
    steps run, and any of them can write a journal, export a job again or restore it. Only journals
    that changed since the last look are read again.

    `marks` is what the files of the batch looked like when the plan was made (confirm_plan)."""

    def __init__(self, manifest, handoff_dir, results=None, root=None, batch=None):
        self.jobs, self.jobs_root = set(manifest["jobs"]), handoff_dir / "jobs"
        self.batch = batch  # the batch's archive directory and its directory_id() when the step began
        self.results, self.root = results, root  # the hand-off root, when known
        self.seen, self.marks = {}, {}
        self.roots = None  # root_ids(), from before the plan was made or a resume's first check
        self.gone = set()  # jobs of the batch with no journal in place any more
        # The accepted/ files the dispatch step left where they are (#1592).
        self.kept = {blob["name"] for blob in manifest.get("kept_blobs", ())}

    def note(self, job, mark, record):
        self.seen[job] = (mark, bundle_refs(record))

    def look(self, workers=1):
        """Reads the journals of the jobs outside the batch that are new or changed, `workers` at a time."""
        def read(jobs):
            now = {}
            for job in jobs:
                path = self.jobs_root / job / "record.json"
                try:
                    mark = mark_of(path)
                    known = self.seen.get(job)
                    now[job] = known if known and known[0] == mark else (mark, bundle_refs(server_record(path)))
                except (FileNotFoundError, NotADirectoryError):
                    pass  # no journal there (or, without the locks, no more)
            return now

        with os.scandir(self.jobs_root) as found:
            others = [entry.name for entry in found if entry.name not in self.jobs]
        parts = [others[at:at + LOOK_PART] for at in range(0, len(others), LOOK_PART)]
        found = in_parallel(read, parts, workers) if workers > 1 else map(read, parts)
        self.seen = {job: known for part in found for job, known in part.items()}

    def look_ahead(self, plan):
        """Before the locks are taken: looks at what check() will look at, so that check() finds it in
        memory and is short. With a few hundred thousand journals and a cold cache it takes minutes,
        in which nothing else on the host could take the locks. Nothing is concluded from it but what
        look() keeps, whose marks check() compares again. So nothing that goes wrong here ends the
        step, whatever it is: check() meets it again and says what to do."""
        for step in (lambda: self.look(LOOK_WORKERS), lambda: self.as_planned(plan),
                     lambda: self.unplanned_outputs(plan, "")):
            with contextlib.suppress(Exception):
                step()

    def check(self, plan, said="since the batch was planned; stop and reconcile"):
        """Refuses, with the bridge's locks held, unless all of this is so. The hand-off lock is
        one of them, so no export or restore is writing an object just now. The assimilator takes no
        lock (unplanned_outputs).

        - The batch's archive directory is the one the step began with, and the journals, the
          results and the hand-off's directories are the ones the plan was made with, before and after the rest was looked at (roots_in_place), and dispatch/jobs/ is not
          empty while journals of other jobs are left: in a root that has gone nothing is found,
          which is no proof.
        - The hand-off has no object of any job of the batch, but for the results it kept. An export writes record.json first;
          restore-held writes it last, one object at a time with the lock let go between them.
        - No journal outside the batch uses a bundle the plan took for drained.
        - No journal that was gone is back.
        - Every file in place is as planned (as_planned), and there is no other output of the batch
          (unplanned_outputs)."""
        self.roots_in_place(plan, said)
        if self.root is not None:
            kept = {self.root / name for name in self.kept}
            for job in sorted(self.jobs):
                for root in JOB_ROOTS:
                    found = first_object(self.root / root / job, kept)
                    require(found is None, f"job {job} has been exported again, or is being restored, since the "
                                           f"batch was dispatched ({found} is there); stop and reconcile")
        self.look()
        if self.root is not None and self.seen:
            jobs = self.root / "dispatch/jobs"
            require(not is_empty(jobs), f"{jobs} is empty, but {len(self.seen)} jobs outside the batch have journals; "
                                        "if no mount is missing, put an empty file .empty in it and run the step again")
        drained = set(plan["drained_bundles"])
        for job, (_, refs) in sorted(self.seen.items()):
            require(not refs & drained, f"the bundles in use again {said} (job {job})")
        for job in sorted(self.gone.union(plan["absent_jobs"])):
            require(not present(self.jobs_root / job), f"job {job} has a journal again {said}")
        self.as_planned(plan, said)
        self.unplanned_outputs(plan, said)
        self.roots_in_place(plan, said)

    def root_paths(self):
        return [self.jobs_root, self.results] + [self.root / root for root in JOB_ROOTS if self.root]

    def root_ids(self):
        """The device and inode of each directory the batch's files are looked for in, by path."""
        ids = {}
        for path in self.root_paths():
            if path.is_dir():
                found = path.stat()
                ids[str(path)] = [found.st_dev, found.st_ino]
            else:
                require(path.name != "jobs" and path != self.results, f"{path} is gone, so what it holds of the "
                        "batch can't be told; put it back and run the step again")
        return ids

    def roots_in_place(self, plan, said):
        """Refuses when a root is gone, or is another directory than before: a mount that is lost
        leaves the empty directory it was mounted on. The plan keeps the inodes only, for a reboot
        can change the device number. The archive has to be the directory this run began with: in
        another one the receipt would stand without the files it is for."""
        if self.batch is not None:
            path, began = self.batch
            require(directory_id(path) == began, f"{path} is gone or another directory since the step began "
                                                 "(is the archive's mount missing?); put it back and run the step again")
        now = self.root_ids()
        self.roots = self.roots or now
        for path in map(str, self.root_paths()):
            found, planned = now.get(path), plan.get("roots", {}).get(path)
            require((path not in self.roots or found == self.roots[path])
                    and (planned is None or found and found[1] == planned),
                    f"{path} is another directory {said} (is a mount missing?)")

    def unplanned_outputs(self, plan, said):
        """Refuses an output of a job or a drained bundle of the batch that the plan doesn't have.
        The assimilator writes outputs without the bridge's locks, and it can write one for a unit it
        has assimilated: it moves the files first and marks the unit in the database after that, so a
        stop between the two makes it do the unit again, which leaves a _no_output_files marker or a
        longer _error. One written after the last check stays in the results, and later plans name it
        (bridge_plan's unowned outputs)."""
        planned, bundles = {entry["path"] for entry in plan["spool"]}, set(plan["drained_bundles"])
        for path, is_file in walk(self.results, vanishing=True):
            if is_file and is_output_of(path.name, self.jobs, bundles):
                require(str(path.relative_to(self.results)) in planned,
                        f"{path} is an output of the batch that wasn't planned; it was written {said}")

    def as_planned(self, plan, said="since the batch was planned; stop and reconcile"):
        """Refuses unless each journal file and output of the batch that is in place is still the
        file that was planned, and no job's directory holds another. A plan of an older tool can't
        tell until adopt_marks has been called."""
        if "marks" not in plan:
            return
        for job, files in plan["jobs"].items():
            directory = self.jobs_root / job
            if not present(directory):
                continue
            require(directory.is_dir() and not directory.is_symlink(), f"{directory} is not a directory")
            paths = {entry["path"] for entry in files}
            for entry in job_entries(self.jobs_root, job, digest=False):
                path = entry["path"]
                require(path in paths, f"{directory} holds files the batch didn't plan (first: {path}) {said}")
                self.same(self.jobs_root / path, plan["marks"]["jobs"].get(path), said)
        for entry in plan["spool"]:
            if present(self.results / entry["path"]):
                self.same(self.results / entry["path"], plan["marks"]["spool"].get(entry["path"]), said)

    @staticmethod
    def same(path, mark, said):
        require(plan_mark(path) == mark, f"{path} changed {said} (another file is there now)")

    def in_place(self, plan):
        """What is left of the batch's journals and outputs."""
        return [path for path in [self.jobs_root / job for job in plan["jobs"]]
                + [self.results / entry["path"] for entry in plan["spool"]] if present(path)]


def is_empty(directory):
    with os.scandir(directory) as entries:
        return next(entries, None) is None


def bridge_plan(manifest, handoff_dir, results, guard=None, unlocked=False):
    """The batch's files to archive. With `unlocked` (a sliced run) no lock is held and the bridge's
    other steps run meanwhile: a job or a results directory that is not the batch's may go while it
    is read. confirm_plan() checks what was read again."""
    guard = guard or BatchGuard(manifest, handoff_dir)
    jobs = guard.jobs
    jobs_root = handoff_dir / "jobs"
    require(jobs_root.is_dir() and not jobs_root.is_symlink() and results.is_dir(),
            "--handoff-dir must hold jobs/ and --results must be a directory")
    planned, absent, bundles, live_bundles, unsent, total = {}, [], set(), set(), {}, 0
    for record_path in sorted(jobs_root.glob("*/record.json")):
        total += 1
        job = record_path.parent.name
        try:
            mark = mark_of(record_path)
            record = server_record(record_path)
        except FileNotFoundError:
            require(unlocked and job not in jobs, f"{record_path} went while it was read; stop and reconcile")
            continue
        refs = bundle_refs(record)
        if job not in jobs:
            live_bundles |= refs
            guard.note(job, mark, record)
            continue
        guard.marks[record_path] = mark
        require(record.get("job", {}).get("id") == job, f"{record_path} names another job")
        if given_up(handoff_dir, job, record):
            unsent[job] = record["stamp"]
        require(record.get("stage") in DRAINED_SERVER_STAGES or job in unsent,
                f"job {job} is {record.get('stage')} on the server, not drained; stop and reconcile")
        bundles |= refs
        planned[job] = None
    planned = dict(zip(planned, in_parallel(lambda job: job_entries(jobs_root, job, marks=guard.marks), list(planned),
                                            FILE_WORKERS)))
    for job in sorted(jobs - set(planned)):
        require(not present(jobs_root / job), f"{jobs_root / job} has no record.json; stop and reconcile")
        absent.append(job)
    drained = bundles - live_bundles
    known = bundles | live_bundles  # once: made again for each output, it took minutes
    spool, unowned, entries = [], [], 0
    for path, is_file in walk(results, vanishing=unlocked):
        entries += 1
        if not is_file:
            continue
        if is_output_of(path.name, jobs, drained):
            guard.marks[path] = mark_of(path)
            spool.append({"path": str(path.relative_to(results)), "size": path.stat().st_size,
                          "sha256": sha256_file(path)})
        elif (SPOOL_FILE.fullmatch(path.name) or BUNDLE_SPOOL_FILE.fullmatch(path.name)) \
                and not is_output_of(path.name, guard.seen, known):
            unowned.append(path)
    # A job given up has the server's marker for its only output. Any other means it had a workunit,
    # and the marker of another reservation says nothing of this one.
    outputs = {}
    for entry in spool if unsent else ():
        if match := SPOOL_FILE.fullmatch(Path(entry["path"]).name):
            outputs.setdefault(match[1], []).append(entry["path"])
    for job, stamp in sorted(unsent.items()):
        names = outputs.get(job, [])
        marker = (results / names[0]).read_bytes() if names else b""
        require([Path(name).name for name in names] == [f"usnm_{job}_no_output_files"]
                and marker.startswith(GIVEN_UP_NOTE) and marker.endswith(GIVEN_UP_END.format(stamp).encode()),
                f"job {job} is reserved on the server and was given up, but its outputs are not the one marker of "
                "that reservation, so it is not drained; stop and reconcile")
    # A lost mount leaves an empty directory. Journals and outputs each say that the other was there.
    require(entries or not planned, f"{results} is empty, but the batch has journals; is a mount missing?")
    require(not (spool or unowned) or not is_empty(jobs_root),
            f"{jobs_root} is empty, but the results have outputs of its jobs; is a mount missing?")
    if unowned:
        # Jobs can have come since the journals were read.
        guard.look()
        used = bundles.union(*(refs for _, refs in guard.seen.values()))
        unowned = sorted(path for path in unowned if not is_output_of(path.name, guard.seen, used))
    if unowned:
        progress(f"{len(unowned)} outputs in the results have no journal (first: {unowned[0]}): written after their "
                 "batch was archived, or left by hand; no batch archives them")
    workunits = sorted([f"usnm_{job}" for job in jobs] + [f"usnm_ocrb_{bundle}" for bundle in drained])
    return {
        "schema_version": SCHEMA_VERSION, "step": "bridge",
        "jobs": planned, "absent_jobs": absent,
        "spool": sorted(spool, key=lambda entry: entry["path"]),
        # What each file looked like (plan_mark): a later run tells by it a file still to be moved
        # from one written anew where the archive already holds the planned one.
        "marks": {"jobs": {entry["path"]: list(guard.marks[jobs_root / entry["path"]][1:])
                           for files in planned.values() for entry in files},
                  "spool": {entry["path"]: list(guard.marks[results / entry["path"]][1:]) for entry in spool}},
        "drained_bundles": sorted(drained), "kept_bundles": sorted(bundles & live_bundles),
        "workunits": workunits,
        "before": {"server_jobs": total, "results_entries": entries, "unowned_outputs": len(unowned)},
    }


def adopt_root(plan, root):
    """Puts the --dispatch-root a resume was given into an unfinished plan that has none, or whose
    own is gone, so that the run after this one looks there too. True when that changed the plan."""
    recorded = plan.get("dispatch_root")
    if recorded and (Path(recorded) / "dispatch/jobs").is_dir():
        require(os.path.samefile(recorded, root), f"bridge-plan.json was made with another --dispatch-root "
                                                  f"({recorded}), which is still there; name that one")
        return False
    plan["dispatch_root"] = str(root)
    return recorded != str(root)


def read_in_place(plan, guard, read):
    """Reads the planned files that are in place into `read`, as path: (mark_of, sha256), except those
    it has as they look now."""
    def one(path):
        with contextlib.suppress(FileNotFoundError):
            mark = mark_of(path)
            if read.get(path, (None,))[0] != mark and path.is_file() and not path.is_symlink():
                read[path] = (mark, sha256_file(path))

    in_parallel(one, [guard.jobs_root / entry["path"] for files in plan["jobs"].values() for entry in files]
                + [guard.results / entry["path"] for entry in plan["spool"]], FILE_WORKERS)


def adopt_marks(plan, guard, batch, left_out, read):
    """Puts the marks into an unfinished plan of an older tool, which has none, before anything moves
    and with the bridge's locks held. Each file in place must hold the planned bytes; `read` has what
    read_in_place found before the locks, and only a file written since is read here. A file that the
    archive (or the list of left-out pages) also has is refused, since it can be one written anew, and
    so is one that is nowhere. True when that changed the plan."""
    if "marks" in plan:
        return False
    read_in_place(plan, guard, read)
    marks = {}
    for kind, entries, source_root, target_root in (
            ("jobs", [entry for files in plan["jobs"].values() for entry in files], guard.jobs_root,
             batch / "bridge/jobs"),
            ("spool", plan["spool"], guard.results, batch / "spool")):
        marks[kind] = {}
        for entry in entries:
            source, target = source_root / entry["path"], target_root / entry["path"]
            there = present(source)
            require(not there or (os.path.samefile(source, target) if present(target)
                                  else not (kind == "jobs" and left_out.has(entry))),
                    f"{source} is in place and already archived, and bridge-plan.json does not say whether it "
                    "was written again since; stop and reconcile")
            require(there or present(target) or (kind == "jobs" and left_out.has(entry)),
                    f"{source} is gone and not in the archive; stop and reconcile")
            require(not there or read.get(source) == (mark_of(source), entry["sha256"]),
                    f"{source} changed since the batch was planned; stop and reconcile")
            marks[kind][entry["path"]] = plan_mark(source) if there else None
    plan["marks"] = marks
    return True


def confirm_plan(plan, guard):
    """Called with the bridge's locks held, before a new plan is written: the batch's files are all
    there and still the ones that were read, by device, inode, size and modification time (move()
    compares the bytes), and the guard's other checks hold. An output that came while the batch was
    planned is refused here, with nothing written, so the next run plans it. Once it is written nothing
    frees a planned `page`: handoff_retention.py prune-job-pages passes over the jobs of an unfinished
    bridge-plan.json."""
    again = "while the batch was planned; nothing was moved, run the step again"
    for path in [guard.jobs_root / entry["path"] for files in plan["jobs"].values() for entry in files] \
            + [guard.results / entry["path"] for entry in plan["spool"]]:
        require(present(path), f"{path} went {again}")
        require(mark_of(path) == guard.marks[path], f"{path} changed {again}")
    guard.check(plan, again)


class Turn:
    """One stretch under the locks, as in_slices counts it."""

    def __init__(self, secs):
        self.deadline = time.monotonic() + secs
        self.started = self.finished = self.reads = 0
        self.guard = threading.Lock()  # for `reads`
        self.ended = False

    def left(self):
        return self.deadline - time.monotonic()

    def may_read(self, secs):
        """Whether a read of the kept store of up to `secs` fits in what is left. The first one
        always does, when no item has finished: a turn gets something done."""
        with self.guard:
            if self.left() < secs and (self.reads or self.finished):
                return False
            self.reads += 1
            return True

    def may_go_on(self):
        """Whether an item that had to wait may still do its work: not when the time ran out
        meanwhile, unless the turn has done nothing yet."""
        return self.left() > 0 or not (self.reads or self.finished)


def in_slices(hold, check, function, items, slice_secs, gap_secs, look_ahead=lambda: None, reserve_secs=0):
    """function(item, turn) on every item, FILE_WORKERS at a time, holding `hold()` (the bridge's
    locks) for about slice_secs at a stretch, with gap_secs before each one, the first too (the
    caller has just let the locks go), in which a waiting step takes them. look_ahead() runs in the
    gap, and can make it longer. Each stretch starts with check(), whose time counts, but the items
    get at least half of slice_secs after it, so that a slow check doesn't leave one item to a
    stretch, and reserve_secs more, the time an item wants left before it starts a read. No item starts after the stretch's time is up, except the first of a stretch, and none
    is split between two: one under way is finished. A function that returns False has left its item
    untouched for the next stretch, and ends this one. The first failure ends it all, after the
    items under way have ended, with the locks let go."""
    waiting, guard = collections.deque(items), threading.Lock()

    def work(turn):
        while True:
            with guard:
                if turn.ended or not waiting or (turn.started and turn.left() <= 0):
                    return
                turn.started += 1
                item = waiting.popleft()
            try:
                done = function(item, turn)
            except BaseException:
                turn.ended = True
                raise
            with guard:
                if done is False:
                    waiting.appendleft(item)
                    turn.ended = True
                else:
                    turn.finished += 1

    while waiting:
        until = time.monotonic() + gap_secs
        look_ahead()
        time.sleep(max(0, until - time.monotonic()))
        with hold():
            turn = Turn(slice_secs)
            check()
            turn.deadline = max(turn.deadline, time.monotonic() + slice_secs / 2 + reserve_secs)
            in_parallel(work, [turn] * FILE_WORKERS, FILE_WORKERS, on_stop=lambda: setattr(turn, "ended", True))


def move(source, target, entry, mark):
    """Moves one file into the archive, resumably: the archived copy is checked against the
    planned hash before the source goes. It is always a copy, never a hard link: a process that still
    has the source open could write through a link after the hashes were taken. The source must also still be the file with `mark`
    (plan_mark) that was planned, looked at last just before it goes: the assimilator takes no lock
    and can write the same bytes again. A `mark` of None is a file that an earlier run had moved
    before the marks were taken (adopt_marks), so one in place now was written since."""
    if present(source):
        require(mark is not None, f"{source} was written again after it was archived; stop and reconcile")

        require(source.is_file() and not source.is_symlink() and sha256_file(source) == entry["sha256"],
                f"{source} changed since the batch was planned; stop and reconcile")
        # An older tool that was stopped can have left a hard link to the source, so that is copied too.
        if (target.is_file() and not os.path.samefile(source, target)
                and sha256_file(target) == entry["sha256"]):
            # The run that wrote it can have stopped before it was on disk, name and all.
            fsync_file(target)
            fsync_dir(target.parent)
        else:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy_atomic(source, target)
            require(sha256_file(target) == entry["sha256"], f"the archived copy of {source} does not match")
        # Read again, for it may have been rewritten while it was copied.
        require(sha256_file(source) == entry["sha256"], f"{source} changed while it was moved; stop and reconcile")
        require(plan_mark(source) == mark,
                f"{source} was written again after the batch was planned; stop and reconcile")
        source.unlink()
        return
    require(target.is_file() and sha256_file(target) == entry["sha256"],
            f"{source} is gone but its archived copy is missing or wrong")


def remove_empty(directory):
    """Removes a job's emptied journal directory; a file that wasn't planned stops the step."""
    if not present(directory):
        return
    stray = [path for path in directory.rglob("*") if not path.is_dir() or path.is_symlink()]
    require(not stray, f"{directory} holds files the batch didn't plan (first: {stray[0].name if stray else ''}); "
                       "stop and reconcile")
    for path in sorted((path for path in directory.rglob("*")), key=lambda p: -len(p.parts)):
        path.rmdir()
    directory.rmdir()


def kept_paths(record, roots):
    """Where the kept store can hold the job's scan, as scan_confirm.py lays it out."""
    message = record["job"].get("message")
    if not isinstance(message, dict):
        return []
    match, batch = PAGE_SLUG.fullmatch(str(message.get("page"))), message.get("batch")
    if not match or not isinstance(batch, str) or not KEPT_BATCH.fullmatch(batch):
        return []
    return [os.path.join(root, kept, batch, match["lccn"], match["date"], match["ed"], f"{match['seq']}.{ext}")
            for root in roots for kept in KEPT_SETS for ext in ("jp2", "jpg")]


def file_facts(path, size, read):
    """The device, inode, size and (with `read`) sha256 of a regular file of `size` bytes, or None."""
    try:
        # Non-blocking: a named pipe here must not hold the open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with open(fd, "rb") as f:
            found = os.fstat(fd)
            if not stat.S_ISREG(found.st_mode) or found.st_size != size:
                return None
            digest = hashlib.sha256()
            for chunk in iter(lambda: f.read(1 << 20) if read else b"", b""):
                digest.update(chunk)
            return {"dev": found.st_dev, "ino": found.st_ino, "sha256": digest.hexdigest() if read else None}
    except OSError:
        return None


def staged(path):
    """Whether the resolved path is inside the scan staging tree. A mark that cannot be looked
    up, for a reason other than not being there, raises."""
    for directory in Path(path).parents:
        for mark in STAGE_MARKS:
            try:
                os.lstat(directory / mark)
                return True
            except FileNotFoundError:
                pass
    return False


def mounted_path(path, roots):
    """The file `path` leads to when only `roots` can be seen, as a step's container sees them:
    onprem-step.sh mounts each directory at its real path and at its own name. None when a link
    on the way leads out of them, or has a `..`, which can pass through a directory that is
    not there in the container."""
    seen = {}
    for root in roots:
        with contextlib.suppress(OSError):
            real = os.path.realpath(root, strict=True)
            # podman's -v cannot name it, or its place is taken: no retry starts
            if ":" in real or STEP_PATHS.search(real):
                return None
            seen.update({os.path.normpath(root): real, real: real})
    for _ in range(40):
        inside = [name for name in seen if Path(path).is_relative_to(name)]
        if not inside:
            return None
        name = max(inside, key=len)
        real, parts = seen[name], Path(path).relative_to(name).parts
        for at, part in enumerate(parts):
            real = os.path.join(real, part)
            if os.path.islink(real):
                link = os.readlink(real)
                if ".." in link.split("/"):
                    return None
                path = os.path.normpath(os.path.join(name, *parts[:at], link, *parts[at + 1:]))
                break
        else:
            return real
    return None


def mount_points():
    """Where this host has a mount now, read without a look at any of them (one may not answer).
    A path with a space is escaped here, so it is not found: its pages are archived."""
    return {line.split(" ")[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()}


def find_kept(question):
    """The kept copy of the page, as {"path", "dev", "ino", ...}, or None. With `sha256` in the
    question the page and the copy are both read now and both must have that hash; without it
    only the file's place and size are looked at."""
    read = question.get("sha256") is not None
    page = file_facts(question["page"], question["size"], read)
    if page is None or page["sha256"] != question.get("sha256"):
        return None
    own = [Path(os.path.realpath(path, strict=True)) for path in question["own"]]
    # A mount can show part of the staging tree elsewhere, without its marks, but always as the
    # same filesystem. Without a mark the directory named is not the staging tree (an empty
    # mountpoint has none), its filesystem says nothing, and no copy counts.
    stage = Path(question["stage"])
    if not any(os.path.lexists(stage / mark) for mark in STAGE_MARKS):
        return None
    stage_dev = os.stat(stage).st_dev
    for candidate in question["candidates"]:
        try:
            # strict: a link that cannot be read is not taken for a plain name.
            real = Path(os.path.realpath(candidate, strict=True))
            # Under the hand-off root, the results or the archive it is the page, or a link this
            # tool could move: not a second copy.
            if any(real.is_relative_to(mine) for mine in own) or staged(real):
                continue
            # A retry sees only the listed directories, so a copy outside them is no use to it.
            if mounted_path(candidate, question["roots"]) != str(real):
                continue
        except OSError:
            continue
        copy = file_facts(real, question["size"], read)
        if copy and copy["dev"] == stage_dev:
            continue
        # The same inode as the page is not a second copy, whatever path led to it.
        if copy and copy["sha256"] == page["sha256"] and (copy["dev"], copy["ino"]) != (page["dev"], page["ino"]):
            return {"path": str(real), "page_dev": page["dev"], "page_ino": page["ino"]}
    return None


def kept_reader():
    """The child of KeptStore: one JSON question a line on stdin, one JSON answer a line."""
    for line in sys.stdin:
        try:
            answer = find_kept(json.loads(line))
        except (OSError, ValueError, KeyError, TypeError):
            answer = None
        print(json.dumps(answer), flush=True)
    return 0


class KeptStore:
    """Asks child processes about kept copies, one for each question under way. Every look at the
    kept store is made there, with a time limit, since a network mount that stops answering must not
    hold this run and its locks. The children do not inherit the locks. Once one has not answered in
    time, or the run's total is spent, every later answer is None and those pages are archived. The
    total counts the time in which any question is open, not each question's own. The caller holds
    `readers` while it asks, which is what limits how many are open."""

    def __init__(self, roots, own, stage, total_secs=None, read_secs=KEPT_READ_SECS):
        self.roots, self.own, self.stage = roots, [str(path) for path in own], str(stage)
        self.total = KEPT_TOTAL_SECS if total_secs is None else min(KEPT_TOTAL_SECS, total_secs)
        self.read_secs = read_secs
        self.stopped, self.spent = None, 0.0
        self.readers = threading.BoundedSemaphore(KEPT_READERS)
        self.guard = threading.Lock()  # for `spent`, `stopped` and what follows
        self.children, self.idle = [], []
        self.asking, self.since = 0, 0.0
        # Readable once the store has stopped: it ends the wait of every question still open.
        self.halted, self.halt = os.pipe()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for child in self.children:
            child.kill()
            child.stdin.close()
            child.stdout.close()
        for child in self.children:
            # A child stuck in the kernel may not die: give it a moment, then leave it.
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=1)
        os.close(self.halted)
        os.close(self.halt)

    def used(self):
        """The seconds in which a question was open, up to now."""
        return self.spent + (time.monotonic() - self.since if self.asking else 0)

    @contextlib.contextmanager
    def timed(self):
        with self.guard:
            if not self.asking:
                self.since = time.monotonic()
            self.asking += 1
        try:
            yield
        finally:
            with self.guard:
                self.spent = self.used() if self.asking == 1 else self.spent
                self.asking -= 1

    def find(self, page, entry, record, read=True):
        """The kept copy of the page at `page`, or None. `record` is the planned entry of the
        record beside it, which says which scan the page is: a changed one says nothing, and one
        that names no scan or another scan than these bytes leaves the page to be archived."""
        if not self.roots or self.stopped or record is None:
            return None
        try:
            path = page.parent / "record.json"
            # As move() requires: a named pipe here would hold the open, and the locks.
            if not stat.S_ISREG(path.lstat().st_mode) or sha256_file(path) != record["sha256"]:
                return None
            job = server_record(path)
            # The scan a retry will ask for: it refuses any other bytes (kept_scan in kept.rs).
            scan = job["job"]["scan"]
            if (scan["sha256"], scan["bytes"]) != (entry["sha256"], entry["size"]):
                return None
            candidates = kept_paths(job, self.roots)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, Refused):
            return None
        if not candidates:
            return None
        with self.guard:
            spent = self.used() >= self.total
        if spent:
            return self.stop("the time for reading the kept store is spent")
        question = {"page": str(page), "size": entry["size"], "sha256": entry["sha256"] if read else None,
                    "own": self.own, "roots": self.roots, "stage": self.stage, "candidates": candidates}
        try:
            with self.timed():
                # Its mount point can hold a mark too, written while the staging tree was not mounted.
                if self.stage not in mount_points():
                    return self.stop("the scan staging tree is not a mount here")
                return self.ask(question)
        except (OSError, ValueError) as error:
            return self.stop(f"the kept store did not answer ({type(error).__name__})")

    def ask(self, question):
        with self.guard:
            child = self.idle.pop() if self.idle else None
        if child is None:
            child = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "kept-reader"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)
            with self.guard:
                self.children.append(child)
        with self.guard:
            # Another question may have stopped the store since find() looked, or while the child started.
            if self.stopped:
                child.kill()  # stop() has not seen a child that started since
                return None
            left = self.total - self.used()
        child.stdin.write((json.dumps(question) + "\n").encode())
        deadline, line = time.monotonic() + min(KEPT_READ_SECS, self.read_secs, left), b""
        while not line.endswith(b"\n"):
            ready, _, _ = select.select([child.stdout, self.halted], [], [], max(0, deadline - time.monotonic()))
            if self.halted in ready:
                return None  # the child still owes its answer, so it is not asked again
            if not ready:
                raise TimeoutError
            chunk = os.read(child.stdout.fileno(), 1 << 16)
            if not chunk:
                raise ConnectionError
            line += chunk
        # Only after a whole answer: one that failed still owes it, and the next question would get it.
        with self.guard:
            self.idle.append(child)
            if self.stopped:
                return None  # stopped while this one was read: its page is archived like the others
        return json.loads(line)

    def stop(self, why):
        with self.guard:
            if self.stopped:
                return
            self.stopped = why
            os.write(self.halt, b"x")
            # After the write, so that no question takes its child's end for an answer. __exit__ waits
            # for them: one left reading would compete with the rest of the batch.
            for child in self.children:
                child.kill()
        progress(f"{why}: the batch's other pages are archived")


class LeftOut:
    """The batch's pages removed without an archived copy, one JSON line each, written and synced
    before the page goes: a resumed step accepts a missing page only when it is here."""

    def __init__(self, path):
        self.path, self.entries, self.guard = path, {}, threading.Lock()
        if path.exists():
            require(path.is_file() and not path.is_symlink(), f"{path} is not a regular file")
            lines = path.read_bytes().splitlines(keepends=True)
            # A line cut short by a crash was never synced, so its page was not removed.
            whole = [line for line in lines if line.endswith(b"\n")]
            if whole != lines:
                write_atomic(path, b"".join(whole))
            for line in whole:
                entry = json.loads(line)
                self.entries[entry["path"]] = entry

    def has(self, entry):
        return self.entries.get(entry["path"], {}).get("sha256") == entry["sha256"]

    def add(self, entry, kept):
        line = {**entry, "kept": kept}
        with self.guard:
            with open(self.path, "ab") as out:
                out.write((json.dumps(line, sort_keys=True) + "\n").encode())
                out.flush()
                os.fsync(out.fileno())
            fsync_dir(self.path.parent)
            self.entries[entry["path"]] = line


def archive_gaps(wanted, entries, left_out=None):
    """The planned files the archive does not hold with their planned sha256, other than pages
    recorded as left out."""
    have = {entry["path"]: entry["sha256"] for entry in entries}
    return [entry["path"] for entry in wanted if have.get(entry["path"]) != entry["sha256"]
            and not (left_out and entry["path"] not in have and left_out.has(entry))]


def leave_kept(source, target, entry, record, store, left_out):
    """Removes a job's `page` without archiving it when the kept store has the same bytes. True
    when that is done, now or before a stop; False when the page has to be archived."""
    if not present(source):
        return left_out.has(entry) and not present(target)
    if present(target):
        return False
    kept = store.find(source, entry, record)
    if not kept:
        return False
    now = source.lstat()
    if (now.st_dev, now.st_ino, now.st_size) != (kept["page_dev"], kept["page_ino"], entry["size"]):
        return False
    # A .partial left by a crash can be a link to the page (move).
    target.with_name(target.name + ".partial").unlink(missing_ok=True)
    left_out.add(entry, kept["path"])
    source.unlink()
    return True


def kept_root(text):
    """argparse type: a directory a retry can be given too. These are onprem-step.sh's rules for
    kept-scans, and USNM_KEPT_SCANS separates directories with a colon."""
    path = text.rstrip("/")
    if not KEPT_ROOT.fullmatch(text) or ".." in text or not path or {"", "."} & set(path.split("/")[1:]):
        raise argparse.ArgumentTypeError(
            "an absolute path of letters, digits, . _ - and /, with no empty, . or .. part, and not /")
    if STEP_PATHS.search(path):
        raise argparse.ArgumentTypeError("a place the container of a retry uses itself")
    return path


def bridge_lock_paths(args, handoff_dir):
    """The locks the bridge step's apply holds: the host's step locks, then the bridge's own."""
    return [Path(path) for path in (args.lock_file or DEFAULT_BRIDGE_LOCKS)] + [handoff_dir / ".lock"]


def bridge_locks(args):
    """Waits until the locks `bridge --apply` takes are all free at once, then lets them go (#2118).
    Read-only: the controller host's archive run asks this before it pauses the controller, so the
    wait for a ship or a collect that holds the host's step lock is not spent inside the pause.
    The locks are free only at that moment: the bridge step still takes them itself."""
    require(not args.handoff_dir.is_symlink(),
            f"--handoff-dir {args.handoff_dir} is a symlink: name the directory it points to")
    handoff_dir = args.handoff_dir.resolve()
    started = time.monotonic()
    with flocked(bridge_lock_paths(args, handoff_dir), existing=[handoff_dir / ".lock"],
                 wait_secs=args.lock_wait_mins * 60, step="bridge-locks"):
        waited = time.monotonic() - started
    emit({"event": "boinc_archive_bridge_locks", "schema_version": SCHEMA_VERSION, "free": True,
          "waited_seconds": round(waited, 3)})
    return 0


def bridge(args):
    started = time.monotonic()
    for option, path in (("--handoff-dir", args.handoff_dir), ("--results", args.results)):
        require(not path.is_symlink(), f"{option} {path} is a symlink: name the directory it points to")
    batch = args.batch_dir.resolve()
    handoff_dir, results = args.handoff_dir.resolve(), args.results.resolve()
    jobs_root = handoff_dir / "jobs"
    for root in (jobs_root, results):
        require(not batch.is_relative_to(root), "--batch-dir must be outside the bridge journals and results")
    batch_began = directory_id(batch)  # before anything is read from it
    manifest = dispatched(batch)
    manifest_sha256 = sha256_file(batch / "manifest.json")
    plan_path = batch / "bridge-plan.json"
    receipt_path = batch / "receipts/bridge.json"
    roots = args.kept_root if args.leave_kept_pages else []
    # The archive is the directory of the batches, and what holds it when that is `batches`.
    archive = batch.parent.parent if batch.parent.name == "batches" else batch.parent
    # jobs/ and bundles/ may be links that lead out of the hand-off root. The child resolves each.
    own = [handoff_dir, results, archive] + [path for path in (handoff_dir / "jobs", handoff_dir / "bundles")
                                             if os.path.lexists(path)]

    def is_page(job, entry):
        return entry["path"] == f"{job}/{PAGE}"

    def record_of(job, files):
        return next((entry for entry in files if entry["path"] == f"{job}/record.json"), None)

    def kept_secs():
        """Half of what the caller's limit leaves now: the rest is for the moves."""
        if args.time_limit_mins is None:
            return None
        return max(0, args.time_limit_mins * 60 - (time.monotonic() - started)) / 2

    def planned():
        plan = read_json(plan_path)
        require(plan.get("manifest_sha256") == manifest_sha256, "bridge-plan.json belongs to another batch")
        return plan

    if not args.apply:
        plan = planned() if plan_path.is_file() else bridge_plan(manifest, handoff_dir, results)
        left = [entry["path"] for files in plan["jobs"].values() for entry in files
                if (handoff_dir / "jobs" / entry["path"]).exists()]
        left += [entry["path"] for entry in plan["spool"] if (results / entry["path"]).exists()]
        kept = {}
        if roots:
            # Place and size only: the apply reads and compares the bytes.
            with KeptStore(roots, own, args.scan_stage, kept_secs()) as store:
                sizes = [entry["size"] for job, files in plan["jobs"].items() for entry in files
                         if is_page(job, entry) and store.find(handoff_dir / "jobs" / entry["path"], entry,
                                                               record_of(job, files), read=False)]
            kept = {"kept_pages_by_size": {"files": len(sizes), "bytes": sum(sizes), "stopped": store.stopped}}
        emit({"event": "boinc_archive_bridge", "schema_version": SCHEMA_VERSION, "apply": False, **kept,
              "batch": batch.name, "complete": receipt_path.is_file(), "resume": plan_path.is_file(),
              "jobs": len(plan["jobs"]), "absent_jobs": len(plan["absent_jobs"]),
              "journal_files": sum(len(files) for files in plan["jobs"].values()),
              "spool_files": len(plan["spool"]), "drained_bundles": len(plan["drained_bundles"]),
              "kept_bundles": len(plan["kept_bundles"]), "files_still_in_place": len(left),
              "bytes": sum(entry["size"] for files in plan["jobs"].values() for entry in files)
              + sum(entry["size"] for entry in plan["spool"]),
              "before": plan["before"]})
        return 0
    require_apply(args)
    sliced = args.slice_secs is not None
    dispatch_root = args.dispatch_root.resolve() if args.dispatch_root else None
    require((dispatch_root / "dispatch/jobs").is_dir() if dispatch_root else not sliced,
            "--slice-secs needs --dispatch-root, and that must be the hand-off root that holds dispatch/jobs/")

    def hold():
        # /run is emptied at boot, but the bridge has created its state directory's lock.
        return flocked(bridge_lock_paths(args, handoff_dir), existing=[handoff_dir / ".lock"],
                       wait_secs=args.lock_wait_mins * 60, step="bridge", plan=manifest.get("plan", ""),
                       gated=True)

    # One apply at a time in this archive, first of all: a sliced one lets the host's locks go
    # between its slices, and of two batches that share a bundle each would see the other's jobs
    # as live and leave the bundle's outputs behind.
    with flocked([batch.parent / BRIDGE_RUN_LOCK], wait_secs=args.lock_wait_mins * 60, step="bridge-run",
                 plan=manifest.get("plan", "")), contextlib.nullcontext() if sliced else hold():
        guard = BatchGuard(manifest, handoff_dir, results, dispatch_root, (batch, batch_began))
        resumed = plan_path.is_file()
        if resumed:
            plan = planned()
            progress(f"resuming bridge step of batch {batch.name}")
            if dispatch_root is None and plan.get("dispatch_root") and not receipt_path.is_file():
                # The locks were let go since, so what the plan was made to look at is looked at
                # whatever options this run was given.
                guard.root = Path(plan["dispatch_root"])
                require((guard.root / "dispatch/jobs").is_dir(),
                        f"{guard.root}/dispatch/jobs is gone, which bridge-plan.json names to look for jobs exported "
                        "again; name the hand-off root with --dispatch-root")
        else:
            guard.roots = guard.root_ids()
            plan = {**bridge_plan(manifest, handoff_dir, results, guard=guard, unlocked=sliced),
                    "roots": {path: found[1] for path, found in guard.roots.items()},
                    "manifest_sha256": manifest_sha256}
            if dispatch_root:
                plan["dispatch_root"] = str(dispatch_root)
            need = sum(entry["size"] for files in plan["jobs"].values() for entry in files) \
                + sum(entry["size"] for entry in plan["spool"])
            batch.mkdir(parents=True, exist_ok=True, mode=0o700)
            require(shutil.disk_usage(batch).free > need * 1.1 + (64 << 20),
                    "not enough free space in --batch-dir for the batch")
            if sliced:
                guard.look_ahead(plan)
            with hold() if sliced else contextlib.nullcontext():
                confirm_plan(plan, guard)
                write_json(plan_path, plan)
        if plan_path.is_file() and receipt_path.is_file():
            # The step finished: the receipt was written after every planned file was checked in
            # the archive. A retry (the caller never saw the receipt) gives it again, and does
            # not look for the files, since handoff_retention.py prune-job-pages may have freed
            # archived `page` copies since (#2508).
            receipt = read_json(receipt_path)
            require(receipt.get("complete") is True and receipt.get("step") == "bridge"
                    and receipt.get("batch") == batch.name
                    and receipt.get("manifest_sha256") == manifest_sha256
                    and receipt.get("plan_sha256") == sha256_file(plan_path),
                    "receipts/bridge.json is not the receipt of this batch's bridge plan")
        else:
            left_out = LeftOut(batch / "bridge-left-out.jsonl")
            failures = {match[1]: entry for entry in plan["spool"]
                        if (match := SPOOL_FILE.fullmatch(Path(entry["path"]).name)) and match[2] == "_no_output_files"}

            read_secs = min(SLICED_READ_SECS, args.slice_secs / 2) if sliced else KEPT_READ_SECS

            # Every move below follows a check() under the same lock hold, which refused anything
            # in place that is not the planned file.

            def archive_job(job, turn=None):
                """False when the job is left as it is for the next slice."""
                files = plan["jobs"][job]
                if not present(jobs_root / job):
                    guard.gone.add(job)
                    return True  # moved by an earlier run; what the archive holds is checked below
                record = record_of(job, files)
                # The page first: where its kept copy is comes from the record beside it.
                for entry in sorted(files, key=lambda entry: not is_page(job, entry)):
                    if job in failures and not is_page(job, entry):
                        # The marker goes before the journal, in the same lock hold. Without its
                        # journal the job can be reserved again under its id, and then a marker still
                        # in the results would count for the new reservation.
                        archive_spool(failures[job])
                    source, target = handoff_dir / "jobs" / entry["path"], batch / "bridge/jobs" / entry["path"]
                    left = False
                    if is_page(job, entry) and (roots or left_out.entries):
                        with store.readers:
                            # The wait for a reader counts, whether or not there is a read to come.
                            if turn and not (turn.may_read(read_secs) if roots and not store.stopped
                                             else turn.may_go_on()):
                                return False
                            left = leave_kept(source, target, entry, record, store, left_out)
                    if not left:
                        move(source, target, entry, plan["marks"]["jobs"][entry["path"]])
                remove_empty(handoff_dir / "jobs" / job)
                guard.gone.add(job)
                return True

            def archive_spool(entry, _turn=None):
                source = results / entry["path"]
                target, mark = batch / "spool" / entry["path"], plan["marks"]["spool"][entry["path"]]
                if present(source):
                    move(source, target, entry, mark)
                elif mark is None and target.is_file():
                    # An older tool moved it, maybe as a hard link, and a writer can still have that
                    # file open. A copy of its own can't change after it is hashed below.
                    copy_atomic(target, target)

            read = {}  # for adopt_marks

            def check():
                guard.check(plan)

            def look_ahead():
                guard.look_ahead(plan)

            def check_and_adopt():
                # The root first, so that a refusal below doesn't lose it for the next run.
                if dispatch_root and adopt_root(plan, dispatch_root):
                    write_json(plan_path, plan)
                check()
                if adopt_marks(plan, guard, batch, left_out, read):
                    write_json(plan_path, plan)
                    guard.as_planned(plan)
                # A plan of an older tool, or a hand-off root it was given just now.
                roots_now = {path: found[1] for path, found in guard.roots.items()}
                if plan.get("roots", {}) != (known := {**roots_now, **plan.get("roots", {})}):
                    plan["roots"] = known
                    write_json(plan_path, plan)

            with KeptStore(roots, own, args.scan_stage, kept_secs(), read_secs) as store:
                if sliced:
                    if resumed:
                        # Most of the reading, before the locks.
                        look_ahead()
                        if "marks" not in plan:
                            read_in_place(plan, guard, read)
                        with hold():
                            check_and_adopt()
                    # Every job and output, whether or not it seems to be in place now: that is asked
                    # under the locks.
                    in_slices(hold, check, archive_job, plan["jobs"], args.slice_secs, args.slice_gap_secs,
                              look_ahead, read_secs if roots else 0)
                    in_slices(hold, check, archive_spool, plan["spool"], args.slice_secs, args.slice_gap_secs,
                              look_ahead)
                else:
                    # The locks were let go since the plan was made. A new one was just confirmed.
                    if resumed:
                        check_and_adopt()
                    for job in plan["jobs"]:
                        archive_job(job)
                    for entry in plan["spool"]:
                        archive_spool(entry)
            journals = archived_entries(batch / "bridge/jobs")
            spool = archived_entries(batch / "spool")
            missing = archive_gaps([entry for files in plan["jobs"].values() for entry in files], journals, left_out) \
                + archive_gaps(plan["spool"], spool)
            require(not missing, f"{len(missing)} planned files are missing or wrong in the archive "
                                 f"(first: {missing[:1]}); stop and reconcile")
            # A page recorded as left out before a stop can have been archived by the resumed run.
            archived = {entry["path"] for entry in journals}
            absent = [entry for path, entry in left_out.entries.items() if path not in archived]
            after_jobs = sum(1 for _ in (handoff_dir / "jobs").glob("*/record.json"))
            after_entries = sum(1 for _ in walk(results, vanishing=sliced))
            receipt = {
                "schema_version": SCHEMA_VERSION, "step": "bridge", "batch": batch.name, "complete": True,
                "finished_at": int(time.time()), "manifest_sha256": sha256_file(batch / "manifest.json"),
                "plan_sha256": sha256_file(plan_path), "before": plan["before"],
                "after": {"server_jobs": after_jobs, "results_entries": after_entries},
                "journals": {"jobs": len(plan["jobs"]), "absent_jobs": len(plan["absent_jobs"]),
                             "files": len(journals), "archive_digest": tree_digest(journals)},
                "spool": {"files": len(spool), "archive_digest": tree_digest(spool)},
                "drained_bundles": plan["drained_bundles"], "workunits": plan["workunits"],
            }
            if roots or left_out.entries:
                receipt["left_out_pages"] = {"files": len(absent), "bytes": sum(entry["size"] for entry in absent),
                                             "digest": tree_digest(absent), "stopped": store.stopped}

            def finish(_item=None, _turn=None):
                left = guard.in_place(plan)
                require(not left, f"{len(left)} of the batch's bridge journals and outputs are still in place "
                                  f"(first: {left[:1]}); stop and reconcile")
                write_json(receipt_path, receipt)

            # The receipt says the batch is drained, so it is written under the locks, after a last
            # check: a sliced run let them go while it read the archive.
            if sliced:
                in_slices(hold, check, finish, [None], args.slice_secs, args.slice_gap_secs, look_ahead)
            else:
                check()
                finish()
    emit({"event": "boinc_archive_bridge", "apply": True,
          **{key: value for key, value in receipt.items() if key != "workunits"},
          "workunits": len(receipt["workunits"])})
    return 0


# --- db: the BOINC database's workunit and result rows ---------------------------------------


class MysqlClient:
    """The mysql client, with the TLS settings batch-inventory uses."""

    def __init__(self, args):
        require(re.fullmatch(r"[A-Za-z0-9_]+", args.database), "invalid database name")
        self.argv = [args.mysql, f"--defaults-extra-file={args.mysql_defaults_file}", "--ssl",
                     "--ssl-verify-server-cert", f"--ssl-ca={args.mysql_ca}", "--batch",
                     f"--database={args.database}"]

    def run(self, sql, *, header=False):
        argv = self.argv + ([] if header else ["--raw", "--skip-column-names"]) + ["--execute", sql]
        try:
            done = subprocess.run(argv, check=False, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=600)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("the mysql client could not run") from None
        require(done.returncode == 0, "a database statement failed; nothing after it ran")
        return done.stdout

    def session(self):
        return MysqlSession(self.argv + ["--unbuffered"])


class MysqlSession:
    """One mysql client session fed a statement at a time, so a transaction's row locks hold
    while the step writes its export. The client stops at a failed statement, and a session
    that ends without COMMIT rolls back."""

    def __init__(self, argv):
        try:
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, encoding="utf-8",
                                            errors="surrogateescape")
        except OSError:
            raise RuntimeError("the mysql client could not run") from None

    def query(self, sql):
        """The statement's (header, rows), each field as the client escapes it in batch mode;
        ([], []) when it returns no rows."""
        marker = "usnm-archive-" + uuid.uuid4().hex
        try:
            self.process.stdin.write(f"{sql};\nSELECT '{marker}' AS marker;\n")
            self.process.stdin.flush()
        except OSError:
            raise Refused("a database statement failed; nothing after it ran") from None
        lines = []
        while True:
            line = self.process.stdout.readline()
            require(line, "a database statement failed; nothing after it ran")
            line = line.rstrip("\n")
            if line == marker:
                break
            lines.append(line)
        # The marker's own column header ends the statement's output.
        require(lines and lines[-1] == "marker", "unexpected database output")
        lines = [line.split("\t") for line in lines[:-1]]
        return (lines[0], lines[1:]) if lines else ([], [])

    def close(self):
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def sql_list(values):
    require(all(re.fullmatch(r"[A-Za-z0-9_]+", str(value)) for value in values), "invalid SQL value")
    return ", ".join(f"'{value}'" if isinstance(value, str) else str(int(value)) for value in values)


def chunks(values):
    return [values[i:i + DB_CHUNK] for i in range(0, len(values), DB_CHUNK)]


EXISTING_SQL = "SELECT COUNT(*) FROM workunit WHERE name REGEXP '^usnm_(ocrb_)?[0-9a-f]{64}$'"
# Finished as db_purge would have it: the workunit assimilated (2) with its input files deleted
# (2), and every result over (5) with its output files deleted (2). BOINC tracks a result's
# output-file cleanup apart from its workunit's; a row deleted before file_deleter is done
# with it would leave its uploads orphaned.
FINISHED_RESULT = "server_state = 5 AND file_delete_state = 2"
FINISHED_WORKUNIT = "assimilate_state = 2 AND file_delete_state = 2"


def db_rows(client, names):
    rows = []
    for part in chunks(sorted(names)):
        output = client.run(
            "SELECT w.id, w.name, w.assimilate_state, w.file_delete_state, "
            "(SELECT COUNT(*) FROM result r WHERE r.workunitid = w.id), "
            f"(SELECT COUNT(*) FROM result r WHERE r.workunitid = w.id AND NOT ({FINISHED_RESULT})) "
            f"FROM workunit w WHERE w.name IN ({sql_list(part)}) ORDER BY w.name")
        for line in output.splitlines():
            fields = line.split("\t")
            require(len(fields) == 6 and WORKUNIT.fullmatch(fields[1])
                    and all(re.fullmatch(r"-?[0-9]+", value) for i, value in enumerate(fields) if i != 1),
                    "unexpected database output")
            rows.append({"id": int(fields[0]), "name": fields[1], "assimilate_state": int(fields[2]),
                         "file_delete_state": int(fields[3]), "results": int(fields[4]),
                         "unfinished_results": int(fields[5])})
    return rows


def finished(row):
    return row["assimilate_state"] == 2 and row["file_delete_state"] == 2 and row["unfinished_results"] == 0


def existing(client):
    output = client.run(EXISTING_SQL).strip()
    require(output.isdecimal(), "unexpected database output")
    return int(output)


def columns(header, names):
    require(all(name in header for name in names), "unexpected database columns")
    return [header.index(name) for name in names]


def tsv(header, rows):
    lines = [header] + rows if rows else []
    return "".join("\t".join(fields) + "\n" for fields in lines).encode("utf-8", "surrogateescape")


def exported_ids(path):
    lines = path.read_bytes().decode("utf-8", "surrogateescape").splitlines()
    if not lines:
        return set()
    require(lines[0].split("\t")[0] == "id", f"{path} is not a workunit export")
    return {int(line.split("\t")[0]) for line in lines[1:]}


def db_chunk(session, batch, index, ids, prior=None):
    """Archives one chunk of the batch's workunits in one transaction. Its rows are locked,
    checked again and exported to the archive, and only then deleted. A crash before COMMIT
    rolls the deletes back, and the next attempt exports the rows again beside the first
    export; one after COMMIT leaves an export the next attempt finds the deleted rows in.

    With `prior` (the chunk's recorded part, whose still-deferred rows are `ids`), this is a
    re-check: it handles only those rows, and the part it writes adds to the recorded one."""
    directory = batch / "db"
    if prior is not None:
        # The recorded exports must still be as they were before anything is added to them.
        for path, digest in prior["files"].items():
            require((directory / path).is_file() and sha256_file(directory / path) == digest,
                    f"the archived db/{path} is missing or changed")
    earlier = sorted(directory.glob(f"chunk-{index:04d}-attempt-*/workunit.tsv"))
    session.query("START TRANSACTION")
    work_header, work = session.query(
        f"SELECT * FROM workunit WHERE id IN ({sql_list(ids)}) ORDER BY id FOR UPDATE")
    result_header, results = session.query(
        f"SELECT * FROM result WHERE workunitid IN ({sql_list(ids)}) ORDER BY id FOR UPDATE")
    w_id, w_assimilate, w_delete = columns(work_header, ("id", "assimilate_state", "file_delete_state")) \
        if work else (0, 0, 0)
    r_unit, r_server, r_delete = columns(result_header, ("workunitid", "server_state", "file_delete_state")) \
        if results else (0, 0, 0)
    unfinished = {int(row[r_unit]) for row in results if (row[r_server], row[r_delete]) != ("5", "2")}
    ready = sorted(int(row[w_id]) for row in work
                   if (row[w_assimilate], row[w_delete]) == ("2", "2") and int(row[w_id]) not in unfinished)
    present = {int(row[w_id]) for row in work}
    files = {}
    if ready:
        keep = set(ready)
        attempt = directory / f"chunk-{index:04d}-attempt-{len(earlier) + 1}"
        ready_work = [row for row in work if int(row[w_id]) in keep]
        ready_results = [row for row in results if int(row[r_unit]) in keep]
        for name, header, rows in (("workunit.tsv", work_header, ready_work),
                                   ("result.tsv", result_header, ready_results)):
            write_atomic(attempt / name, tsv(header, rows))
        # ROW_COUNT() in the same call: the marker query after each call resets it.
        deleted_results = int(session.query(
            f"DELETE FROM result WHERE workunitid IN ({sql_list(ready)}) AND {FINISHED_RESULT}; "
            "SELECT ROW_COUNT() AS deleted")[1][0][0])
        deleted_work = int(session.query(
            f"DELETE FROM workunit WHERE id IN ({sql_list(ready)}) AND {FINISHED_WORKUNIT} "
            "AND NOT EXISTS (SELECT 1 FROM result r WHERE r.workunitid = workunit.id); "
            "SELECT ROW_COUNT() AS deleted")[1][0][0])
        if (deleted_results, deleted_work) != (len(ready_results), len(ready)):
            session.query("ROLLBACK")
            raise Refused(f"chunk {index} deleted other rows than it exported; rolled back, stop and reconcile")
    session.query("COMMIT")
    before = set().union(*(exported_ids(path) for path in earlier)) if earlier else set()
    gone = set(ids) - present
    for path in sorted(directory.glob(f"chunk-{index:04d}-attempt-*/*.tsv")):
        files[str(path.relative_to(directory))] = sha256_file(path)
    part = {"chunk": index, "ids": len(ids), "deleted": ready,
            "deferred": sorted(present - set(ready)),
            # Deleted by an earlier attempt that stopped after its COMMIT: in that export.
            "deleted_earlier": sorted(gone & before),
            # Gone without an export here, as db_purge would leave them.
            "vanished": sorted(gone - before), "files": files}
    if prior is not None:
        part = {"chunk": index, "ids": prior["ids"],
                "deleted": sorted(prior["deleted"] + part["deleted"]),
                "deferred": part["deferred"],
                "deleted_earlier": sorted(prior["deleted_earlier"] + part["deleted_earlier"]),
                "vanished": sorted(prior["vanished"] + part["vanished"]),
                "files": {**files, **prior["files"]}}
        if part == prior:
            return prior
    write_json(directory / f"chunk-{index:04d}.json", part)
    return part


def db(args):
    batch = args.batch_dir.resolve()
    dispatched(batch)
    manifest_sha256 = sha256_file(batch / "manifest.json")
    bridge_receipt = read_json(batch / "receipts/bridge.json")
    require(bridge_receipt.get("complete") is True and bridge_receipt.get("manifest_sha256") == manifest_sha256
            and all(WORKUNIT.fullmatch(name) for name in bridge_receipt["workunits"]),
            "the batch's bridge step must be complete first, with this batch's manifest")
    names = bridge_receipt["workunits"]
    client = MysqlClient(args)
    plan_path = batch / "db-plan.json"
    receipt_path = batch / "receipts/db.json"
    rows = db_rows(client, names)
    ready = [row for row in rows if finished(row)]
    before = existing(client)
    if not args.apply:
        plan = read_json(plan_path) if plan_path.is_file() else None
        emit({"event": "boinc_archive_db", "schema_version": SCHEMA_VERSION, "apply": False,
              "batch": batch.name, "complete": receipt_path.is_file(), "resume": plan is not None,
              "chunks_done": len(list((batch / "db").glob("chunk-[0-9][0-9][0-9][0-9].json"))),
              "workunits": len(names), "present": len(rows), "absent": len(names) - len(rows),
              "ready": len(ready), "deferred": len(rows) - len(ready),
              "results": sum(row["results"] for row in ready), "existing_workunits": before})
        return 0
    require_apply(args)
    old = None
    if args.recheck_deferred:
        old = read_json(receipt_path) if receipt_path.is_file() else None
        require(old is not None and old.get("complete") is True
                and old.get("manifest_sha256") == manifest_sha256 and plan_path.is_file()
                and old.get("plan_sha256") == sha256_file(plan_path),
                "--recheck-deferred needs this batch's complete db receipt and its plan")
    if plan_path.is_file():
        plan = read_json(plan_path)
        require(plan.get("manifest_sha256") == manifest_sha256, "db-plan.json belongs to another batch")
        progress(f"resuming db step of batch {batch.name}")
    else:
        # Every present row is planned; whether it is finished is decided again under its lock.
        plan = {"schema_version": SCHEMA_VERSION, "step": "db", "manifest_sha256": manifest_sha256,
                "ids": sorted(row["id"] for row in rows),
                "before": {"existing_workunits": before, "present": len(rows), "ready": len(ready)}}
        write_json(plan_path, plan)
    parts = []
    session = client.session()
    try:
        for index, ids in enumerate(chunks(plan["ids"]), 1):
            done = batch / "db" / f"chunk-{index:04d}.json"
            if not done.is_file():
                require(old is None, f"db/{done.name} is missing; a complete receipt needs every chunk")
                parts.append(db_chunk(session, batch, index, ids))
            else:
                part = read_json(done)
                # Rows a chunk already deleted are never planned again; only its recorded
                # deferred rows are looked at, and each is checked again under its lock.
                if old is not None and part["deferred"]:
                    part = db_chunk(session, batch, index, part["deferred"], prior=part)
                parts.append(part)
    finally:
        session.close()
    deleted = {row for part in parts for row in part["deleted"] + part["deleted_earlier"]}
    left = [row["name"] for row in db_rows(client, names) if row["id"] in deleted]
    require(not left, f"{len(left)} of the batch's archived workunits are still in the database")
    exports = {path: digest for part in parts for path, digest in part["files"].items()}
    for path, digest in exports.items():
        require(sha256_file(batch / "db" / path) == digest, f"the archived db/{path} changed")
    if old is not None and all(old[key] == value for key, value in (
            ("deleted_workunits", len(deleted)), ("vanished", sum(len(part["vanished"]) for part in parts)),
            ("deferred", sum(len(part["deferred"]) for part in parts)), ("exports", exports))):
        # Nothing changed: the receipt stays as it is, so a second re-check is a no-op.
        emit({"event": "boinc_archive_db", "apply": True, "recheck_deferred": True, "changed": False, **old})
        return 0
    receipt = {
        "schema_version": SCHEMA_VERSION, "step": "db", "batch": batch.name, "complete": True,
        "finished_at": int(time.time()), "manifest_sha256": manifest_sha256,
        "plan_sha256": sha256_file(plan_path), "before": plan["before"],
        "after": {"existing_workunits": existing(client)},
        "deleted_workunits": len(deleted), "deferred": sum(len(part["deferred"]) for part in parts),
        "vanished": sum(len(part["vanished"]) for part in parts),
        "absent": len(names) - len(plan["ids"]), "exports": exports,
    }
    if old is not None:
        # The first apply's time stays; each changing re-check adds a line.
        receipt["finished_at"] = old["finished_at"]
        receipt["rechecks"] = old.get("rechecks", []) + [{
            "at": int(time.time()), "deleted_workunits": len(deleted) - old["deleted_workunits"],
            "deferred": receipt["deferred"]}]
    write_json(receipt_path, receipt)
    emit({"event": "boinc_archive_db", "apply": True, **receipt})
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = parser.add_subparsers(dest="step", required=True)

    def common(step):
        step.add_argument("--apply", action="store_true", help="change the stores (default: a read-only dry run)")
        step.add_argument("--confirm-controller-paused", action="store_true",
                          help=f"the operator stopped {UNIT}.timer and no tick is running "
                               "(bridge --slice-secs: that was so until the batch's dispatch step was complete)")

    def handoff_options(step):
        step.add_argument("--handoff", choices=("auto", "azure", "onprem"), default="auto",
                          help="where the hand-off is: the Azure container, or the root on the BOINC host "
                               "over its step runner; auto follows --ssh-reads in the plan's flags file "
                               "(boinc-priority-controller[.PLAN].flags beside --config)")
        step.add_argument("--side-by-side-file", default=SIDE_BY_SIDE_FILE,
                          help="the controller host's switch for plans that tick side by side: while it "
                               "exists each plan has a lock record of its own on the BOINC host")

    one = steps.add_parser("dispatch", help="the controller's state and the hand-off blobs (controller host)")
    one.add_argument("--config", type=Path, required=True, help="the controller's config")
    one.add_argument("--state-dir", type=Path, required=True, help="the controller's state directory")
    one.add_argument("--archive-dir", type=Path, help="where batches are archived (required with --apply)")
    one.add_argument("--pages", type=int, default=DEFAULT_PAGES, help=f"pages per batch (1 to {MAX_PAGES})")
    one.add_argument("--min-age-hours", type=int, default=DEFAULT_MIN_AGE_HOURS,
                     help="archive only pages published at least this long ago")
    one.add_argument("--controller-unit", default=UNIT,
                     help="the controller's systemd service and timer name, without the suffix")
    one.add_argument("--include-held", action="store_true",
                     help="also archive pages a held trust scope kept from publication (#835); "
                          "restore-held puts them back")
    one.add_argument("--gold-wait-hours", type=int, default=0,
                     help="with --include-held: leave a page whose host only lacked a gold report for "
                          "this long, so it can be published without a restore (default: 0, off)")
    one.add_argument("--gold-wait-pages", type=int, default=DEFAULT_GOLD_WAIT_PAGES,
                     help="with --gold-wait-hours: leave at most this many such pages, the newest "
                          f"(default: {DEFAULT_GOLD_WAIT_PAGES})")
    one.add_argument("--gold-wait-journals-under", type=int, default=0,
                     help="with --gold-wait-hours: leave such pages only while the hand-off has fewer "
                          "journals than this (default: 0, whatever their number)")
    one.add_argument("--include-failed", action="store_true",
                     help="also archive this plan's pages whose job failed for good and was dead-lettered "
                          "(#2725). A retry of such a job is no longer possible afterwards")
    one.add_argument("--include-penn-state", action="store_true",
                     help="also archive any plan's Penn State pages whose checked result is kept (#1592); the "
                          "result stays in the hand-off, and restore-penn-state puts the rest back")
    one.add_argument("--failed-min-age-hours", type=int, default=DEFAULT_FAILED_MIN_AGE_HOURS,
                     help="with --include-failed: only jobs that failed at least this long ago "
                          f"(default: {DEFAULT_FAILED_MIN_AGE_HOURS})")
    one.add_argument("--check-state-dir", type=Path, action="append",
                     help="another plan's state directory on the same hand-off (repeatable): pages "
                          "it has claimed or selected are not archived (#1713)")
    one.add_argument("--pre-copy", action="store_true",
                     help="copy the blobs of the pages a dispatch would archive now into <archive>/staging, with "
                          "the controller running, for a later --apply --short-pause (not with --apply)")
    one.add_argument("--short-pause", action="store_true",
                     help="with --apply: use the staged copies that are still the planned blobs, and leave the "
                          "whole-batch check and the receipt to --finish, after the controller is started again")
    one.add_argument("--finish", action="store_true",
                     help="check the batch a --short-pause dispatch drained and write its receipt, with the "
                          "controller running (not with --apply)")
    handoff_options(one)
    common(one)
    two = steps.add_parser("bridge", help="the bridge journals and spool outputs (BOINC host)")
    two.add_argument("--batch-dir", type=Path, required=True,
                     help="the batch's directory, with manifest.json and receipts/dispatch.json")
    two.add_argument("--handoff-dir", type=Path, required=True, help="the bridge's HANDOFF_DIR")
    two.add_argument("--results", type=Path, required=True, help="the BOINC project's results directory")
    two.add_argument("--lock-file", action="append",
                     help=f"a bridge step lock to hold (default: {', '.join(DEFAULT_BRIDGE_LOCKS)})")
    two.add_argument("--lock-wait-mins", type=minutes, default=DEFAULT_BRIDGE_LOCK_WAIT_MINS,
                     help="how long to wait for a held bridge lock before refusing "
                          f"(default: {DEFAULT_BRIDGE_LOCK_WAIT_MINS})")
    two.add_argument("--slice-secs", type=slice_length,
                     help=f"hold the locks for about this many seconds at a time (1 to {MAX_SLICE_SECS}) and let them "
                          "go between, so the bridge's other steps and the controller's ticks run while the batch "
                          "is archived. The batch is checked again at each hold, one read of the kept store gets "
                          "at most half of it, and a move under way when the time is up is finished. "
                          "Needs --dispatch-root")
    two.add_argument("--slice-gap-secs", type=slice_length, default=DEFAULT_SLICE_GAP_SECS,
                     help=f"how long the locks are let go before each slice (default: {DEFAULT_SLICE_GAP_SECS})")
    two.add_argument("--dispatch-root", type=Path,
                     help="the controller's hand-off root on this host, which holds dispatch/jobs/: the step "
                          "stops at a job exported again since the dispatch step. The plan keeps it, and a run "
                          "that resumes the plan without this option looks there too")
    two.add_argument("--leave-kept-pages", action="store_true",
                     help="remove a job's `page` without archiving it when a --kept-root holds the same bytes, "
                          "read and compared just before (#2508); any other page is archived")
    two.add_argument("--kept-root", type=kept_root, action="append", default=[],
                     help="a directory of the kept store, which holds keep/ and buffer/ (repeatable)")
    two.add_argument("--scan-stage", type=Path,
                     help="the scan staging tree, required with --leave-kept-pages and a mount of its own: a file "
                          "on its filesystem is not a kept copy")
    two.add_argument("--time-limit-mins", type=minutes,
                     help="when the caller stops this run: reading the kept store takes at most half of what "
                          "is left of it after the wait for the locks")
    common(two)
    locks = steps.add_parser("bridge-locks", help="waits until the bridge step's locks are free, and holds "
                                                  "none of them afterwards (BOINC host; read-only)")
    locks.add_argument("--handoff-dir", type=Path, required=True, help="the bridge's HANDOFF_DIR")
    locks.add_argument("--lock-file", action="append",
                       help=f"a bridge step lock to wait for (default: {', '.join(DEFAULT_BRIDGE_LOCKS)})")
    locks.add_argument("--lock-wait-mins", type=minutes, default=DEFAULT_BRIDGE_LOCK_WAIT_MINS,
                       help="how long to wait for a held bridge lock before refusing "
                            f"(default: {DEFAULT_BRIDGE_LOCK_WAIT_MINS})")
    three = steps.add_parser("db", help="the BOINC database's workunit and result rows")
    three.add_argument("--batch-dir", type=Path, required=True,
                       help="the batch's directory, after its bridge step")
    three.add_argument("--mysql-defaults-file", required=True, help="a mysql client defaults file")
    three.add_argument("--database", required=True, help="the BOINC database's name")
    three.add_argument("--mysql-ca", default="/usr/local/share/usnm/mysql-ca.pem", help="the server's CA")
    three.add_argument("--mysql", default="mysql", help="the mysql client")
    three.add_argument("--recheck-deferred", action="store_true",
                       help="with --apply on a batch whose receipt is complete: check the rows it "
                            "recorded as deferred again, and archive and delete those now finished")
    common(three)
    for step, what, one_page in (
            ("restore-held", "held pages, back for publishing", "held page"),
            ("restore-penn-state", "Penn State records, back beside their results", "Penn State page")):
        four = steps.add_parser(step, help=f"an archived batch's {what} (controller host)")
        four.add_argument("--config", type=Path, required=True, help="the controller's config")
        four.add_argument("--state-dir", type=Path, required=True, help="the controller's state directory")
        four.add_argument("--archive-dir", type=Path, required=True, help="where batches are archived")
        four.add_argument("--batch", required=True, help="the batch number, such as 0011")
        four.add_argument("--page", action="append",
                          help=f"restore only this {one_page} (repeatable; default: all)")
        four.add_argument("--controller-unit", default=UNIT,
                          help="the controller's systemd service and timer name, without the suffix")
        handoff_options(four)
        common(four)
    five = steps.add_parser("reconcile", help="a draining plan's stranded claimed pages, given back (controller host)")
    five.add_argument("--config", type=Path, required=True, help="the draining plan's config")
    five.add_argument("--state-dir", type=Path, required=True, help="the draining plan's state directory")
    five.add_argument("--check-config", type=Path, action="append",
                      help="another plan on the same hand-off container, checked before and after "
                           "(repeatable; each with its --check-state-dir, in the same order)")
    five.add_argument("--check-state-dir", type=Path, action="append",
                      help="that plan's state directory (repeatable)")
    five.add_argument("--kind", action="append", choices=RECONCILE_KINDS + (STRANDED_RETRY,),
                      help=f"what to give back (repeatable; default: the first three). {STRANDED_RETRY}, given "
                           "alone, gives back reserved retry children of pages the plan has no claim of (#1981)")
    five.add_argument("--bridge-jobs", type=Path,
                      help="a listing of the BOINC host's $HANDOFF_DIR/jobs, taken with the controller "
                           "stopped (needed for --kind unsubmitted)")
    five.add_argument("--archive-dir", type=Path, help="where runs are archived (required with --apply)")
    for kind in RECONCILE_KINDS + (STRANDED_RETRY,):
        five.add_argument(f"--expect-{kind}", type=int, metavar="N",
                          help=f"the dry run's count of {kind} pages (required with --apply)")
    five.add_argument("--expect-left-refusing", type=int, metavar="N",
                      help=f"with --kind {STRANDED_RETRY}: the dry run's left_refusing.count, to apply while "
                           "those pages, which the run leaves alone, are still refused afterwards")
    five.add_argument("--page", action="append",
                      help="restrict reconcile to this page (repeatable; every page must be claimed by the plan, "
                           f"or with --kind {STRANDED_RETRY} by no claim of it)")
    five.add_argument("--confirm-plan-draining", action="store_true",
                      help="the plan named by --config runs with --drain, or not at all")
    five.add_argument("--confirm-collision-only", action="store_true",
                      help="with --page, allow --apply on a live plan when every named page is journal-less "
                           "and its journal belongs to another plan")
    five.add_argument("--controller-unit", default=UNIT,
                      help="the controller's systemd service and timer name, without the suffix")
    handoff_options(five)
    common(five)
    steps.add_parser("kept-reader", help="internal: the child of bridge --leave-kept-pages")
    args = parser.parse_args(argv)
    if args.step == "kept-reader":
        return kept_reader()
    if args.step == "bridge" and not args.leave_kept_pages == bool(args.kept_root) == bool(args.scan_stage):
        parser.error("--leave-kept-pages, --kept-root and --scan-stage go together")
    if args.step == "bridge":
        args.kept_root = list(dict.fromkeys(args.kept_root))
        if len(args.kept_root) > MAX_KEPT_ROOTS:
            parser.error(f"--kept-root is given for more than {MAX_KEPT_ROOTS} directories")
    if args.step == "dispatch" and not 1 <= args.pages <= MAX_PAGES:
        parser.error(f"--pages is 1 to {MAX_PAGES}")
    if args.step == "dispatch":
        if args.apply + args.pre_copy + args.finish > 1:
            parser.error("--apply, --pre-copy and --finish are three separate runs")
        if args.short_pause and not args.apply:
            parser.error("--short-pause goes with --apply")
        if args.include_failed and (args.short_pause or args.pre_copy):
            # Both leave the controller running until the bridge step has ended.
            parser.error("--include-failed does not go with --short-pause or --pre-copy")
        if (args.pre_copy or args.finish) and args.archive_dir is None:
            parser.error("--pre-copy and --finish need --archive-dir")
    if args.step == "dispatch" and args.min_age_hours < 0:
        parser.error("--min-age-hours is 0 or more")
    if args.step == "dispatch" and args.failed_min_age_hours < 0:
        parser.error("--failed-min-age-hours is 0 or more")
    if args.step == "dispatch" and min(args.gold_wait_hours, args.gold_wait_pages,
                                           args.gold_wait_journals_under) < 0:
        parser.error("--gold-wait-hours, --gold-wait-pages and --gold-wait-journals-under are 0 or more")
    if args.step == "dispatch" and args.gold_wait_hours and not args.include_held:
        parser.error("--gold-wait-hours goes with --include-held")
    try:
        return {"dispatch": dispatch, "bridge": bridge, "bridge-locks": bridge_locks, "db": db,
                "restore-held": restore_held, "restore-penn-state": restore_penn_state,
                "reconcile": reconcile}[args.step](args)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        message = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
        emit({"event": "boinc_archive_failure", "schema_version": SCHEMA_VERSION, "step": args.step,
              "apply": getattr(args, "apply", False), "error": message}, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
