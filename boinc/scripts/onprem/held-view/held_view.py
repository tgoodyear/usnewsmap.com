#!/usr/bin/env python3
"""Publish the controller's held-pages lists as the view the ingest seeder reads (#1613).

    held_view.py --source DIR --view DIR [--lock-dir /run] [--plan-wait-secs 10]

--source is scheduler/held-pages/ of the on-prem hand-off. --view is the directory the seeder
lists (USNM_OCR_HANDOFF_URL, then scheduler/held-pages/). It runs on the BOINC host from a timer
and is not a controller step.

A plan's list is one generation of parts, <stem>.<NNNN>.json: the sorted list cut every 50,000
pages (batch_scheduler.Transport.publish_held), which the hand-off step renames into place one
part after another (handoff_write.held_pages). A copy made file by file can pair a new part
with an old one and lose the pages that moved across the cut. So, for each plan:

  1. The parts are read under the writer's locks, in the step runner's order (onprem-step.sh):
     the gate, the hand-off lock shared, the plan's lock exclusive. That shuts out a scoped and
     an unscoped write of this plan's parts. Each lock is tried without blocking and held only
     for the local read. A plan whose locks stay busy is skipped for this run.
  2. A set that a writer left half done is refused: the part numbers run from 0000 with no gap,
     no part is older than the one before it (one write renames them in order), and each part's
     ids sort after the previous part's.
  3. The view gets one file for the plan, <stem>.json, the union of its parts, written beside
     it and renamed into place. A reader gets the old list or the new one and never a mix. A
     skipped or refused plan keeps its last file. The reader (crates/usnm-ocr-local/src/
     held_pages.rs) merges every *.json under the prefix, so one file reads as the parts do.

Not caught: a writer that died after its new parts had replaced every old part and before it
wrote a further one (a list that grew past a cut). The source is then short itself, for the
controller's own claim step too, until that plan's next tick writes the list again.

Part files in the view (<stem>.<NNNN>.json, from the earlier file-by-file copy) are counted as
"legacy" and left alone. They read as settled pages for as long as they stay, and this does not
remove them: the reader skips a listed name that has gone, so a seed run that listed them before
the plan's one file existed would lose those pages. Remove them by hand once, with the seeder
stopped and no seed run active, and only after a run here whose JSON line has "busy", "refused"
and "missing" empty and "unknown" 0: every plan in the source then has its one file. A plan that
was skipped as busy before it ever had one is in "missing", and its part files are all the view
holds of it.

The view is on a share that other hosts write, and this runs as root. The staged file is made
new (O_EXCL, O_NOFOLLOW) and its mode is set on the open file, so a name planted there as a
link is never written through. The unit adds a read-only file system outside the view and the
lock directory.

Prints one JSON line. Exit 1 when a list was refused, a write failed, the source holds a name
this does not know, a plan in the source has no file in the view ("missing") or the view holds
legacy part files; else 0."""
import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

# boinc/scripts/handoff_lock.py and onprem-step.sh: the lock files and the holder notes.
HANDOFF_LOCK = "usnm-boinc-handoff.lock"
GATE = HANDOFF_LOCK + ".gate"
PLAN_LOCK = "usnm-boinc-handoff.plan-{plan}.lock"
HOLDER_SUFFIX = ".holder"
STEP = "held-view:snapshot"
# boinc/scripts/handoff_write.py: the plan pattern and the reader's limit and entry rules.
PLAN = re.compile(r"[A-Za-z0-9-]{1,64}")
MAX_BYTES = 64 << 20
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
DIGEST = re.compile(r"[0-9a-f]{64}")
PART = re.compile(r"(?P<stem>[A-Za-z0-9_-]{1,66})\.(?P<index>[0-9]{4})\.json")
MERGED = re.compile(r"(?P<stem>[A-Za-z0-9_-]{1,66})\.json")
RETRY_SECS = 0.25


