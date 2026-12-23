"""Tesseract 5.5.0 --psm 3 --dpi 300 on whole pages and on the production column strips. One JSON per page and mode: blocks with lines.
  python tess_pages.py --pages pages.jsonl --lake-from A --lake-to B --tessdata DIR --out DIR --jobs 8"""
import argparse, concurrent.futures as cf, csv, io, json, os, subprocess, sys, tempfile
from PIL import Image
import colcut
LANG = {"fr": "fra", "fi": "fin", "sv": "swe", "de": "frak2021", "de-onb": "frak2021", "en": "eng"}
def tess(path, lang, td, dx):
    r = subprocess.run(["tesseract", path, "-", "--psm", "3", "--dpi", "300", "-l", lang, "--tessdata-dir", td, "-c", "tessedit_create_tsv=1"],
        capture_output=True, text=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if r.returncode: raise RuntimeError(r.stderr[-300:])
    B, L = {}, {}
    for t in csv.DictReader(io.StringIO(r.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        k = t["block_num"]; x, y, w, h = (int(t[c]) for c in ("left", "top", "width", "height")); b = [x + dx, y, x + dx + w, y + h]
        if t["level"] == "2": B[k] = dict(box=b, lines=[])
        elif t["level"] == "4": L[k, t["par_num"], t["line_num"]] = l = dict(box=b, words=[]); B[k]["lines"].append(l)
        elif t["level"] == "5" and (t["text"] or "").strip(): L[k, t["par_num"], t["line_num"]]["words"].append(t["text"])
    out = [dict(box=b["box"], text="\n".join(" ".join(l["words"]) for l in b["lines"] if l["words"])) for b in B.values()]
    return [b for b in out if b["text"]]
def one(r, a):
    p = r["image"].replace(a.lake_from, a.lake_to); n = r["id"].replace("/", "__"); im = None
    for mode in ("whole", "cut"):
        o = f"{a.out}/{mode}/{n}.json"
        if os.path.exists(o): continue
        S = None
        with tempfile.TemporaryDirectory(dir=a.out) as d:
            if mode == "whole": B = tess(p, LANG[r["lang"]], a.tessdata, 0)
            else:
                im = Image.open(p); im.load(); S = colcut.strips(im); B = []
                for x0, x1 in S:
                    f = f"{d}/{x0}.png"; im.convert("L").crop((x0, 0, x1, im.height)).save(f, compress_level=1); B += tess(f, LANG[r["lang"]], a.tessdata, x0)
        os.makedirs(os.path.dirname(o), exist_ok=True); json.dump(dict(id=r["id"], strips=S, blocks=B), open(o, "w"), ensure_ascii=False)
    return r["id"]
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    for n in ("pages", "lake-from", "lake-to", "tessdata", "out"): ap.add_argument("--" + n, required=True)
    ap.add_argument("--jobs", type=int, default=8); a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        F = {ex.submit(one, json.loads(l), a): 0 for l in open(a.pages)}
        for f in cf.as_completed(F): print(f.exception() or f.result(), flush=True)
    if bad := sum(f.exception() is not None for f in F): sys.exit(f"{bad} pages failed")
