"""Score whole pages. One row per page and arm, then macro averages with a page bootstrap.
  python score_pages.py --split dev --arm NAME=KIND:PATH[:REFS] ... --out rows.jsonl
KIND page: replies are whole pages. crops: replies are crops, PATH their readings, REFS their boxes, in reading order.
KIND blocks: a directory of tess_pages.py files. KIND boxes: boxes only (a layout run or as-boxes.json), layout measures only."""
import argparse, collections, json, os, re, sys, unicodedata
import edlib, numpy as np
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
sys.path.append(os.path.dirname(sys.path[0])); import ptruth, whole
FOLD = str.maketrans({"ſ": "s", "⸗": "-", "ͤ": "̈", "ʒ": "z", "¬": "-", "‐": "-", "­": "-"})
def norm(t):
    t = unicodedata.normalize("NFC", unicodedata.normalize("NFC", t).translate(FOLD))
    return re.sub(r"\s+", " ", re.sub(r"-[ \t]*\r?\n\s*", "", t)).strip()
def words(t): return re.findall(r"[^\W_]+", norm(t).lower())
def grams(w, n=3): return collections.Counter(zip(*(w[i:] for i in range(n))))
def prf(T, H):
    m = sum((T & H).values()); t, h = sum(T.values()), sum(H.values()); r, p = m / t if t else None, m / h if h else 0.
    return r, p, (2 * m / (t + h) if t + h else None)
def infix(lines, text):
    """Edits of each truth line against the closest stretch of the page's text; a line costs at most its own length."""
    H = norm(text); e = n = 0; tab = {}
    code = lambda s: "".join(tab.setdefault(c, chr(len(tab) + 1)) for c in s)
    H = code(H)
    for l in lines:
        q = re.sub(r"-$", "", norm(l)).strip()
        if len(q) < 10: continue
        n += len(q); e += edlib.align(code(q), H, mode="HW", task="distance")["editDistance"] if H else len(q)
    return e, n
def inter(a, b): return max(0., min(a[2], b[2]) - max(a[0], b[0])) * max(0., min(a[3], b[3]) - max(a[1], b[1]))
def area(b): return max(0., b[2] - b[0]) * max(0., b[3] - b[1])
def layout(r, B):
    """cover: truth lines with at least half their area in one box. succ: neighbours in a region still neighbours when lines are
    read box by box, top to bottom. tau: Kendall's tau of regions, in the order their first line is read."""
    if r["lang"] == "en":
        T = [g["box"] for g in r["regions"] if g.get("text") or g.get("rtext")]
    else: T = [g["box"] for g in r["regions"] if any(l["text"] for l in g["lines"])]
    used, hit = set(), 0
    P = np.array(B, float).reshape(-1, 4); aP = (P[:, 2] - P[:, 0]) * (P[:, 3] - P[:, 1])
    def ov(b): return (np.clip(np.minimum(P[:, 2], b[2]) - np.maximum(P[:, 0], b[0]), 0, None) * np.clip(np.minimum(P[:, 3], b[3]) - np.maximum(P[:, 1], b[1]), 0, None)) if len(P) else np.zeros(0)
    pairs = []
    for i, t in enumerate(T):
        o = ov(t); u = o / (aP + area(t) - o) if len(P) else o; pairs += [(u[j], i, int(j)) for j in np.flatnonzero(u >= .5)]
    for u, i, j in sorted(pairs, reverse=True):
        if ("t", i) not in used and ("p", j) not in used: used |= {("t", i), ("p", j)}; hit += 1
    out = dict(iou_t=len(T), iou_p=len(B), iou_hit=hit)
    if r["lang"] == "en": return out
    key, cov, tot, G = {}, 0, 0, []
    for gi, g in enumerate(r["regions"]):
        L = [l for l in g["lines"] if l["text"]]; ks = []
        for li, l in enumerate(L):
            tot += 1; o = ov(l["box"]); k = None
            if len(o) and o.max() >= .5 * area(l["box"]) and area(l["box"]):
                c = np.flatnonzero(o >= .98 * o.max()); k = (int(c[np.argmin(aP[c])]), (l["box"][1] + l["box"][3]) / 2, gi, li); cov += 1
            ks.append(k)
        G.append(ks)
    rank = {k: i for i, k in enumerate(sorted(k for ks in G for k in ks if k))}
    good = sum(a is not None and b is not None and rank[b] == rank[a] + 1 for ks in G for a, b in zip(ks, ks[1:])); n = sum(max(0, len(ks) - 1) for ks in G)
    f = np.array([min(rank[k] for k in ks if k) for ks in G if any(ks)]); tau = None
    if ptruth.page(r["xml"])["ordered"] > 1 and len(f) > 1:
        c = sum(int(np.sign(f[i + 1:] - f[i]).sum()) for i in range(len(f) - 1)); tau = c / (len(f) * (len(f) - 1) / 2)
    return dict(out, cover=cov, lines=tot, succ=good, pairs=n, tau=tau)
