#!/usr/bin/env python3
"""Checks and files one feeder chunk on the BOINC server container, before quality-stage (#962).

quality-ship.sh runs it in the BOINC server container as `python3 - --campaign C --chunk c00001` with this file on
stdin, after it has unpacked the chunk into <share>/quality/<campaign>/incoming/<chunk>/.

  quality_receive.py --campaign NAME --chunk NAME [--share /srv/usnm-boinc/project]
      [--places-from v1-wave9] [--after-submit]

It checks every file against the chunk's SHA256SUMS and that every page in sample.jsonl has
its scans/<doc_id>.jpg and .xml and texts/<doc_id>.json. quality-stage takes a page whose
scan is missing from tile.loc.gov, so that check is what keeps the BOINC server from ever
asking LoC for a page. It then moves the scans and texts into the campaign's scans/ and
texts/, copies places.txt from --places-from once, and prints the sample's path inside the
bridge container (/project/...) and its languages, tab-separated, for the stage step.

--after-submit, once quality-submit has handed every bundle to create_work (each has its
`submitted` marker), frees the chunk's copies the server no longer needs: the received scans
and texts, the per-page units' page.jpg, loc.xml and texts.json (their quality.json stays, so
staging never takes the page again), and incoming/<chunk>. The bundle units keep their files
(qwen stage cuts crops from them) and submit has copied them into the download tree.
While a unit that isn't submitted can't be read, it may hold a page of this chunk: then only
incoming/<chunk> is removed, and the other copies stay.
Status 3: a bundle named after another chunk's page holds a page of this one and isn't submitted
yet. Nothing is freed, and the same call works once that chunk has gone out.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CHUNK_RE = re.compile(r"^c[0-9]{5}$")
DOC_RE = re.compile(r"^[a-z0-9]+_\d{4}-\d{2}-\d{2}_ed-\d+_seq-\d+$")
WAITS = 3
OWNER = 1000  # boincadm, as the rest of the project tree


def fail(msg):
    sys.exit(f"error: {msg}")


def own(path):
    info = os.lstat(path)
    if (info.st_uid, info.st_gid) != (OWNER, OWNER):
        os.lchown(path, OWNER, OWNER)


def sample_docs(path):
    with open(path) as f:
        return [json.loads(line)["doc_id"] for line in f]


def bundle_docs(path):
    with open(os.path.join(path, "quality.json")) as f:
        job = json.load(f)
    docs = [p["doc_id"] for p in job.get("pages") or []] or [job["doc_id"]]
    if not all(isinstance(d, str) for d in docs):
        raise ValueError("a page id is not a string")
    return docs


def named_doc(name):
    """The page a unit is named after: bundle-<n>-<doc_id>, or <doc_id> for a single page."""
    return name.split("-", 2)[-1] if name.startswith("bundle-") else name


def after_submit(camp, inc):
    units = os.path.join(camp, "units")
    docs = sample_docs(os.path.join(inc, "sample.jsonl"))
    # Every page of the chunk must be in a submitted unit, or have LoC's `missing` marker, before
    # anything is freed: a bundle whose quality.json the share lost after staging is skipped by
    # submit, and freeing its pages then would lose them. A run names its bundles after its first
    # page (bundle-<n>-<doc_id>), so the chunk's own are found without reading every bundle; a
    # directory without quality.json is no bundle (a crash stopped packing; staging removes it).
    # A unit whose quality.json can't be read covers no page, and is this chunk's only by its name:
    # a damaged one of another chunk waits for that chunk and never stops this one. While it isn't
    # submitted it may hold any page, so this chunk's copies stay: its repair may need them.
    names = os.listdir(units) if os.path.isdir(units) else []
    wanted = set(docs)
    own = [n for n in names if n.startswith("bundle-") and named_doc(n) in wanted]
    # Every other unsubmitted one is read too, even once the chunk's pages are covered: staging it
    # again may need this chunk's scans. Submitted ones are read only while a page is still missing.
    mine = set(own)
    rest = [n for n in names if n not in mine]
    sent = [n for n in rest if os.path.exists(os.path.join(units, n, "submitted"))]
    done = set(sent)
    unsent = [n for n in rest if n not in done]
    covered, left = set(), docs
    unknown = []
    for group in (own, unsent, sent):
        if group is sent and not left:
            break
        for n in group:
            b = os.path.join(units, n)
            if not os.path.isfile(os.path.join(b, "quality.json")):
                continue
            try:
                members = bundle_docs(b)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                print(f"{n}: quality.json can't be read ({e})", file=sys.stderr)
                members = []
            if not os.path.exists(os.path.join(b, "submitted")):
                if named_doc(n) in wanted:
                    fail(f"{n} has no submitted marker; nothing freed")
                # Staging the chunk it is named after repairs it, and may need this chunk's scans.
                if wanted.intersection(members):
                    print(f"{n} has no submitted marker and is another chunk's; nothing freed yet",
                          file=sys.stderr)
                    sys.exit(WAITS)
                if not members:
                    unknown.append(n)
                continue
            covered.update(members)
        left = [d for d in docs if d not in covered
                and not any(os.path.exists(os.path.join(camp, t, d, "missing")) for t in ("pages", "units"))]
    if left:
        fail(f"{len(left)} pages are in no submitted unit (first {left[0]}); nothing freed")
    # The shipper receives the next chunk while this one stages and submits: a page that chunk
    # holds too keeps its scan and texts, so its stage never has to ask LoC.
    # One that can't be read (a receive cut short) keeps all of this chunk's copies: they are
    # freed with a later chunk's, or never, which costs disk, not correctness.
    keep = set(docs) if unknown else set()
    if unknown:
        print(f"{len(unknown)} units not submitted can't be read (first {unknown[0]}); "
              "this chunk's scans and texts stay", file=sys.stderr)
    incoming = os.path.dirname(inc)
    for other in os.listdir(incoming):
        sample = os.path.join(incoming, other, "sample.jsonl")
        if other == os.path.basename(inc) or not CHUNK_RE.match(other) or not os.path.exists(sample):
            continue
        try:
            keep.update(sample_docs(sample))
        except (OSError, ValueError, KeyError, TypeError):
            keep.update(docs)
    freed = 0
    for d in docs:
        if not DOC_RE.match(d):
            fail(f"not a page id: {d}")
        if d in keep:
            continue
        paths = [os.path.join(camp, "scans", f"{d}.jpg"), os.path.join(camp, "scans", f"{d}.xml"),
                 os.path.join(camp, "texts", f"{d}.json"), os.path.join(camp, "texts", f"{d}.ours.xml")]
        paths += [os.path.join(camp, "pages", d, n) for n in ("page.jpg", "loc.xml", "texts.json")]
        for p in paths:
            if os.path.isfile(p):
                freed += os.path.getsize(p)
                os.remove(p)
    shutil.rmtree(inc)
    print(f"freed {freed} bytes for {len(docs)} pages")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--chunk", required=True)
    ap.add_argument("--share", default="/srv/usnm-boinc/project")
    ap.add_argument("--places-from", default="v1-wave9")
    ap.add_argument("--after-submit", action="store_true")
    a = ap.parse_args(argv)
    if not NAME_RE.match(a.campaign) or not NAME_RE.match(a.places_from):
        fail("--campaign and --places-from: 1-41 of [a-z0-9-]")
    if not CHUNK_RE.match(a.chunk):
        fail("--chunk: c and five digits")
    camp = os.path.join(a.share, "quality", a.campaign)
    inc = os.path.join(camp, "incoming", a.chunk)
    if a.after_submit:
        after_submit(camp, inc)
        return
    if not os.path.isfile(os.path.join(inc, "READY")):
        fail(f"{inc} has no READY")

    listed = {}
    with open(os.path.join(inc, "SHA256SUMS")) as f:
        for line in f:
            want, rel = line.rstrip("\n").split("  ", 1)
            if rel.startswith("/") or ".." in rel.split("/"):
                fail(f"bad path in SHA256SUMS: {rel}")
            listed[rel] = want
    for rel, want in listed.items():
        h = hashlib.sha256()
        with open(os.path.join(inc, rel), "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest() != want:
            fail(f"{rel}: sha256 differs from SHA256SUMS")
    docs = []
    with open(os.path.join(inc, "sample.jsonl")) as f:
        for line in f:
            d = json.loads(line)["doc_id"]
            if not DOC_RE.match(d):
                fail(f"not a page id: {d}")
            for rel in (f"scans/{d}.jpg", f"scans/{d}.xml", f"texts/{d}.json"):
                if rel not in listed:
                    fail(f"{d}: {rel} missing; staging it would ask LoC")
            docs.append(d)
    if not docs:
        fail("empty sample")

    # On the share each chown is a synchronous write to disk, and even an lstat of every entry in
    # texts/ (thousands of files from earlier chunks) cost minutes a chunk. So own only what this
    # run created or moved: the files it moves in, the directories and places.txt it may have
    # made, the chunk's own incoming tree, and camp itself. Earlier chunks' entries were owned
    # by their runs and are never walked.
    touched = []
    for sub in ("scans", "texts"):
        os.makedirs(os.path.join(camp, sub), exist_ok=True)
        touched.append(os.path.join(camp, sub))
        for name in os.listdir(os.path.join(inc, sub)):
            dest = os.path.join(camp, sub, name)
            os.replace(os.path.join(inc, sub, name), dest)
            touched.append(dest)
    places = os.path.join(camp, "places.txt")
    if not os.path.exists(places):
        shutil.copyfile(os.path.join(a.share, "quality", a.places_from, "places.txt"), places)
    touched.append(places)
    touched.append(os.path.dirname(inc))
    for root, dirs, files in os.walk(inc):
        touched.append(root)
        touched.extend(os.path.join(root, n) for n in files)
    for path in touched:
        own(path)
    own(camp)
    with open(os.path.join(inc, "langs.txt")) as f:
        langs = f.read().strip()
    if not re.match(r"^[a-z]{3}(,[a-z]{3})*$", langs):
        fail("bad langs.txt")
    sample = "/project/" + os.path.relpath(os.path.join(inc, "sample.jsonl"), a.share)
    print(f"{sample}\t{langs}\t{len(docs)}")


if __name__ == "__main__":
    main()
