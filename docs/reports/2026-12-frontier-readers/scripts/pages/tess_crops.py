"""Tesseract 5.5.0 --psm 3 --dpi 300 on the crops of whole.py's `empty`.  python tess_crops.py --refs refs.jsonl --images DIR --tessdata DIR --out FILE"""
import argparse, concurrent.futures as cf, json
from tess_pages import tess, LANG
ap = argparse.ArgumentParser(); [ap.add_argument("--" + n, required=True) for n in ("refs", "images", "tessdata", "out")]; a = ap.parse_args()
one = lambda r: dict(id=r["id"], text="\n".join(b["text"] for b in tess(f"{a.images}/{r['image']}", LANG[r["lang"]], a.tessdata, 0)))
with cf.ThreadPoolExecutor(6) as ex, open(a.out, "w") as f: f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in ex.map(one, [json.loads(l) for l in open(a.refs)]))