def load(kind, path, refs, split, english=True):
    """page id -> (text or None, boxes or None)"""
    P = whole.pages(split); out = {}
    if kind == "page": return {g["id"]: (g["text"].replace("[blank]", ""), None) for g in map(json.loads, open(path))}
    if kind == "blocks":
        for r in P:
            f = f"{path}/{r['id'].replace('/', '__')}.json"
            if not os.path.exists(f):  # probe pages have no English
                if r["lang"] == "en" and english is False: continue
                sys.exit(f"no Tesseract result {f}. A failed page isn't an empty reading")
            B = json.load(open(f))["blocks"]; out[r["id"]] = ("\n\n".join(b["text"] for b in B), [b["box"] for b in B])
        return out
    if kind == "crops":
        T = {g["id"]: g["text"].replace("[blank]", "") for g in map(json.loads, open(path))}; D = collections.defaultdict(list); miss = 0
        for c in map(json.loads, open(refs)): miss += c["id"] not in T; D[c["id"].split("#")[0]].append(c)
        if miss: sys.exit(f"no result for {miss} crops of {path}. A failed request isn't an empty reading: submit and collect them first")
        return {r["id"]: ("\n\n".join(T.get(c["id"], "") for c in D[r["id"]]), [c["box"] for c in D[r["id"]]]) for r in P}
    B = json.load(open(path)) if path.endswith(".json") else whole.layout_boxes(split, path)
    return {i: (None, [b["box"] for b in v]) for i, v in B.items()}
def score(r, text, B):
    o = dict(id=r["id"], lang=r["lang"])
    if B is not None: o.update(layout(r, B))
    if text is None: return o
    R = [g.get("text") or g.get("rtext") or "" for g in r["regions"]] if r["lang"] == "en" else ["\n".join(l["text"] for l in g["lines"]) for g in r["regions"]]
    H = words(text); TW = [words(t) for t in R]; T3 = sum((grams(w) for w in TW), collections.Counter())
    a, b = prf(collections.Counter(w for t in TW for w in t), collections.Counter(H)), prf(T3, grams(H))
    o.update(wr=a[0], wp=a[1], wf=a[2], tr=b[0], tp=b[1], tf=b[2])
    if r["lang"] != "en": o["ie"], o["in"] = infix([l["text"] for g in r["regions"] for l in g["lines"]], text)
    return o
def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--split", required=True); ap.add_argument("--arm", action="append", required=True); ap.add_argument("--out", required=True)
    a = ap.parse_args(); P = whole.pages(a.split)
    with open(a.out, "w") as f:
        for s in a.arm:
            name, v = s.split("=", 1); kind, path, *refs = v.split(":"); D = load(kind, path, refs[0] if refs else None, a.split); rows = []
            for r in P:
                if r["id"] not in D: sys.exit(f"{name}: no result for {r['id']}")
                rows.append(dict(arm=name, **score(r, *D[r["id"]])))
            f.writelines(json.dumps(x) + "\n" for x in rows); f.flush()
            for l in dict.fromkeys(x["lang"] for x in rows):
                X = [x for x in rows if x["lang"] == l]; m = lambda k: np.mean([x[k] for x in X if x.get(k) is not None]) if any(x.get(k) is not None for x in X) else float("nan")
                q = lambda n, d: sum(x.get(n) or 0 for x in X) / max(1, sum(x.get(d) or 0 for x in X))
                print(f"{name:28}{l:7} wF1 {m('wf'):.3f} (r {m('wr'):.3f} p {m('wp'):.3f}) triF1 {m('tf'):.3f} (r {m('tr'):.3f}) lineCER {100*q('ie','in'):6.2f} | cover {q('cover','lines'):.3f} succ {q('succ','pairs'):.3f} tau {m('tau'):.2f} iouR {q('iou_hit','iou_t'):.2f} iouP {q('iou_hit','iou_p'):.2f}", flush=True)
if __name__ == "__main__": main()
