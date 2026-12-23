"""python score_inv.py --split dev --other-claude FILE --tess DIR --tess DIR --arm NAME=KIND:PATH[:REFS]@FAMILY ... --out rows.jsonl   FAMILY: claude or tess"""
import argparse, collections, json, os, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
import whole
from score_pages import load, words
from invented import silent, passages, comment
ap = argparse.ArgumentParser(); ap.add_argument("--split", required=True); ap.add_argument("--other-claude", action="append", required=True); ap.add_argument("--tess", action="append", required=True)
ap.add_argument("--arm", action="append", required=True); ap.add_argument("--out", required=True); a = ap.parse_args()
P = whole.pages(a.split); O = {"claude": [load("blocks", d, None, a.split) for d in a.tess], "tess": [load("page", f, None, a.split) for f in a.other_claude]}
for fam, X in O.items():
    for p, D in zip(a.tess if fam == "claude" else a.other_claude, X):
        if any(r["id"] not in D for r in P): sys.exit(f"{p}: no result for {[r['id'] for r in P if r['id'] not in D]}")
LEX = {l: set(json.load(open(f"lex/{l}.json"))) for l in ("fr", "fi", "sv", "de", "en")}
with open(a.out, "w") as f:
    for s in a.arm:
        name, v = s.split("=", 1); v, fam = v.rsplit("@", 1); kind, path, *refs = v.split(":"); D = load(kind, path, refs[0] if refs else None, a.split); A = collections.defaultdict(collections.Counter)
        if any(r["id"] not in D for r in P): sys.exit(f"{name}: no result for {[r['id'] for r in P if r['id'] not in D]}")
        for r in P:
            R = [g.get("text") or g.get("rtext") or "" for g in r["regions"]] if r["lang"] == "en" else [l["text"] for g in r["regions"] for l in g["lines"]]
            L = [l for t in R for l in t.split("\n")]; text = D.get(r["id"], ("",))[0]; rem = [x for x in text.split("\n") if r["lang"] != "en" and comment(x, LEX[r["lang"][:2]], LEX["en"])]
            for x in rem: text = text.replace(x, " ")
            o = silent(L, text, LEX[r["lang"][:2]])
            m, n, runs = passages(text, "\n".join(R), "\n\n".join(x.get(r["id"], ("",))[0] for x in O[fam]))
            o.update(remarks=len(rem), remark_words=sum(len(words(x)) for x in rem), truth=sum(len(words(t)) for t in R), untruthed=m, invented=n); f.write(json.dumps(dict(arm=name, id=r["id"], lang=r["lang"], **o, runs=runs), ensure_ascii=False) + "\n"); A[r["lang"]].update(o)
        for l, o in A.items():
            k = 1000 / max(1, o["words"]); t = 1000 / o["truth"]
            print(f"{name:20}{l:7} silent {k*o['silent']:6.1f} (numbers {k*o['number']:5.1f}) visible {k*o['visible']:6.1f} unread lines {100*o['unread']/max(1,o['lines']):5.1f}% | not in truth {t*o['untruthed']:6.1f} invented {t*o['invented']:6.1f}", flush=True)
