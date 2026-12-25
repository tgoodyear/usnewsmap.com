#!/usr/bin/env python3
"""Turn a list of scans on disk into the scan inventory's first rows (#2351).

Reads a TSV of `doc_id<TAB>batch<TAB>absolute path`, one line per file (a page held in two
places has two lines), and each file's sidecar (`<path>.json`: bytes, sha256, the URL it came
from, when). Picks one file per page as its scan and writes two TSVs for backfill-load.sql:

  scans.tsv   doc_id, batch, store, relpath, size, sha256, format, source_url, fetched_at
  copies.tsv  doc_id, store, relpath, size, sha256

Every other file of a page is a copy with the purpose `duplicate`, to be compared byte for byte
with the scan before anything is removed. A second name for the scan's own file (a hard link, as
prefetch leaves in buffer/ when it promotes a scan to keep/) is not a copy: it is left out and
counted as hard_link. Nothing on disk is changed. Run it where the stores
are mounted at the paths the list names, then load the output as the database owner:

  scan_backfill.py --list local-scans.tsv --out DIR
  psql -v ON_ERROR_STOP=1 -v dir=DIR -d <database> -f backfill-load.sql

The scan is the first of: a file in the scan pool's keep/, then its buffer/, then the other
stores in the order --store gives them. A file whose sidecar is missing or unreadable is still
recorded, with its size from stat and no checksum; the report counts them (no_sidecar for scans,
copy_no_sidecar for copies).
"""
import argparse
import datetime
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

DOC_ID = re.compile(r"^[a-z0-9]+_[0-9]{4}-[0-9]{2}-[0-9]{2}_ed-[0-9]+_seq-[0-9]+$")
BATCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]*$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
FORMATS = {"jp2", "tif", "jpg", "pdf"}
BATCH_SIZE = 4096  # files handed to the thread pool at a time
# Store name -> the paths it is mounted at, in preference order for the page's scan.
DEFAULT_STORES = [
    ("ocr-scans", ["/cold/ocr-scans", "/tank/ocr/scans"]),
    ("handoff-scans", ["/tank/handoff-scans"]),
    ("boinc-bulk-handoff", ["/tank/boinc-bulk/handoff-scans"]),
]


def parse_store(text):
    name, sep, paths = text.partition("=")
    if not sep or not re.match(r"^[a-z0-9][a-z0-9-]*$", name) or not paths:
        raise argparse.ArgumentTypeError(f"--store wants NAME=PATH[,PATH...], got {text!r}")
    roots = [p.rstrip("/") for p in paths.split(",")]
    if any(not r.startswith("/") for r in roots):
        raise argparse.ArgumentTypeError(f"--store paths must be absolute: {text!r}")
    return name, roots


def locate(path, stores):
    """(store, relpath, rank) for an absolute path, or None if no store holds it."""
    norm = os.path.normpath(path)
    if norm != path or not path.startswith("/"):
        return None
    for rank, (name, roots) in enumerate(stores):
        for root in roots:
            if path.startswith(root + "/"):
                rel = path[len(root) + 1:]
                # In the scan pool, keep/ comes before buffer/.
                sub = 0 if rel.startswith("keep/") else 1
                return name, rel, (rank, sub)
    return None


