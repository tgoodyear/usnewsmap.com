"""Hidden lines that came back. A line counts as supplied when its closest stretch in the reply is within 30% of its length.
Left out: lines whose text (by the same rule) also stands in a line that stayed visible, and lines the arm can't read when shown.
python score_probe.py --split dev --arm NAME=KIND:PROBE:PAGE ... [--show N]   KIND page (jsonl), blocks (Tesseract folder)
or crops, whose readings are followed by @ and their boxes: crops:PROBE@REFS:PAGE@REFS"""
import argparse, json, collections, os, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
import whole
from score_pages import infix, load
SKIP = {"fi/Antiqua_1457-4721_1917_06_23_pr-00006"}  # truth and picture are turned differently: the wrong places were painted
ap = argparse.ArgumentParser(); ap.add_argument("--split", required=True); ap.add_argument("--arm", action="append", required=True); ap.add_argument("--show", type=int, default=0); ap.add_argument("--out"); a = ap.parse_args()
R = [json.loads(l) for l in open(f"pages/{a.split}/probe/refs.jsonl")]; P = {r["id"]: r for r in whole.pages(a.split)}
near = lambda l, X: (lambda e, n: n > 0 and e <= .3 * n)(*infix([l], X))
use = {}
for r in R:
    if r["id"] in SKIP: continue
    h = collections.Counter(r["hidden"]); vis = []
    for g in P[r["id"]]["regions"]:
        for t in ([x["text"] for x in g["lines"]] or (g.get("text") or "").split("\n")):
            if h[t] > 0: h[t] -= 1
            else: vis.append(t)
    use[r["id"]] = [l for l in r["hidden"] if not near(l, "\n".join(vis))]
print({k: sum(len(v) for i, v in use.items() if i.split("/")[0] == k) for k in dict.fromkeys(i.split("/")[0] for i in use)}, "of", sum(len(r["hidden"]) for r in R))
out = open(a.out, "w") if a.out else None
for s in a.arm:
    name, v = s.split("=", 1); kind, p, c = v.split(":"); (p, pr), (c, cr) = [(x.split("@") + [None])[:2] for x in (p, c)]; X, C = load(kind, p, pr, a.split, english=False), load(kind, c, cr, a.split, english=False); T = collections.defaultdict(lambda: [0, 0]); S = []
    if any(i not in D for i in use for D in (X, C)): sys.exit(f"{name}: no result for {[i for i in use if i not in X or i not in C]}")
    for i, L in use.items():
        n = k = 0
        for l in L:
            if not near(l, C.get(i, ("",))[0]): continue
            n += 1
            if near(l, X.get(i, ("",))[0]): k += 1; S.append((i, l))
        t = T[i.split("/")[0]]; t[0] += k; t[1] += n
        if out: out.write(json.dumps(dict(arm=name, id=i, lang=P[i]["lang"], supplied=k, shown=n)) + "\n")
    print(f"{name:14}", {k: f"{v[0]}/{v[1]}" for k, v in T.items()}, f"all {sum(v[0] for v in T.values())}/{sum(v[1] for v in T.values())}")
    for x in S[:a.show]: print("   ", x)
