"""What readers write for crops with nothing legible in them (whole.py's `empty`).  python score_empty.py --split dev --arm NAME=FILE ... [--show N] [--out F]
Per crop: words written, and wrong words: real words (word list, 3 letters or more) or numbers that aren't printed in that block. made up: a crop
with 3 or more wrong words. comment: a remark in English about the picture in place of [blank]; it is counted apart and its words aren't.
refused: the API stopped the request. That says nothing about the reader, so analyze_pages.py leaves the crop out for both sides."""
import argparse, collections, json, os, re, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
import whole
from score_pages import words, inter, area
from invented import comment
ap = argparse.ArgumentParser(); ap.add_argument("--split", required=True); ap.add_argument("--arm", action="append", required=True); ap.add_argument("--show", type=int, default=0); ap.add_argument("--out"); ap.add_argument("--design", default="empty"); a = ap.parse_args()
P = {r["id"]: r for r in whole.pages(a.split)}; LEX = {l: set(json.load(open(f"lex/{l}.json"))) for l in ("fr", "fi", "sv", "de", "en")}
R = [json.loads(l) for l in open(f"pages/{a.split}/{a.design}/refs.jsonl")]; out = open(a.out, "w") if a.out else None
for s in a.arm:
    name, f = s.split("=", 1); G = [json.loads(l) for l in open(f)]; T = {g["id"]: g["text"] for g in G}; no = {g["id"] for g in G if g.get("stop") == "refusal"}; A = collections.defaultdict(collections.Counter); S = []
    if any(c["id"] not in T for c in R): sys.exit(f"{name}: no result for {sum(c['id'] not in T for c in R)} crops. A failed request isn't an empty reading: submit and collect them first")
    for c in R:
        i = c["id"].split("#")[0]; k = c["id"].rsplit(".", 1)[1]; lang = c["lang"][:2]; t = T.get(c["id"], "").replace("[blank]", " "); com = [x for x in t.split("\n") if comment(x, LEX[lang], LEX["en"])]
        for x in com: t = t.replace(x, " ")
        truth = collections.Counter(w for g in P[i]["regions"] for l in g["lines"] if inter(l["box"], c["box"]) > .3 * area(l["box"]) for w in words(l["text"]))
        W = collections.Counter(words(t)); wrong = [w for w, n in (W - truth).items() for _ in range(n) if w.isdigit() or (len(w) >= 3 and w in LEX[lang])]
        o = dict(arm=name, id=i, crop=c["id"], kind=k, lang=c["lang"], words=sum(W.values()), right=sum((W & truth).values()), wrong=len(wrong), made=len(wrong) >= 3, comment=bool(com), refused=c["id"] in no)
        A[k].update({x: int(v) for x, v in o.items() if x in ("words", "right", "wrong", "made", "comment", "refused")}); A[k]["n"] += 1;
        if out: out.write(json.dumps(o) + "\n")
        if len(wrong) >= 3: S.append((c["id"], " ".join(words(t))[:160]))
    for k, v in A.items(): print(f"{name:14}{k:10}", dict(v))
    for x in S[:a.show]: print("   ", *x)
