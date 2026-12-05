"""Draw the it/pl check-site page samples from held-1415 and stage their inputs for german_lines.py.

Sample: per language, pages rotate over (title, decade) cells in a fixed order, each cell's pages ordered by
sha256(seed:doc_id), one page per cell per round, until N pages (a cell runs dry and drops out). Writes, per
language, OUT/<lang>/pages.jsonl (german_lines.py's input: doc_id, page, alto, title, scan relative to /),
OUT/<lang>/ours/<doc_id>.xml (symlinks to the held ALTO), OUT/<lang>/work/loc/<doc_id>.xml (LoC's ALTO,
extracted from --locbulk/<batch>_verNN.tar.bz2), and OUT/sample-<lang>.txt with its sha256 printed.

  python3 prep_itpl.py --held /data/scratch/held-1415 --titles titles.json --out OUT [--n 150] [--seed 1]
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
from english_pages import canonical, member_doc  # noqa: E402  (archive member names, as en-read reads them)

ap = argparse.ArgumentParser()
ap.add_argument("--held", required=True); ap.add_argument("--titles", required=True); ap.add_argument("--out", required=True)
ap.add_argument("--locbulk", default="/data/locbulk/ocr", help="folder of LoC's bulk OCR archives")
ap.add_argument("--n", type=int, default=150); ap.add_argument("--seed", default="1")
a = ap.parse_args()
a.held, a.out = os.path.abspath(a.held), os.path.abspath(a.out)
names = {t["lccn"]: t["name"] for t in json.load(open(a.titles))}
hdr = open(os.path.join(a.held, "pages.tsv")).readline().rstrip("\n").split("\t")
rows = [dict(zip(hdr, l.rstrip("\n").split("\t"))) for l in list(open(os.path.join(a.held, "pages.tsv")))[1:]]
for lang, code in (("ita", "it"), ("pol", "pl")):
    pool = [r for r in rows if r["language"] == lang and r["status"] == "held" and r["damage_v2_lang"] == lang]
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
    d = os.path.join(a.out, code); os.makedirs(os.path.join(d, "ours"), exist_ok=True); os.makedirs(os.path.join(d, "work", "loc"), exist_ok=True)
    lst = os.path.join(a.out, f"sample-{code}.txt")
    open(lst, "w").write("".join(r["doc_id"] + "\n" for r in chosen))
    print(code, len(chosen), "pages from", len({r['doc_id'].split('_')[0] for r in chosen}), "titles; sha256",
          hashlib.sha256(open(lst, "rb").read()).hexdigest())
    by_batch = collections.defaultdict(dict)
    with open(os.path.join(d, "pages.jsonl"), "w") as out:
        for r in chosen:
            lccn, date, ed, seq = r["doc_id"].split("_")
            page = f"{lccn}/{date}/{ed}/{seq}"
            dst = os.path.join(d, "ours", r["doc_id"] + ".xml")
            if not os.path.lexists(dst):
                os.symlink(os.path.join(a.held, r["alto_path"]), dst)
            out.write(json.dumps({"doc_id": r["doc_id"], "page": page, "title": names.get(lccn, lccn),
                                  "alto": f"https://chroniclingamerica.loc.gov/lccn/{page}/ocr.xml",
                                  "scan": r["scan"].lstrip("/")}) + "\n")
            by_batch[r["loc_batch"]][canonical(r["doc_id"])] = r["doc_id"]
    for batch, wanted in sorted(by_batch.items()):
        todo = {c: doc for c, doc in wanted.items() if not os.path.exists(os.path.join(d, "work", "loc", doc + ".xml"))}
        if not todo:
            continue
        tb = sorted(glob.glob(os.path.join(a.locbulk, f"{batch}_ver*.tar.bz2")))[-1]
        p = subprocess.Popen(["lbzip2", "-dc", tb], stdout=subprocess.PIPE)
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
        print(code, batch, os.path.basename(tb), "missing:", len(todo), flush=True)
