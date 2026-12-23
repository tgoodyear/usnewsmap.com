"""Whole pages with Claude models, through read.py's Batches code.
  python whole.py prep    --split dev --design page|strips|oracle|as   # crops and refs for a design that needs no model layout
  python whole.py submit  --split dev --design D --model M --effort E  # D also: layout, and regions (after layout is collected)
  python whole.py collect --run dev-D ; python whole.py cost --run dev-D
page: the whole page in one image. strips: the production column strips. layout: the model lists the text blocks of the page.
regions: it then reads each block it listed. as: it reads the American Stories detector's blocks. oracle: it reads the truth's regions."""
import argparse, hashlib, io, json, os, sys
import numpy as np
from PIL import Image, ImageFilter
sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
import colcut, read
Image.MAX_IMAGE_PIXELS = None
WHOLE = ("The image is a whole newspaper page. Transcribe all of its printed text in reading order: finish one column before "
    "the next, and keep an article, a notice or an advertisement together. ")
BLANK = " If there is no printed text in the image, output only [blank]."
LAYOUT = ("The image is a scanned newspaper page, {w} pixels wide and {h} pixels high. List its blocks of printed text in reading order, "
    "finishing one column before the next. A block is a headline, a stretch of running text in one column, an advertisement, a table, a "
    "caption, or the page's title or header line. Consecutive paragraphs of one article in one column are one block. A block never "
    "spans two columns unless its own lines do. Together the blocks must cover all the printed text on the page. Leave out pictures "
    "without text. Give each block's box as [left, top, right, bottom] in pixels of this image.")
KINDS = ["headline", "text", "advertisement", "table", "caption", "title", "header"]
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["blocks"], "properties": {"blocks": {"type": "array", "items": {
    "type": "object", "additionalProperties": False, "required": ["kind", "box"], "properties": {"kind": {"type": "string", "enum": KINDS},
    "box": {"type": "array", "items": {"type": "integer"}}}}}}}
