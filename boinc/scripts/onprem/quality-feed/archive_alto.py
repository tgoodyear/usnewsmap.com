#!/usr/bin/env python3
"""Cache selected pages' original ALTO from retained LoC archives; no network requests.

Run on the archive host with --pages FILE (or --pages - for JSONL on stdin),
--archives DIR and --out DIR. Input is quality_feed.py select's JSONL.
Only named regular XML members are read; nothing is extracted as a filesystem path.
Missing pages are reported, not replaced with empty ALTO.
"""
import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import sys
import tarfile
import threading
import time

DOC = re.compile(r"^[a-z0-9]+_\d{4}-\d{2}-\d{2}_ed-\d+_seq-\d+$")
BATCH = re.compile(r"^[a-z]+_[a-zA-Z0-9]+$")
MAX_ALTO = 32 * 1024 * 1024
CHECK_THREADS = 8  # cached pages checked at the same time
ARCHIVES_AT_ONCE = 3  # each scan decompresses on a core of its own
ARCHIVE = re.compile(r"^[a-z]+_[a-zA-Z0-9]+_ver(?:0[1-9]|[1-9][0-9])\.tar\.bz2$")


def available_archives(archives):
    names = sorted(p.name for p in archives.glob("*.tar.bz2") if ARCHIVE.fullmatch(p.name) and p.is_file())
    if len(names) > 100000:
        raise ValueError("archive inventory exceeds bounded source catalog")
    return names


def member_doc(name):
    while name.startswith("./"):
        name = name[2:]
    fields = name.split("/")
    if name.startswith("/") or any(p in ("", ".", "..") for p in fields) or len(fields) < 5:
        return None
    ed, seq, filename = fields[-3:]
    if filename != "ocr.xml" or not ed.startswith("ed-") or not seq.startswith("seq-"):
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields[-4]):
        title, date = fields[-5:-3]
    elif len(fields) >= 7:
        title = fields[-7]
        date = "-".join(fields[-6:-3])
    else:
        return None
    try:
        dt.date.fromisoformat(date)
    except ValueError:
        return None
    doc = f"{title}_{date}_{ed}_{seq}"
    return doc if DOC.fullmatch(doc) else None


def atomic(path, raw):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def is_cached(out, doc, signature):
    """Whether `doc`'s ALTO is already in `out`, unchanged, from the archive `signature` names."""
    receipt = out / (doc + ".provenance.json")
    xml = out / (doc + ".xml")
    if not (receipt.exists() and xml.exists()):
        return False
    previous = json.loads(receipt.read_text())
    return (all(previous.get(k) == v for k, v in signature.items())
            and previous.get("doc_id") == doc
            and hashlib.sha256(xml.read_bytes()).hexdigest() == previous.get("sha256"))


def check_all(call, checks):
    """{check: call(check)}, CHECK_THREADS at a time. Once one fails, or this run is interrupted, no
    other begins and the error is raised at once: a read stalled on the disk is left to its daemon
    thread, where a ThreadPoolExecutor would wait for it. So `call` must only read."""
    todo, done = deque(checks), queue.SimpleQueue()

    def worker():
        while True:
            try:
                check = todo.popleft()
            except IndexError:
                return
            try:
                done.put((check, call(check), None))
            except BaseException as error:
                todo.clear()  # before the error is out, so this thread and the others take no more
                done.put((check, None, error))
                return

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(CHECK_THREADS, len(checks)))]
    results = {}
    try:
        for thread in threads:
            thread.start()
        for _ in checks:
            check, result, error = done.get()
            if error is not None:
                raise error
            results[check] = result
    except BaseException:
        todo.clear()
        raise
    for thread in threads:
        thread.join()
    return results


def archive_signature(archive):
    info = archive.stat()
    return {"archive": archive.name, "archive_bytes": info.st_size, "archive_mtime_ns": info.st_mtime_ns}