class Busy(Exception):
    """A writer's lock is held: try again or skip the plan."""


class Refused(Exception):
    """The plan's parts are not one complete, valid generation."""


def stem_of(plan):
    """handoff_write.stem and batch_scheduler.held_pages_stem have the same rule."""
    return plan if plan[:1].isalnum() else f"p_{plan}"


def plan_of(stem):
    """The plan a file stem names, or None."""
    plan = stem[2:] if stem.startswith("p_") else stem
    return plan if PLAN.fullmatch(plan) and stem_of(plan) == stem else None


def note(lock_dir, name, plan, shared):
    """Record this process as a holder of lock `name`, as handoff_lock.note_holder does, so a
    step that finds the lock held can say who has it. Returns the note's path."""
    pid = os.getpid()
    path = lock_dir / (f"{name}{HOLDER_SUFFIX}.{pid}" if shared else f"{name}{HOLDER_SUFFIX}")
    info = {"pid": pid, "step": STEP, "plan": plan, "mode": "shared" if shared else "exclusive",
            "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    staged = lock_dir / f".holder-held-view.{pid}"
    with contextlib.suppress(OSError):
        staged.write_text(json.dumps(info, sort_keys=True))
        os.replace(staged, path)
    return path


@contextlib.contextmanager
def plan_locks(lock_dir, plan):
    """One try at the locks a write of this plan's parts holds. Raises Busy if one is taken.
    The notes go before the locks do, so a note never outlives its lock."""
    opened, notes = [], []

    def take(name, mode):
        handle = os.open(lock_dir / name, os.O_RDWR | os.O_CREAT, 0o644)
        opened.append(handle)
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(name) from None
        return handle

    try:
        gate = take(GATE, fcntl.LOCK_EX)
        take(HANDOFF_LOCK, fcntl.LOCK_SH)
        opened.remove(gate)
        os.close(gate)  # the turnstile: the gate goes as soon as the hand-off lock is held
        name = PLAN_LOCK.format(plan=plan)
        take(name, fcntl.LOCK_EX)
        notes.append(note(lock_dir, HANDOFF_LOCK, plan, shared=True))
        notes.append(note(lock_dir, name, plan, shared=False))
        yield
    finally:
        for path in notes:
            with contextlib.suppress(OSError):
                path.unlink()
        for handle in reversed(opened):
            os.close(handle)  # closing the file gives the lock up


def snapshot(source, stem):
    """This plan's parts as (number, mtime_ns, body) in part order. Call under plan_locks."""
    found = []
    for path in source.iterdir():
        match = PART.fullmatch(path.name)
        if match and match["stem"] == stem:
            found.append((int(match["index"]), path))
    parts = []
    for number, path in sorted(found):
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            if info.st_size > MAX_BYTES:
                raise Refused(f"part {number:04d} is over the reader's size limit")
            parts.append((number, info.st_mtime_ns, handle.read()))
    return parts


def pages_of(number, body):
    """The pages of one part, checked as the reader and handoff_write.validate_part check it."""
    try:
        doc = json.loads(body)
    except ValueError:
        raise Refused(f"part {number:04d} is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"schema_version", "pages"} \
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1 \
            or not isinstance(doc["pages"], dict):
        raise Refused(f"part {number:04d} is not {{schema_version: 1, pages: {{...}}}}")
    for doc_id, digests in doc["pages"].items():
        if not (SEGMENT.fullmatch(doc_id) and isinstance(digests, list) and digests
                and all(isinstance(d, str) and DIGEST.fullmatch(d) for d in digests)):
            raise Refused(f"part {number:04d} has an invalid entry for {doc_id[:40]}")
    return doc["pages"]


def merged(parts):
    """One list from a plan's parts, as bytes. Raises Refused unless they are one generation."""
    pages, highest, previous = {}, None, None
    for position, (number, mtime, body) in enumerate(parts):
        if number != position:
            raise Refused(f"part {position:04d} is missing")
        if previous is not None and mtime < previous:
            raise Refused(f"part {number:04d} is older than the part before it: a write stopped half way")
        previous = mtime
        part = pages_of(number, body)
        if part:
            if highest is not None and min(part) <= highest:
                raise Refused(f"part {number:04d} does not sort after the part before it")
            highest = max(part)
        pages.update(part)
    body = (json.dumps({"schema_version": 1, "pages": pages}, sort_keys=True, separators=(",", ":"))
            + "\n").encode()
    if len(body) > MAX_BYTES:
        raise Refused("the plan's list is over the reader's size limit for one file")
    return body


def publish(view, stem, body):
    """Put `body` at <stem>.json by a rename. False when the file already holds it."""
    target = view / f"{stem}.json"
    with contextlib.suppress(FileNotFoundError):
        if not target.is_symlink() and target.stat().st_size == len(body) and target.read_bytes() == body:
            return False
    # Other hosts can write the view's share, so a name there is never followed: what a stopped
    # run or anyone else left at the staged name is unlinked, and the file is made new.
    staged = view / f".{stem}.tmp"
    with contextlib.suppress(FileNotFoundError):
        staged.unlink()
    handle = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with open(handle, "wb") as out:
        os.fchmod(out.fileno(), 0o644)
        out.write(body)
        out.flush()
        os.fsync(out.fileno())
    os.replace(staged, target)
    return True


def names(directory, pattern):
    """The stems of the files in `directory` whose whole name matches `pattern`."""
    return {match["stem"] for match in (pattern.fullmatch(path.name) for path in directory.iterdir())
            if match and plan_of(match["stem"])}


def run(source, view, lock_dir, plan_wait_secs):
    result = {"event": "held_view", "published": [], "unchanged": [], "removed": [], "busy": [],
              "refused": {}, "unknown": 0, "legacy": 0, "missing": []}
    view.mkdir(parents=True, exist_ok=True)
    known = names(source, PART)
    result["unknown"] = sum(1 for path in source.iterdir() if not path.name.startswith(".")
                            and not ((match := PART.fullmatch(path.name)) and match["stem"] in known))
    # Never removed here: the reader lists the view and then reads each name, and skips one that
    # has gone, so a seed run that listed these before the plan's one file existed would lose them.
    result["legacy"] = sum(1 for path in view.iterdir() if PART.fullmatch(path.name))
    for stem in sorted(known | names(view, MERGED)):
        plan = plan_of(stem)
        deadline = time.monotonic() + plan_wait_secs
        try:
            while True:
                try:
                    with plan_locks(lock_dir, plan):
                        parts = snapshot(source, stem)
                    break
                except Busy:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(RETRY_SECS)
            target = view / f"{stem}.json"
            if parts:
                changed = publish(view, stem, merged(parts))
                result["published" if changed else "unchanged"].append(plan)
            elif target.exists():
                target.unlink()
                result["removed"].append(plan)
        except Busy:
            result["busy"].append(plan)
        except Refused as error:
            result["refused"][plan] = str(error)
        except OSError as error:
            result["refused"][plan] = f"{type(error).__name__}: {error.strerror}"
    # A plan with parts in the source and no file here: skipped or refused before its first one.
    result["missing"] = sorted(plan_of(stem) for stem in known
                               if not (view / f"{stem}.json").is_file() or (view / f"{stem}.json").is_symlink())
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--view", type=Path, required=True)
    parser.add_argument("--lock-dir", type=Path, default=Path("/run"))
    parser.add_argument("--plan-wait-secs", type=float, default=10.0)
    args = parser.parse_args(argv)
    if not 0 <= args.plan_wait_secs <= 60:
        parser.error("--plan-wait-secs must be 0..60")
    result = run(args.source, args.view, args.lock_dir, args.plan_wait_secs)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["refused"] or result["unknown"] or result["legacy"] or result["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