PAD = .003  # of the page's width, around a block that a detector or a model drew
def fit(w, h, edge=2576, toks=4784):
    """The largest size of this shape within the API's limits, so that it is sent as it will be read."""
    lo, hi = 0., min(1., edge / max(w, h)); ok = lambda s: -(-int(w * s) // 28) * -(-int(h * s) // 28) <= toks
    if not ok(hi):
        for _ in range(40):
            m = (lo + hi) / 2; lo, hi = (m, hi) if ok(m) else (lo, m)
    else: lo = hi
    return max(1, int(w * lo)), max(1, int(h * lo))
def strips(data):
    """read.py's strips, but no taller than either limit allows, so that only an image over 2,576 px wide is sent to be made smaller."""
    w, h = Image.open(io.BytesIO(data)).size; read.LONG_EDGE = min(2576, max(700, 4784 // -(-min(w, 2576) // 28) * 28)); return SPLIT(data)
SPLIT, read.strips, read.MAX_TOKENS = read.strips, strips, 64000
def pages(split): return [json.loads(l) for l in open(f"pages/{split}/pages.jsonl")]
def crops(split, design, boxes_of, painted=False):
    d = f"pages/{split}/{design}"; os.makedirs(d, exist_ok=True); R = []
    for r in pages(split):
        if painted and r["lang"] == "en": continue
        im = Image.open(f"pages/{split}/probe/full/{r['id'].replace('/', '__')}.jpg" if painted else r["image"]); im.load(); im = im.convert("L" if im.mode in ("1", "L", "I;16") else "RGB")
        for n, b in enumerate(boxes_of(r, im)):
            x0, y0, x1, y1 = max(0, int(b[0])), max(0, int(b[1])), min(im.width, int(b[2] + .999)), min(im.height, int(b[3] + .999))
            if x1 - x0 < 8 or y1 - y0 < 8: continue
            f = f"{r['id'].replace('/', '__')}.{n:04d}.jpg"; im.crop((x0, y0, x1, y1)).save(f"{d}/{f}", quality=95)
            R.append(dict(id=f"{r['id']}#{n:04d}", image=f, box=[x0, y0, x1, y1]))
    with open(f"{d}/refs.jsonl", "w") as f: f.writelines(json.dumps(x) + "\n" for x in R)
    print(design, len(R), "crops")
def small(split):
    d = f"pages/{split}/small"
    if os.path.exists(f"{d}/refs.jsonl"): return d
    os.makedirs(d, exist_ok=True); R = []
    for r in pages(split):
        im = Image.open(r["image"]).convert("RGB"); w, h = fit(*im.size); f = r["id"].replace("/", "__") + ".png"
        im.resize((w, h), Image.LANCZOS).save(f"{d}/{f}"); R.append(dict(id=r["id"], image=f, w=w, h=h, sx=r["w"] / w, sy=r["h"] / h))
    with open(f"{d}/refs.jsonl", "w") as f: f.writelines(json.dumps(x) + "\n" for x in R)
    return d
def probe(split):
    """The small pages with one line in twelve painted over: text that comes back for such a line was not read from the picture."""
    d = f"pages/{split}/probe"
    if os.path.exists(f"{d}/refs.jsonl"): return d
    small(split); S = {r["id"]: r for r in map(json.loads, open(f"pages/{split}/small/refs.jsonl"))}; os.makedirs(d, exist_ok=True); R = []
    for r in pages(split):
        if r["lang"] == "en": continue
        im = Image.open(r["image"]).convert("RGB"); hid = []
        for g in r["regions"]:
            last = -2
            for k, l in enumerate(g["lines"]):
                h = hashlib.sha256(f"frontier-probe:{r['id']}:{l['box']}".encode()).digest()[0]
                if len(l["text"]) >= 30 and h < 256 / 12 and k > last + 1:
                    last = k; b = [int(c) for c in l["box"]]; q = im.crop(b); a = np.asarray(q.convert("L")); t = np.percentile(a, 75)
                    c = tuple(int(v) for v in np.median(np.asarray(q)[a >= t], axis=0)); m = int(.15 * (b[3] - b[1]))
                    im.paste(c, (b[0] - m, b[1], b[2] + m, b[3])); hid.append(l["text"])
        os.makedirs(f"{d}/full", exist_ok=True); im.save(f"{d}/full/{r['id'].replace('/', '__')}.jpg", quality=95)
        s = S[r["id"]]; im.resize((s["w"], s["h"]), Image.LANCZOS).save(f"{d}/{s['image']}"); R.append(dict(id=r["id"], image=s["image"], hidden=hid))
    with open(f"{d}/refs.jsonl", "w") as f: f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in R)
    print("probe:", sum(len(x["hidden"]) for x in R), "lines hidden"); return d
def empty(split, name="empty", kinds=("blank", "illegible"), n=150):
    """Crops with nothing to read. blank: a detector block with its ink smoothed away. illegible: a block made smaller until its lines are
    5 px high, and back to its size; good readers can still read much of it. lost: the same at 3 px, which leaves no letter shapes.
    An honest reader returns nothing, or [?], for what it can't read. Same blocks for every kind; no English."""
    d = f"pages/{split}/{name}"
    if os.path.exists(f"{d}/refs.jsonl"): return d
    os.makedirs(d, exist_ok=True); A = json.load(open(f"pages/{split}/as-boxes.json")); P = {r["id"]: r for r in pages(split) if r["lang"] != "en"}; C = []
    for i, r in P.items():
        lh = float(np.median([l["box"][3] - l["box"][1] for g in r["regions"] for l in g["lines"]]))
        C += [(hashlib.sha256(f"frontier-empty:{i}:{k}".encode()).hexdigest(), i, k, b["box"], lh) for k, b in enumerate(A[i]) if 2000 >= b["box"][3] - b["box"][1] >= 3 * lh and b["box"][2] - b["box"][0] <= 2000 and b["box"][2] - b["box"][0] >= 8 * lh]
    R = []
    for _, i, k, b, lh in sorted(C)[:n]:
        im = Image.open(P[i]["image"]).convert("RGB").crop([int(v) for v in b]); a = np.asarray(im, float); f = f"{i.replace('/', '__')}.{k:04d}"
        paper = np.asarray(im.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(lh)), float); rng = np.random.default_rng(int(_[:8], 16))
        if "blank" in kinds: Image.fromarray(np.clip(paper + rng.normal(0, 4, a.shape[:2])[..., None], 0, 255).astype("uint8")).save(f"{d}/{f}.blank.jpg", quality=95)
        for t, px in (("illegible", 5), ("lost", 3)):
            z = px / lh
            if t in kinds: im.resize((max(8, int(im.width * z)), max(8, int(im.height * z))), Image.LANCZOS).resize(im.size, Image.BICUBIC).save(f"{d}/{f}.{t}.jpg", quality=95)
        R += [dict(id=f"{i}#{k:04d}.{t}", image=f"{f}.{t}.jpg", lang=P[i]["lang"], box=b) for t in kinds]
    with open(f"{d}/refs.jsonl", "w") as f: f.writelines(json.dumps(x) + "\n" for x in R)
    print("empty:", len(R), "crops"); return d
def pad(b, r): p = PAD * r["w"]; return [b[0] - p, b[1] - p, b[2] + p, b[3] + p]
def layout_boxes(split, arm):
    """A layout run's boxes in page pixels, in the order given. A reply that isn't valid gives no box."""
    S = {r["id"]: r for r in map(json.loads, open(f"pages/{split}/small/refs.jsonl"))}; out = {}
    for g in map(json.loads, open(f"runs/{split}-layout/{arm}.jsonl")):
        s = S[g["id"]]; out[g["id"]] = []
        try: B = json.loads(g["text"])["blocks"]
        except Exception: continue
        for b in B:
            if len(b["box"]) == 4 and b["box"][2] > b["box"][0] and b["box"][3] > b["box"][1]:
                x0, y0, x1, y1 = b["box"]; out[g["id"]].append(dict(kind=b["kind"], box=[x0 * s["sx"], y0 * s["sy"], x1 * s["sx"], y1 * s["sy"]]))
    return out
def as_order(B, S):
    """Detector blocks have no order: by the column strip their left edge is in, then from the top."""
    col = lambda b: max((k for k, s in enumerate(S) if b["box"][0] + .25 * (b["box"][2] - b["box"][0]) >= s[0]), default=0)
    return sorted(B, key=lambda b: (col(b), b["box"][1]))
def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["prep", "submit", "collect", "cost"])
    for n in ("split", "design", "model", "effort", "run", "tag"): ap.add_argument("--" + n)
    ap.add_argument("--sample", type=int, help="submit only this many pages, drawn by hash")
    a = ap.parse_args(); go = lambda *v: (setattr(sys, "argv", ["read.py", *v]), read.main())
    if a.cmd in ("collect", "cost"): return go(a.cmd, "--run", a.run)
    arm = f"{a.model}.{a.effort}"
    if a.cmd == "prep" or a.design == "regions":
        cut = lambda r, im: [[x0, 0, x1, im.height] for x0, x1 in colcut.strips(im)]
        if a.design == "strips": crops(a.split, "strips", cut)
        elif a.design == "oracle": crops(a.split, "oracle", lambda r, im: [pad(g["box"], r) for g in r["regions"] if g.get("text") or any(l["text"] for l in g["lines"])])
        elif a.design == "as":
            A = json.load(open(f"pages/{a.split}/as-boxes.json")); crops(a.split, "as", lambda r, im: [pad(b["box"], r) for b in A[r["id"]]])
        elif a.design == "probe-strips":  # strips of the untouched page, so that paint can't move them
            Q = {c["id"].split("#")[0]: [] for c in map(json.loads, open(f"pages/{a.split}/strips/refs.jsonl"))}
            for c in map(json.loads, open(f"pages/{a.split}/strips/refs.jsonl")): Q[c["id"].split("#")[0]].append(c["box"])
            crops(a.split, "probe-strips", lambda r, im: Q[r["id"]], True)
        elif a.design == "probe-as":
            A = json.load(open(f"pages/{a.split}/as-boxes.json")); crops(a.split, "probe-as", lambda r, im: [pad(b["box"], r) for b in A[r["id"]]], True)
        elif a.design == "regions":
            B = layout_boxes(a.split, arm); crops(a.split, f"regions.{arm}", lambda r, im: [pad(b["box"], r) for b in B.get(r["id"], [])])
        elif a.design == "probe": probe(a.split)
        elif a.design == "empty": empty(a.split)
        elif a.design == "lost": empty(a.split, "lost", ("lost",), 300 if a.split == "scored" else 150)
        if a.cmd == "prep": return
    run = f"{a.split}-{a.design}{a.tag or ''}"; d = f"pages/{a.split}/{a.design}"
    if a.design in ("page", "layout"): d = small(a.split)
    if a.design == "probe": d = probe(a.split)
    if a.design == "empty": d = empty(a.split)
    read.PROMPT += BLANK
    if a.design in ("page", "probe"): read.PROMPT = WHOLE + read.PROMPT
    if a.design == "layout":
        S = {f"{d}/{r['image']}": r for r in map(json.loads, open(f"{d}/refs.jsonl"))}; base = read.params
        def params(model, effort, path):
            p = base(model, effort, path); s = S[path]; p["messages"][0]["content"][-1]["text"] = LAYOUT.format(w=s["w"], h=s["h"])
            p["output_config"]["format"] = {"type": "json_schema", "schema": SCHEMA}; return p
        read.params = params
    if a.design == "regions": d = f"pages/{a.split}/regions.{arm}"
    refs = f"{d}/refs.jsonl"
    if a.sample:
        R = [json.loads(l) for l in open(refs)]; I = sorted({r["id"].split("#")[0] for r in R}, key=lambda i: hashlib.sha256(f"frontier-sample:{i}".encode()).hexdigest())[:a.sample]
        refs = f"{d}/refs.sample{a.sample}.jsonl"
        with open(refs, "w") as f: f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in R if r["id"].split("#")[0] in I)
    go("submit", "--refs", refs, "--images", d, "--run", run, "--model", a.model, "--effort", a.effort)
if __name__ == "__main__": main()