def scan(archive, wanted, out, stop):
    """Cache the `wanted` pages `archive` holds and give them in archive order. Ends early, between
    two members, once `stop` is set."""
    wanted = set(wanted)
    found = []
    signature = archive_signature(archive)
    with tarfile.open(archive, "r|bz2") as packed:
        for member in packed:
            if stop.is_set():
                break
            doc = member_doc(member.name)
            if doc not in wanted:
                continue
            if not member.isfile() or not 0 < member.size <= MAX_ALTO:
                raise ValueError(f"{archive.name}: invalid ALTO member {member.name}")
            with packed.extractfile(member) as f:
                raw = f.read(MAX_ALTO + 1)
            if len(raw) != member.size:
                raise ValueError(f"{doc}: truncated archive ALTO")
            provenance = {**signature, "member": member.name, "doc_id": doc,
                          "sha256": hashlib.sha256(raw).hexdigest()}
            atomic(out / (doc + ".xml"), raw)
            atomic(out / (doc + ".provenance.json"), json.dumps(provenance, sort_keys=True).encode())
            wanted.remove(doc)
            found.append(doc)
            if not wanted:
                break
    return found


def extract(pages, archives, out, max_seconds=1800):
    out.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max_seconds
    groups = {}
    for row in pages:
        doc, batch, version = row["doc_id"], row["batch"], int(row["batch_version"])
        if not DOC.fullmatch(doc) or not BATCH.fullmatch(batch) or not 1 <= version <= 99:
            raise ValueError("invalid archive page identity")
        groups.setdefault((batch, version), set()).add(doc)
    groups = {archives / f"{batch}_ver{version:02d}.tar.bz2": sorted(docs)
              for (batch, version), docs in sorted(groups.items())}
    signatures = {archive: archive_signature(archive) for archive in groups if archive.is_file()}
    checks = [(archive, doc) for archive in signatures for doc in groups[archive]]
    cached = check_all(lambda check: is_cached(out, check[1], signatures[check[0]]), checks)
    stop, failed, admission = threading.Event(), threading.Event(), threading.Lock()
    wanted, scans, running = {}, {}, set()

    def begin(archive, first):
        """`scan`, or None if another has failed, the run was interrupted or the deadline has passed
        by the time a thread is free. The deadline does not hold back the first archive."""
        with admission:
            if stop.is_set() or failed.is_set() or (not first and time.monotonic() >= deadline):
                return None
        try:
            return scan(archive, wanted[archive], out, stop)
        except BaseException:
            with admission:
                failed.set()
            raise

    with ThreadPoolExecutor(ARCHIVES_AT_ONCE) as pool:
        try:
            for archive in signatures:
                # Two archives may hold the same page: let the earlier one end, as it may replace
                # the page's XML and receipt, then check again. The last archive's page is kept.
                overlapping = [scans[a] for a in scans if not set(wanted[a]).isdisjoint(groups[archive])]
                if overlapping:
                    wait(overlapping)
                    for doc in groups[archive]:
                        cached[archive, doc] = is_cached(out, doc, signatures[archive])
                wanted[archive] = [doc for doc in groups[archive] if not cached[archive, doc]]
                if not wanted[archive]:
                    continue
                if len(running) == ARCHIVES_AT_ONCE:
                    _, running = wait(running, return_when=FIRST_COMPLETED)
                # An archive once begun is read to its end, unless it is the one that fails: its
                # verified cache survives the next tick. After a failure or the deadline no other
                # is begun, but the first always is.
                if failed.is_set():
                    break
                scans[archive] = pool.submit(begin, archive, not scans)
                running.add(scans[archive])
            wait(running)
        except BaseException:  # interrupted: leaving the pool would otherwise wait for whole archives
            stop.set()
            raise
    found = {archive: future.result() for archive, future in scans.items()}  # raises a scan's error
    report = {"cached": [], "missing": [], "pending": []}
    for archive, docs in groups.items():
        if archive not in signatures:
            report["missing"].extend(docs)
            continue
        report["cached"].extend(doc for doc in docs if cached[archive, doc])
        if found.get(archive) is not None:
            report["cached"].extend(found[archive])
            report["missing"].extend(doc for doc in wanted[archive] if doc not in found[archive])
        else:
            report["pending"].extend(wanted[archive])
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pages", required=True)
    ap.add_argument("--archives", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--max-seconds", type=int, default=1800,
                    help="Begin no archive after this budget; those begun, at least one, are read to the end.")
    args = ap.parse_args()
    if args.max_seconds < 1:
        ap.error("--max-seconds must be positive")
    with (sys.stdin if args.pages == "-" else open(args.pages)) as f:
        pages = [json.loads(line) for line in f if line.strip()]
    print(json.dumps({**extract(pages, args.archives, args.out, args.max_seconds),
                      "available_archives": available_archives(args.archives)}, sort_keys=True))


if __name__ == "__main__":
    main()
