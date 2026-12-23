"""PAGE XML and American Stories gold -> one JSON per page: image, size, regions in reading order, each with its lines (box, text)."""
import argparse, collections, glob, os
import xml.etree.ElementTree as ET
def loc(x): return x.tag.split('}')[-1]
def box(e):
    c = next(x for x in e if loc(x) == "Coords"); P = c.get("points")
    P = [tuple(map(float, p.split(","))) for p in P.split()] if P else [(float(p.get("x")), float(p.get("y"))) for p in c]
    X, Y = zip(*P); return [min(X), min(Y), max(X), max(Y)]
def text(e):
    T = [x for x in e if loc(x) == "TextEquiv"]
    T.sort(key=lambda t: int(t.get("index") or 0))
    return next((u.text or "" for t in T for u in t if loc(u) == "Unicode"), "")
def page(f):
    p = next(x for x in ET.parse(f).getroot() if loc(x) == "Page"); order = {}
    ro = next((x for x in p if loc(x) == "ReadingOrder"), None)
    if ro is not None:
        for x in ro.iter():
            if x.get("regionRef"): order.setdefault(x.get("regionRef"), len(order))
    R = []; other = collections.Counter()
    for r in p.iter():
        if not loc(r).endswith("Region"): continue
        if loc(r) != "TextRegion": other[loc(r)] += 1; continue
        L = [dict(box=box(l), text=text(l).strip()) for l in r if loc(l) == "TextLine"]
        R.append(dict(id=r.get("id"), type=r.get("type"), custom=r.get("custom"), box=box(r), lines=L, rtext=text(r)))
    nin = sum(r["id"] in order for r in R)
    R.sort(key=lambda r: order.get(r["id"], 10**6))
    return dict(w=int(float(p.get("imageWidth"))), h=int(float(p.get("imageHeight"))), regions=R, ordered=nin, other=dict(other), xml=f)
if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--data", required=True); ap.add_argument("--set", action="append", required=True); a = ap.parse_args()
    for d in a.set:
        fs = [f for f in glob.glob(f"{a.data}/{d}/**/*.xml", recursive=True) if os.path.basename(f) not in ("mets.xml", "metadata.xml")]
        C = collections.Counter(); 
        for f in fs:
            try: p = page(f)
            except Exception as e: C["bad " + repr(e)[:60]] += 1; continue
            C["pages"] += 1; C["regions"] += len(p["regions"]); C["ordered"] += p["ordered"]
            L = [l for r in p["regions"] for l in r["lines"]]; C["lines"] += len(L); C["empty"] += sum(not l["text"] for l in L)
            C["regions_nolines"] += sum(not r["lines"] for r in p["regions"]); C["pages_with_empty"] += any(not l["text"] for l in L)
            C.update({"o:" + k: v for k, v in p["other"].items()})
        print(d, dict(C))