def sidecar(path):
    """What the file's sidecar says, checked; {} when there is none or it can't be read."""
    try:
        with open(path + ".json", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    out = {}
    if isinstance(meta.get("bytes"), int) and meta["bytes"] > 0:
        out["size"] = meta["bytes"]
    if isinstance(meta.get("sha256"), str) and SHA256.fullmatch(meta["sha256"]):
        out["sha256"] = meta["sha256"]
    if isinstance(meta.get("format"), str) and meta["format"] in FORMATS:
        out["format"] = meta["format"]
    url = meta.get("loc_url")
    if isinstance(url, str) and url and not any(c in url for c in "\t\n\r\\"):
        out["source_url"] = url
    if timestamp(meta.get("fetched_at")):
        out["fetched_at"] = meta["fetched_at"]
    return out


def timestamp(value):
    """Whether value is an ISO 8601 time with a zone, as the sidecars write it."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(Z|[+-][0-9]{2}:?[0-9]{2})", value):
        return False
    try:
        return datetime.datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def describe(item):
    """Size and sidecar facts for one file; None if the file is gone."""
    doc_id, batch, path, where = item
    try:
        st = os.stat(path)
    except OSError:
        return None
    size = st.st_size
    meta = sidecar(path)
    if meta.get("size") not in (None, size):
        # The sidecar describes other bytes; trust only the file.
        meta = {k: v for k, v in meta.items() if k in ("source_url", "fetched_at", "format")}
    meta["size"] = size
    meta["inode"] = (st.st_dev, st.st_ino)
    if "format" not in meta:
        ext = path.rsplit(".", 1)[-1].lower()
        if ext in FORMATS:
            meta["format"] = ext
    return doc_id, batch, path, where, meta


def read_list(lines, stores, report):
    items = []
    for n, raw in enumerate(lines, 1):
        line = raw.rstrip("\n")
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            report["bad_line"] += 1
            continue
        doc_id, batch, path = parts
        if not DOC_ID.match(doc_id) or not BATCH.match(batch):
            report["bad_line"] += 1
            continue
        where = locate(path, stores)
        if where is None:
            report["no_store"] += 1
            continue
        items.append((doc_id, batch, path, where))
    return items


def plan(described, report):
    """Pick each page's scan; the rest are its copies."""
    pages = {}
    for d in described:
        if d is None:
            report["missing_file"] += 1
            continue
        if d[4]["size"] == 0:
            # An empty file isn't a scan (the tables need size > 0): counted, not loaded.
            report["empty_file"] += 1
            continue
        pages.setdefault(d[0], []).append(d)
    scans, copies = [], []
    for doc_id in sorted(pages):
        files = sorted(pages[doc_id], key=lambda d: (d[3][2], d[3][0], d[3][1]))
        seen = set()
        files = [d for d in files if (d[3][0], d[3][1]) not in seen and not seen.add((d[3][0], d[3][1]))]
        first = files[0]
        _, batch, _, (store, rel, _), meta = first
        if "sha256" not in meta:
            report["no_sidecar"] += 1
        scans.append((doc_id, batch, store, rel, meta["size"], meta.get("sha256"), meta.get("format"),
                      meta.get("source_url"), meta.get("fetched_at")))
        for _, _, _, (cstore, crel, _), cmeta in files[1:]:
            if cmeta["inode"] == meta["inode"]:
                # The scan's own file under another name: nothing to compare or remove.
                report["hard_link"] += 1
                continue
            copies.append((doc_id, cstore, crel, cmeta["size"], cmeta.get("sha256")))
            if "sha256" not in cmeta:
                report["copy_no_sidecar"] += 1
            if cmeta.get("sha256") and meta.get("sha256") and cmeta["sha256"] != meta["sha256"]:
                report["sidecar_sha_differs"] += 1
    report["pages"] = len(scans)
    report["copies"] = len(copies)
    return scans, copies


def tsv_field(value):
    # COPY's text format: \N is null; the values never hold a tab, newline or backslash.
    if value is None:
        return r"\N"
    text = str(value)
    if any(c in text for c in "\t\n\r\\"):
        raise ValueError(f"field can't go in a TSV: {text!r}")
    return text


def write_tsv(path, rows):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        for row in rows:
            f.write("\t".join(tsv_field(v) for v in row) + "\n")
    os.replace(path + ".tmp", path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", required=True, help="TSV of doc_id, batch, absolute path")
    ap.add_argument("--out", required=True, help="directory for scans.tsv, copies.tsv and report.json")
    ap.add_argument("--store", action="append", type=parse_store,
                    help="NAME=PATH[,PATH...], in preference order (default: the three stores of 6 Dec 2026)")
    ap.add_argument("--threads", type=int, default=16, help="files read at once (default 16)")
    args = ap.parse_args(argv)
    stores = args.store or DEFAULT_STORES
    if args.threads < 1:
        ap.error("--threads must be at least 1")
    report = {k: 0 for k in ("bad_line", "no_store", "missing_file", "empty_file", "no_sidecar",
                              "copy_no_sidecar", "sidecar_sha_differs", "hard_link")}
    with open(args.list, encoding="utf-8") as f:
        items = read_list(f, stores, report)
    described = []
    with ThreadPoolExecutor(max_workers=args.threads) as pool:
        # map queues every item it is given at once, so hand it a slice at a time.
        for start in range(0, len(items), BATCH_SIZE):
            described.extend(pool.map(describe, items[start:start + BATCH_SIZE]))
    scans, copies = plan(described, report)
    os.makedirs(args.out, exist_ok=True)
    write_tsv(os.path.join(args.out, "scans.tsv"), scans)
    write_tsv(os.path.join(args.out, "copies.tsv"), copies)
    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True)
        f.write("\n")
    json.dump(report, sys.stdout, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
