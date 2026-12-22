"""Draw check-site page samples for new held languages (fra, ces, rus, dan, fin, spa) and stage their inputs.

The it/pl draw (../itpl/prep_itpl.py) applied to held readings from the #835 held-page archive. The index
(--tsv, built from the archive's quarantine records) has one row per held page: doc_id, language, profile,
loc_batch, archive_batch, job, alto_path (relative to the archive root), scan_url. A page's language is its
queue message's, as the claim used it.

Sample: per language, pages rotate over (title, decade) cells in a fixed order, each cell's pages ordered by
sha256(seed:doc_id), one page per cell per round, until N pages (a cell runs dry and drops out). Same rule and
seed as it/pl.

  --draw-only: writes OUT/sample-<code>.txt (doc ids) and OUT/stage-<code>.txt (alto_path per drawn page, for
  the host-side copy of the held ALTO into --held-root) and stops.
  Otherwise: also writes OUT/<code>/pages.jsonl (drawn pages whose scan is on disk; the rest are left out), links OUT/<code>/ours/<doc_id>.xml to --held-root/<alto_path>,
  and extracts LoC's ALTO into OUT/<code>/work/loc/ from --locbulk.

  python3 -I prep_newlang.py --tsv held-newlang.tsv --held-root HELD --out OUT [--n 150] [--seed 1] [--draw-only]
"""
import argparse
import collections
import glob
import hashlib
import json
import os
import subprocess
import sys
import tarfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "edge", "check", "tools"))
from english_pages import canonical, member_doc  # noqa: E402

LANGS = (("fra", "fr"), ("ces", "cs"), ("rus", "ru"), ("dan", "da"), ("fin", "fi"), ("spa", "es"))

ap = argparse.ArgumentParser()
ap.add_argument("--tsv", required=True); ap.add_argument("--held-root", required=True); ap.add_argument("--out", required=True)
ap.add_argument("--titles", help="titles.json (lccn, name) for labels; the lccn is shown without it")
ap.add_argument("--scans", default="/data/ocr-scans-cold/keep", help="local scan tree: <batch>/<lccn>/<date>/<ed>/<seq>.jp2 (or .jpg)")
ap.add_argument("--locbulk", default="/data/locbulk/ocr", help="folder of LoC's bulk OCR archives")
ap.add_argument("--n", type=int, default=150); ap.add_argument("--seed", default="1")
ap.add_argument("--draw-only", action="store_true")
ap.add_argument("--langs", help="comma-separated codes to draw (e.g. es); default all; each language's draw is independent")
a = ap.parse_args()
if a.langs:
    LANGS = tuple(p for p in LANGS if p[1] in a.langs.split(","))
a.out = os.path.abspath(a.out)
a.scans = os.path.abspath(a.scans)  # pick_pages.py roots the stored path at /
os.makedirs(a.out, exist_ok=True)
names = {t["lccn"]: t["name"] for t in json.load(open(a.titles))} if a.titles else {}
lines = open(a.tsv, encoding="utf-8").read().splitlines()
hdr = lines[0].split("\t")
rows = [dict(zip(hdr, l.split("\t"))) for l in lines[1:]]


def scan_path(r):
    """The page's local scan: the .jp2, else the scan fetcher's .jpg; the .jp2 path when neither is there."""
    lccn, date, ed, seq = r["doc_id"].split("_")
    stem = os.path.join(a.scans, r["loc_batch"], lccn, date, ed.split("-")[1], seq.split("-")[1])
    return stem + ".jpg" if not os.path.exists(stem + ".jp2") and os.path.exists(stem + ".jpg") else stem + ".jp2"


for lang, code in LANGS:
    pool = {r["doc_id"]: r for r in rows if r["language"] == lang}.values()  # one row per page
    cells = collections.defaultdict(list)
    for r in pool:
        lccn, date = r["doc_id"].split("_")[:2]
        cells[(lccn, date[:3])].append(r)
    for k in cells:
        cells[k].sort(key=lambda r: hashlib.sha256(f"{a.seed}:{r['doc_id']}".encode()).hexdigest())
    order = sorted(cells)
    chosen = []
    while len(chosen) < a.n and any(cells[k] for k in order):
        for k in order:
            if cells[k] and len(chosen) < a.n:
                chosen.append(cells[k].pop(0))
    chosen.sort(key=lambda r: r["doc_id"])
    lst = os.path.join(a.out, f"sample-{code}.txt")
    open(lst, "w").write("".join(r["doc_id"] + "\n" for r in chosen))
    open(os.path.join(a.out, f"stage-{code}.txt"), "w").write("".join(r["alto_path"] + "\n" for r in chosen))
    print(code, len(chosen), "of", len(pool), "pages from", len({r['doc_id'].split('_')[0] for r in chosen}), "titles;",
          sum(os.path.exists(scan_path(r)) for r in chosen), "scans local; sha256",
          hashlib.sha256(open(lst, "rb").read()).hexdigest(), flush=True)
    if a.draw_only:
        continue
    d = os.path.join(a.out, code)
    os.makedirs(os.path.join(d, "ours"), exist_ok=True); os.makedirs(os.path.join(d, "work", "loc"), exist_ok=True)
    by_batch = collections.defaultdict(dict)
    with open(os.path.join(d, "pages.jsonl"), "w") as out:
        for r in chosen:
            if not os.path.exists(scan_path(r)):  # left out and counted, never fetched (the plan has no reserves)
                continue
            lccn, date, ed, seq = r["doc_id"].split("_")
            page = f"{lccn}/{date}/{ed}/{seq}"
            dst = os.path.join(d, "ours", r["doc_id"] + ".xml")
            if not os.path.lexists(dst):
                os.symlink(os.path.join(os.path.abspath(a.held_root), r["alto_path"]), dst)
            out.write(json.dumps({"doc_id": r["doc_id"], "page": page, "title": names.get(lccn, lccn),
                                  "alto": f"https://chroniclingamerica.loc.gov/lccn/{page}/ocr.xml",
                                  "scan": scan_path(r).lstrip("/")}) + "\n")
            by_batch[r["loc_batch"]][canonical(r["doc_id"])] = r["doc_id"]
    for batch, wanted in sorted(by_batch.items()):
        todo = {c: doc for c, doc in wanted.items() if not os.path.exists(os.path.join(d, "work", "loc", doc + ".xml"))}
        if not todo:
            continue
        tbs = sorted(glob.glob(os.path.join(a.locbulk, f"{batch}_ver*.tar.bz2")))
        if not tbs:
            print(code, batch, "no bulk archive; missing:", len(todo), flush=True)
            continue
        p = subprocess.Popen(["lbzip2", "-dc", tbs[-1]], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
            for m in tf:
                doc = member_doc(m.name)
                doc = canonical(doc) if doc else None
                if doc in todo and m.isfile():
                    path = os.path.join(d, "work", "loc", todo.pop(doc) + ".xml")
                    with open(path + ".tmp", "wb") as f:  # renamed only once whole, so a rerun never trusts a partial file
                        f.write(tf.extractfile(m).read())
                    os.replace(path + ".tmp", path)
                if not todo:
                    break
        p.kill()
        print(code, batch, os.path.basename(tbs[-1]), "missing:", len(todo), flush=True)
